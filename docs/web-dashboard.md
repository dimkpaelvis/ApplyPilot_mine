# ApplyPilot dashboard

Activate your ApplyPilot virtual environment, then run:

```bash
python -m pip install -e .
python -m playwright install chromium
applypilot web
```

Open [http://127.0.0.1:8765](http://127.0.0.1:8765) if your browser does not open automatically. The app reuses your configured ApplyPilot database, profile, search settings and Gemini credentials. On a machine without a desktop, use `applypilot web --headless --no-open` and forward port 8765 privately to your local machine. The server listens on loopback.

## Find and review jobs

1. Choose **Search and rank jobs** to run discovery, enrichment and Gemini scoring. **Search employer feeds** limits discovery to Greenhouse, Lever and Ashby. This gives you a narrower search when aggregators return rate-limit warnings. Use **Score existing jobs** to process saved descriptions.
2. Open **Match details** to read the score rationale and eligibility results. Use **Prepare CVs** to generate tailored CVs for qualifying jobs.
3. Pick **Review application** on a job with a prepared CV and confirm your profile details. Inspect the prepared form and destination. **Approve & submit** instructs Playwright to click the submit control for that application. **Confirmed received** records a successful outcome once you see the employer's confirmation. **Leave on hold** keeps an uncertain outcome from being retried automatically.

Employers that require account sign-in, CAPTCHA, extra documents or unsupported forms may need manual application. The existing Google Sheets queue is available through **Sync Sheets**. Sheet decisions do not trigger the dashboard's submit action.

## Read run activity

The Run activity panel stores the last 30 runs for display and shows up to 250 events for the selected run. Each event includes its time, stage, and severity. A run can finish with warnings if a source was rate limited or a stage reported problems. A finished run and a zero-match shortlist answer different questions.

## Connect Codex

Register the local Model Context Protocol (MCP) server from the ApplyPilot directory:

```bash
codex mcp add applypilot -- "$PWD/.venv/bin/applypilot" mcp
codex mcp list
```

Use the actual virtual environment path if yours is named differently. In a new Codex session, ask “Show my top five ApplyPilot jobs and explain their ranking” or “Summarise recent ApplyPilot runs.” Codex gets read-only tools for ranked jobs and run summaries. If you use a custom `APPLYPILOT_DIR`, give Codex the same setting when registering the server with `--env APPLYPILOT_DIR=/absolute/path`.

Codex can launch `applypilot web --no-open` from a terminal. Gemini continues to score and tailor, and the dashboard processes application approvals.
