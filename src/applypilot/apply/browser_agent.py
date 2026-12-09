"""Gemini-assisted Playwright application workflow.

Human approval is required for every final submission. This module does not
solve CAPTCHAs, bypass MFA, create accounts, or guess eligibility answers.
"""
from __future__ import annotations
import json, logging, re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from applypilot.config import DEFAULTS, PROFILE_PATH
from applypilot.database import get_connection, write_with_retry

log = logging.getLogger(__name__)

_REVIEW_GATE = """
    eligibility = 'eligible'
    AND eligibility_status = 'eligible'
    AND applicant_eligibility = 'eligible'
    AND candidate_suitability = 'suitable'
    AND lower(coalesce(review_decision, '')) NOT IN ('rejected', 'hold')
    AND (
        (decision_route = 'auto_apply_queue' AND auto_apply_qualified = 1)
        OR decision_route = 'manual_review'
    )
"""
_APPLICATION_GATE = _REVIEW_GATE + """
    AND (decision_route != 'manual_review' OR lower(coalesce(review_decision, '')) = 'approved')
"""
_PENDING_STATUS = (
    "(apply_status IS NULL OR apply_status = 'failed') "
    f"AND coalesce(apply_attempts, 0) < {DEFAULTS['max_apply_attempts']}"
)


def _reserve_submission(conn, job_url: str, application_url: str, *, dashboard_approved=False) -> bool:
    """Reserve a reviewed job before clicking submit so an uncertain result remains on hold."""
    gate = _REVIEW_GATE if dashboard_approved else _APPLICATION_GATE
    approval = ", review_decision = 'approved', reviewed_at = :now" if dashboard_approved else ""
    cursor = conn.cursor()
    now = datetime.now(timezone.utc).isoformat()
    write_with_retry(
        conn,
        cursor.execute,
        f"""
        UPDATE jobs
        SET apply_status = 'needs_human', last_attempted_at = :now,
            apply_attempts = coalesce(apply_attempts, 0) + 1,
            needs_human_reason = 'submission_confirmation_pending',
            needs_human_url = :destination,
            needs_human_instructions = 'Check the employer site before retrying.'
        {approval}
        WHERE url = :job_url AND {_PENDING_STATUS} AND {gate}
          AND coalesce(nullif(application_url, ''), url) = :destination
          AND NOT EXISTS (
              SELECT 1 FROM jobs AS other
              WHERE other.url != jobs.url
                AND coalesce(nullif(other.application_url, ''), other.url) = :destination
                AND other.apply_status IN ('applied', 'in_progress', 'needs_human')
          )
        """,
        {"now": now, "destination": application_url, "job_url": job_url},
    )
    return cursor.rowcount == 1


def _load_jobs(limit, min_score, max_age_days, max_score, target_url, *, dashboard_review=False):
    conn = get_connection()
    clauses = ["tailored_resume_path IS NOT NULL", _PENDING_STATUS,
               _REVIEW_GATE if dashboard_review else _APPLICATION_GATE, "COALESCE(fit_score,0) >= ?"]
    params = [min_score]
    if max_score is not None:
        clauses.append("fit_score <= ?"); params.append(max_score)
    if max_age_days > 0:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat()
        clauses.append("(discovered_at IS NULL OR julianday(discovered_at) >= julianday(?))")
        params.append(cutoff)
    if target_url:
        clauses.append("url = ?"); params.append(target_url)
    sql = ("SELECT url,title,company,site,fit_score,application_url,tailored_resume_path,cover_letter_path "
           "FROM jobs WHERE " + " AND ".join(clauses) +
           " ORDER BY fit_score DESC, discovered_at DESC LIMIT ?")
    params.append(max(1, limit))
    return [dict(row) for row in conn.execute(sql, params).fetchall()]

