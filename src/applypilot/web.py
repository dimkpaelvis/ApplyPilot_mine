"""Local ApplyPilot dashboard and read-only Codex integration."""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import subprocess
import sys
import threading
import webbrowser
from datetime import UTC, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from applypilot.apply.browser_agent import _PENDING_STATUS, _REVIEW_GATE, _load_jobs, run_browser_apply
from applypilot.config import DB_PATH, DEFAULTS
from applypilot.database import get_connection, get_stats, write_with_retry

_UI = Path(__file__).with_name("web_ui")
_LOG_LINE = re.compile(r"^\d{2}:\d{2}:\d{2} - ([A-Z]+) - (.*)$")
_STAGE = re.compile(r"^STAGE: (\w+)")
_COMMANDS = {
    "Search and rank": ["run", "discover", "enrich", "score"],
    "Search employer feeds": [
        "run", "discover", "enrich", "score", "--source", "greenhouse", "--source", "lever", "--source", "ashby"
    ],
    "Score existing jobs": ["run", "score"],
    "Prepare CVs": ["run", "tailor"],
    "Sync Google Sheets": ["sheets-sync"],
}
_REVIEW_REPLIES = {
    "submit": "SUBMIT",
    "confirmation": "YES",
}
_ASSETS = {"/app.js": ("app.js", "text/javascript"), "/app.css": ("app.css", "text/css")}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _setup(conn) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS web_runs (
            id INTEGER PRIMARY KEY, action TEXT NOT NULL, status TEXT NOT NULL,
            started_at TEXT NOT NULL, finished_at TEXT
        );
        CREATE TABLE IF NOT EXISTS web_events (
            id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES web_runs(id),
            at TEXT NOT NULL, stage TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_web_events_run ON web_events(run_id, id);
    """)


def _jobs(conn, limit: int = 200) -> list[dict]:
    rows = conn.execute(f"""
        SELECT url, title, company, location, employment_type, workplace_type,
               site, fit_score, score_reasoning, applicant_eligibility_reason, suitability_reason,
               decision_route, review_decision, apply_status, needs_human_reason, score_error,
               discovered_at, tailored_resume_path,
               CASE WHEN {_PENDING_STATUS} AND {_REVIEW_GATE}
                  AND coalesce(fit_score, 0) >= ?
                  AND (discovered_at IS NULL OR julianday(discovered_at) >= julianday('now', ?))
               THEN 1 ELSE 0 END AS reviewable
        FROM jobs
        ORDER BY fit_score DESC NULLS LAST, discovered_at DESC, url
        LIMIT ?
    """, (DEFAULTS["min_score"], f"-{DEFAULTS['max_job_age_days']} days", limit))
    jobs = []
    for row in rows:
        job = dict(row)
        cv = job.pop("tailored_resume_path")
        job["cv_ready"] = bool(cv and Path(cv).expanduser().is_file())
        jobs.append(job)
    return jobs


def _runs(conn) -> list[dict]:
    return [dict(row) for row in conn.execute("SELECT * FROM web_runs ORDER BY id DESC LIMIT 30")]


def _events(conn, run_id: int) -> list[dict]:
    rows = conn.execute("""
        SELECT at, stage, level, message FROM web_events
        WHERE run_id = ? ORDER BY id DESC LIMIT 250
    """, (run_id,))
    return [dict(row) for row in reversed(rows.fetchall())]


class Dashboard:
    def __init__(self, *, headless: bool):
        self.headless = headless
        self.lock = threading.Lock()
        self.active: int | None = None
        self.review: dict | None = None
        self.answer = threading.Event()
        self.reply = ""
        self.token = secrets.token_urlsafe(32)
        conn = get_connection()
        _setup(conn)
        conn.execute("UPDATE web_runs SET status = 'interrupted', finished_at = ? WHERE status = 'running'", (_now(),))
        conn.commit()

    def start(self, action: str, url: str | None = None) -> int:
        with self.lock:
            if self.active is not None:
                raise ValueError("A run is already active.")
            if action not in _COMMANDS and action != "Review application":
                raise ValueError("Unknown action.")
            if action == "Review application":
                if not url:
                    raise ValueError("Select one job first.")
                jobs = _load_jobs(
                    1, DEFAULTS["min_score"], DEFAULTS["max_job_age_days"], None, url, dashboard_review=True
                )
                if not jobs or not Path(jobs[0]["tailored_resume_path"]).expanduser().is_file():
                    raise ValueError("This job needs to pass the application checks and have a tailored CV.")
            conn = get_connection()
            cursor = conn.execute(
                "INSERT INTO web_runs(action, status, started_at) VALUES (?, 'running', ?)", (action, _now())
            )
            conn.commit()
            self.active = cursor.lastrowid
            threading.Thread(target=self._run, args=(self.active, action, url), daemon=True).start()
            return self.active

    def _event(self, run_id: int, stage: str, level: str, message: str) -> None:
        conn = get_connection()
        write_with_retry(
            conn, conn.execute,
            "INSERT INTO web_events(run_id, at, stage, level, message) VALUES (?, ?, ?, ?, ?)",
            (run_id, _now(), stage, level, message[:1500]),
        )

    def _pipeline(self, run_id: int, args: list[str]) -> str:
        env = {**os.environ, "NO_COLOR": "1", "PYTHONUNBUFFERED": "1"}
        stage = "Setup"
        warnings = False
        with subprocess.Popen(
            [sys.executable, "-m", "applypilot", *args], stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace", env=env,
        ) as process:
            for raw in process.stdout:
                line = raw.strip()
                current_stage = _STAGE.match(line)
                if current_stage:
                    stage = current_stage[1]
                if not line or line[0] in "═╔║╚┏┓┗┛┡┢┩└┘┌┐╭╰╮╯│┃┌┬┼":
                    continue
                match = _LOG_LINE.match(line)
                level, message = match.groups() if match else ("INFO", line)
                warnings |= level in {"ERROR", "WARNING", "CRITICAL"}
                self._event(run_id, stage, level, message)
            if process.wait() != 0:
                return "failed"
        return "completed_with_warnings" if warnings else "completed"

    def _ask(self, run_id: int, stage: str, message: str, page=None) -> str:
        if stage == "profile":
            return "PROFILE VERIFIED"  # Explicitly confirmed when starting the dashboard review.
        if stage == "verification":
            return ""  # Verification needs the user to finish directly on the employer site.
        preview = None
        if page is not None:
            from playwright.sync_api import Error as PlaywrightError

            try:
                preview = page.screenshot(full_page=True, type="jpeg", quality=55, timeout=6000)
            except PlaywrightError:
                if self.headless and stage == "submit":
                    self._event(run_id, "Application", "WARNING", "The form preview failed. Submission cancelled.")
                    return ""
        with self.lock:
            self.answer.clear()
            self.reply = ""
            self.review = {
                "id": secrets.token_urlsafe(16), "stage": stage, "url": page.url if page else None,
                "preview": preview,
            }
        self._event(run_id, "Application", "INFO", message.split("?")[0].split(" Type ")[0])
        self.answer.wait(timeout=600)
        with self.lock:
            self.review = None
            return self.reply

    def respond(self, review_id: str, approved: bool) -> None:
        with self.lock:
            if self.review is None or self.review["id"] != review_id:
                raise ValueError("This review has expired. Refresh the dashboard.")
            self.reply = _REVIEW_REPLIES[self.review["stage"]] if approved else ""
            self.review = None
            self.answer.set()

    def _run(self, run_id: int, action: str, url: str | None) -> None:
        status = "failed"
        try:
            if action in _COMMANDS:
                status = self._pipeline(run_id, _COMMANDS[action])
            else:
                def ask(stage, message, page=None):
                    return self._ask(run_id, stage, message, page)

                completed = run_browser_apply(
                    min_score=DEFAULTS["min_score"], max_age_days=DEFAULTS["max_job_age_days"],
                    target_url=url, headless=self.headless, reviewer=ask,
                    report=lambda message: self._event(run_id, "Application", "INFO", message),
                )
                status = "submitted" if completed else "review_ended"
        except Exception as exc:  # noqa: BLE001 - Report unexpected worker failures in run activity.
            self._event(run_id, "Application" if url else "Run", "ERROR", str(exc).split("\n")[0])
        finally:
            try:
                conn = get_connection()
                write_with_retry(
                    conn, conn.execute, "UPDATE web_runs SET status = ?, finished_at = ? WHERE id = ?",
                    (status, _now(), run_id),
                )
            finally:
                with self.lock:
                    self.active = self.review = None

    def snapshot(self, conn, run_id: int | None = None) -> dict:
        runs = _runs(conn)
        selected = run_id if run_id is not None else (runs[0]["id"] if runs else None)
        with self.lock:
            active = self.active
            review = {key: value for key, value in self.review.items() if key != "preview"} if self.review else None
        stats = get_stats(conn)
        return {
            "jobs": _jobs(conn), "runs": runs, "events": _events(conn, selected) if selected else [],
            "active": active, "review": review,
            "stats": {key: stats.get(key, 0) for key in ("total", "scored", "tailored", "applied")},
            "min_score": DEFAULTS["min_score"],
        }


def serve(port: int, *, open_browser: bool, headless: bool) -> None:
    host = f"127.0.0.1:{port}"
    origin = f"http://{host}"

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send(self, payload, content_type="application/json", status=HTTPStatus.OK):
            if isinstance(payload, dict):
                payload = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
            )
            self.end_headers()
            self.wfile.write(payload)

        def local(self):
            return self.headers.get("Host") in (host, f"localhost:{port}")

        def authorized(self):
            return hmac.compare_digest(self.headers.get("X-ApplyPilot-Token", ""), dashboard.token)

        def do_GET(self):
            if not self.local():
                self.send({"error": "Open the dashboard using its local address."}, status=HTTPStatus.FORBIDDEN)
                return
            path = urlsplit(self.path).path
            if path == "/":
                content = (_UI / "index.html").read_bytes().replace(b"__SESSION_TOKEN__", dashboard.token.encode())
                self.send(content, "text/html; charset=utf-8")
            elif path in _ASSETS:
                filename, content_type = _ASSETS[path]
                self.send((_UI / filename).read_bytes(), content_type)
            elif self.authorized() and (path == "/api/state" or re.fullmatch(r"/api/state/\d+", path)):
                run_id = int(path.rsplit("/", 1)[1]) if path != "/api/state" else None
                self.send(dashboard.snapshot(get_connection(), run_id))
            elif self.authorized() and path.startswith("/api/preview/"):
                with dashboard.lock:
                    review = dashboard.review
                    preview = review["preview"] if review and path.endswith("/" + review["id"]) else None
                if preview:
                    self.send(preview, "image/jpeg")
                else:
                    self.send({"error": "Preview unavailable."}, status=HTTPStatus.NOT_FOUND)
            else:
                self.send({"error": "Not found."}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self):
            allowed = self.headers.get("Origin") in (origin, f"http://localhost:{port}")
            if not self.local() or not allowed or not self.authorized():
                self.send({"error": "Invalid dashboard session."}, status=HTTPStatus.FORBIDDEN)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 10_000:
                    raise ValueError("Invalid request size.")
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise TypeError("Invalid request.")
                if self.path == "/api/run":
                    if body.get("action") == "Review application" and body.get("profile_verified") is not True:
                        raise ValueError("Confirm your profile before preparing an application.")
                    self.send({"id": dashboard.start(body["action"], body.get("url"))})
                elif self.path == "/api/review" and isinstance(body.get("approved"), bool):
                    dashboard.respond(body["id"], body["approved"])
                    self.send({"ok": True})
                else:
                    self.send({"error": "Unknown action."}, status=HTTPStatus.NOT_FOUND)
            except (ValueError, KeyError, TypeError) as exc:
                self.send({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)

    with ThreadingHTTPServer(("127.0.0.1", port), Handler) as server:
        dashboard = Dashboard(headless=headless)
        print(f"ApplyPilot dashboard: {origin}", flush=True)
        if open_browser:
            webbrowser.open(origin)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def run_mcp() -> None:
    """Start an MCP server with read-only access to the local dashboard database."""
    import sqlite3
    from contextlib import closing

    from mcp.types import ToolAnnotations

    try:
        from mcp.server.mcpserver import MCPServer
    except ModuleNotFoundError:
        from mcp.server.fastmcp import FastMCP as MCPServer

    mcp = MCPServer("ApplyPilot")
    read_only = ToolAnnotations(readOnlyHint=True)

    @mcp.tool(annotations=read_only)
    def ranked_jobs(limit: int = 10) -> list[dict]:
        """List the user's ranked jobs with fit scores, eligibility reasons and review status."""
        if not DB_PATH.is_file():
            return []
        with closing(sqlite3.connect(f"{DB_PATH.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            return _jobs(conn, max(1, min(limit, 50)))

    @mcp.tool(annotations=read_only)
    def recent_runs() -> list[dict]:
        """List recent dashboard runs and whether they completed, failed or produced warnings."""
        if not DB_PATH.is_file():
            return []
        with closing(sqlite3.connect(f"{DB_PATH.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            table = conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'web_runs'").fetchone()
            return _runs(conn) if table else []

    mcp.run(transport="stdio")
