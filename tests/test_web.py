"""Regression coverage for the dashboard and application approval boundary."""

from unittest.mock import MagicMock

import pytest

from applypilot import web
from applypilot.apply import browser_agent


def test_dashboard_records_events_and_review_nonce(tmp_db, monkeypatch):
    conn = tmp_db()
    monkeypatch.setattr(web, "get_connection", lambda: conn)
    dashboard = web.Dashboard(headless=True)
    run_id = conn.execute(
        "INSERT INTO web_runs(action, status, started_at) VALUES ('Review application', 'running', 'now')"
    ).lastrowid
    conn.commit()

    def respond(**kwargs):
        review_id = dashboard.snapshot(conn)["review"]["id"]
        with pytest.raises(ValueError, match="expired"):
            dashboard.respond("another-form", True)
        dashboard.respond(review_id, True)
        with pytest.raises(ValueError, match="expired"):
            dashboard.respond(review_id, True)

    monkeypatch.setattr(dashboard.answer, "wait", respond)
    assert dashboard._ask(run_id, "submit", "Review application") == "SUBMIT"
    snapshot = dashboard.snapshot(conn)
    assert snapshot["review"] is None
    assert snapshot["events"][0]["stage"] == "Application"
    assert snapshot["events"][0]["level"] == "INFO"


@pytest.mark.parametrize(
    "approval, confirmation, expected_status",
    [("", "", None), ("SUBMIT", "", "needs_human"), ("SUBMIT", "YES", "applied")],
)
def test_review_controls_submission_of_one_job(
    tmp_db, tmp_path, monkeypatch, seed_job, approval, confirmation, expected_status,
):
    import playwright.sync_api

    conn = tmp_db()
    profile = tmp_path / "profile.json"
    profile.write_text("{}", encoding="utf-8")
    cv = tmp_path / "cv.docx"
    cv.touch()
    attributes = {
        "decision_route": "manual_review", "eligibility": "eligible", "eligibility_status": "eligible",
        "applicant_eligibility": "eligible", "candidate_suitability": "suitable", "fit_score": 9,
        "tailored_resume_path": str(cv),
    }
    job = seed_job(conn, **attributes)
    other = seed_job(conn, **attributes)
    assert web._jobs(conn)[0]["reviewable"] == 1
    monkeypatch.setattr(browser_agent, "PROFILE_PATH", profile)
    monkeypatch.setattr(browser_agent, "get_connection", lambda: conn)
    monkeypatch.setattr(browser_agent, "_suggest_answers", lambda page, data: {})
    monkeypatch.setattr(browser_agent, "_fill_fields", lambda page, answers: 0)
    driver = MagicMock()
    monkeypatch.setattr(playwright.sync_api, "sync_playwright", lambda: driver)
    page = driver.__enter__.return_value.chromium.launch.return_value.new_context.return_value.new_page.return_value
    page.url = job["url"]
    body = MagicMock()
    body.inner_text.return_value = "Application form"
    upload, submit = MagicMock(), MagicMock()
    upload.count.return_value = submit.count.return_value = 1
    page.locator.side_effect = lambda selector: {
        "body": body, 'input[type="file"]': upload, 'button[type="submit"], input[type="submit"]': submit,
    }[selector]

    def review(stage, message, page=None):
        assert submit.first.click.call_count == int(stage == "confirmation")
        return {"profile": "PROFILE VERIFIED", "submit": approval, "confirmation": confirmation}[stage]

    browser_agent.run_browser_apply(
        target_url=job["url"], max_age_days=0, reviewer=review, report=lambda text: None,
    )
    assert submit.first.click.call_count == int(bool(approval))
    assert page.goto.call_count == 1
    rows = {row["url"]: row for row in conn.execute("SELECT url, review_decision, apply_status FROM jobs")}
    assert rows[other["url"]]["apply_status"] is None
    assert rows[job["url"]]["apply_status"] == expected_status
    assert rows[job["url"]]["review_decision"] == ("approved" if approval else None)