def _placeholder_paths(value, prefix=""):
    """Find template/sample values that must never be submitted as real data."""
    found = []
    if isinstance(value, dict):
        for key, child in value.items():
            found.extend(_placeholder_paths(child, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            found.extend(_placeholder_paths(child, f"{prefix}[{index}]"))
    elif isinstance(value, str):
        lowered = value.strip().lower()
        if (lowered.startswith("your_") or "your.email@example.com" in lowered
                or lowered in {"your city", "your state/province", "your country",
                               "your university", "company a", "company b",
                               "project x", "project y", "your preferred name"}):
            found.append(prefix)
    return found

def _profile_facts(profile):
    personal = profile.get("personal", {})
    return {"personal": {k:v for k,v in personal.items()
                         if k not in {"password","job_site_password","ssn","national_id"}},
            "availability": profile.get("availability", {}),
            "experience": profile.get("experience", {}),
            "skills_boundary": profile.get("skills_boundary", {})}

def _suggest_answers(page, profile):
    from applypilot.llm import get_client
    fields = page.locator("input:not([type=hidden]):not([type=submit]):not([type=password]), textarea, select")
    visible = []
    for i in range(min(fields.count(), 80)):
        field = fields.nth(i)
        try:
            if not field.is_visible() or not field.is_enabled(): continue
            label = field.get_attribute("aria-label") or field.get_attribute("placeholder") or field.get_attribute("name") or ""
            field_id = field.get_attribute("id")
            if field_id:
                try: label = page.locator(f'label[for="{field_id}"]').inner_text(timeout=300)
                except Exception: pass
            if not label:
                label = field.evaluate("(el) => el.parentElement?.innerText?.slice(0,160) || ''")
            visible.append({"index":i,"label":re.sub(r"\s+"," ",label).strip()[:180],
                            "type":field.get_attribute("type") or field.evaluate("(el)=>el.tagName.toLowerCase()"),
                            "name":field.get_attribute("name") or ""})
        except Exception: continue
    if not visible: return {}
    prompt = ("Map form labels to exact profile facts. Return ONLY a JSON object keyed by numeric field index. "
              "Never invent or infer. Leave unknown fields blank. Never answer EEO, disability, veteran, "
              "criminal-history, sponsorship, work authorization, salary, or legal questions unless the exact "
              "answer is explicitly stated in the profile. Never provide passwords.\nPROFILE_FACTS=" +
              json.dumps(_profile_facts(profile),ensure_ascii=False) +
              "\nVISIBLE_FIELDS="+json.dumps(visible,ensure_ascii=False))
    raw = get_client().ask(prompt, temperature=0, max_tokens=1200)
    match = re.search(r"\{[\s\S]*\}", raw)
    if not match: return {}
    data = json.loads(match.group(0))
    return {str(k):str(v) for k,v in data.items()
            if str(k).isdigit() and isinstance(v,(str,int,float)) and str(v).strip()}

def _fill_fields(page, answers):
    fields = page.locator("input:not([type=hidden]):not([type=submit]):not([type=password]), textarea, select")
    filled = 0
    for key,value in answers.items():
        try:
            field = fields.nth(int(key))
            if not field.is_visible() or not field.is_enabled(): continue
            kind = (field.get_attribute("type") or "").lower()
            if kind in {"checkbox","radio","file"}: continue
            if field.evaluate("(el)=>el.tagName.toLowerCase()") == "select":
                options=field.locator("option"); exact=None
                for j in range(options.count()):
                    option=options.nth(j)
                    if option.inner_text().strip().casefold()==value.casefold():
                        exact=option.get_attribute("value"); break
                if exact is not None: field.select_option(exact); filled+=1
            else:
                field.fill(value); filled+=1
        except Exception as exc: log.debug("Could not fill field %s: %s",key,exc)
    return filled

def run_browser_apply(limit=1,min_score=8,max_age_days=14,max_score=None,
                      target_url=None,headless=False,dry_run=False, *, reviewer=None, report=print):
    if not PROFILE_PATH.exists():
        raise FileNotFoundError(f"Profile not found: {PROFILE_PATH}. Run applypilot init first.")
    profile=json.loads(PROFILE_PATH.read_text(encoding="utf-8"))
    if not isinstance(profile, dict):
        raise ValueError("The profile must be a JSON object. Re-run applypilot init and review profile.json.")
    if reviewer is None:
        def ask(stage, message, page=None):
            return input(message).strip()
    else:
        ask = reviewer
    verified = ask(
        "profile",
        "Have you reviewed profile.json and confirmed your details? Type PROFILE VERIFIED: ",
    )
    if verified != "PROFILE VERIFIED":
        report("Stopped. Review profile.json before using application assistance.")
        return 0
    placeholders = _placeholder_paths(profile)
    if placeholders:
        raise ValueError("Template values remain in profile.json and must be replaced before applying: "
                         + ", ".join(placeholders[:12]))
    jobs = _load_jobs(
        limit, min_score, max_age_days, max_score, target_url, dashboard_review=reviewer is not None
    )
    if not jobs:
        report("No eligible jobs with tailored resumes are ready."); return 0
    if dry_run:
        report("DRY RUN — no browser launched and no application data changed.")
        for job in jobs:
            report(f"{job.get('title') or 'Untitled'} — {job.get('company') or 'Unknown company'} (score {job.get('fit_score')})")
            report(f"  URL: {job.get('application_url') or job['url']}")
            report(f"  Resume: {job.get('tailored_resume_path')}")
        return 0
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("Playwright is missing. Install dependencies and run playwright install chromium.") from exc
    completed=0
    with sync_playwright() as p:
        browser=p.chromium.launch(headless=headless)
        context=browser.new_context()
        page=context.new_page()
        for job in jobs:
            url=job.get("application_url") or job["url"]
            parsed=urlparse(url)
            if parsed.scheme not in {"http","https"} or not parsed.netloc:
                log.warning("Skipping invalid application URL: %s",url); continue
            report(f"\n{job.get('title') or 'Untitled'} — {job.get('company') or parsed.netloc} (score {job.get('fit_score')})")
            report(url)
            page.goto(url,wait_until="domcontentloaded",timeout=60000); page.wait_for_timeout(1500)
            body=(page.locator("body").inner_text(timeout=5000) or "").lower()
            if any(token in body for token in ("verify you are human","captcha","security challenge")):
                report("Human verification detected. Complete it yourself; no bypass will be attempted.")
                answer = ask("verification", "Press Enter after completing verification, or Ctrl+C to stop...", page)
                if reviewer is not None and answer != "CONTINUE":
                    continue
            answers=_suggest_answers(page,profile)
            filled=_fill_fields(page,answers)
            resume=Path(job["tailored_resume_path"]).expanduser()
            uploaded = False
            if resume.is_file():
                uploads=page.locator('input[type="file"]')
                if uploads.count():
                    try:
                        uploads.first.set_input_files(str(resume))
                        uploaded = True
                    except Exception as exc:
                        log.warning("Resume upload needs manual attention: %s", exc)
            if reviewer is not None and not uploaded:
                report("The tailored CV could not be uploaded. Open the employer listing to apply manually.")
                continue
            if job.get("cover_letter_path"): report(f"Cover letter prepared: {job['cover_letter_path']}")
            report(f"Filled {filled} profile-grounded fields. Review every field and document.")
            reviewed_page = page.url
            approval = ask(
                "submit", "Type SUBMIT to authorize this one submission, or press Enter to stop: ", page
            )
            if approval!="SUBMIT":
                report("Not submitted. Finish manually in the open browser."); continue
            submit=page.locator('button[type="submit"], input[type="submit"]')
            if page.url != reviewed_page or submit.count() != 1:
                report("Submission control is ambiguous. Nothing submitted."); continue
            conn = get_connection()
            if not _reserve_submission(conn, job["url"], url, dashboard_approved=reviewer is not None):
                report("Submission skipped. The review decision or application status has changed.")
                continue
            submit.first.click(timeout=10000)
            page.wait_for_timeout(2500)
            confirmation = ask(
                "confirmation", "Did the employer confirm submission? Type YES to record it: ", page
            )
            if confirmation == "YES":
                now = datetime.now(timezone.utc).isoformat()
                write_with_retry(
                    conn,
                    conn.execute,
                    """
                    UPDATE jobs
                    SET apply_status = 'applied', applied_at = ?, apply_category = 'applied',
                        needs_human_reason = NULL, needs_human_url = NULL, needs_human_instructions = NULL
                    WHERE url = ?
                    """,
                    (now, job["url"]),
                )
                completed += 1
                report("Recorded as applied.")
            else:
                report("Submission on hold. Verify the result in the employer portal.")
        context.close(); browser.close()
    return completed
