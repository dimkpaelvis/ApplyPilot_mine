# Google Sheets review queue

ApplyPilot keeps SQLite as its source of truth. Google Sheets is a review surface only; it does not submit applications.

## Secrets

Set these Codespaces repository secrets:

- `GOOGLE_SERVICE_ACCOUNT_JSON`: the complete service-account JSON document.
- `GOOGLE_SHEET_ID`: the spreadsheet ID (not the full URL). The integration also accepts the canonical spreadsheet URL.

Share the spreadsheet with the service account's `client_email` as an Editor. Never commit the JSON key or print it in logs.

## Verify write access

After restarting the Codespace so secrets are injected:

```bash
applypilot sheets-test
```

This creates a uniquely named temporary tab, writes and clears a test cell, then deletes that tab. It does not modify the review tab.

## Synchronise the review queue

```bash
applypilot sheets-sync --dry-run
applypilot sheets-sync
# Or run the normal pipeline and sync the sheet at the end:
applypilot run --sync-sheets
```

Run one sync at a time for a given spreadsheet. Each run checks the tab header and rejects duplicate Job IDs before importing decisions. If a sync stops after an append, rerun the sync to read the current sheet before writing again.

The default tab is `Job Review`; override it with `--tab "My Review Tab"`.

The integration imports reviewer decisions first, then refreshes the ApplyPilot-owned columns. It upserts by stable job URL, so repeat syncs update existing rows instead of appending duplicates.

### Sheet ownership

- ApplyPilot owns columns A:P and S.
- The reviewer owns column Q (Review Decision) and R (Review Notes).
- Allowed decisions are `approve`, `reject`, and `hold`.
- Blank or unrecognised decisions are ignored.
- SQLite remains authoritative for job data and application status.

## Application gate

A job must pass discovery eligibility, applicant eligibility and candidate suitability. A `manual_review` job also requires an explicit `approved` decision imported from Sheets. An `auto_apply_queue` job must have the configured auto-apply qualification enabled. In either case, the Playwright application flow still asks for the exact `SUBMIT` confirmation for each individual application. Editing a cell never submits an application.

To route jobs that pass every configured flexible criterion into `auto_apply_queue`, set `matching.auto_apply.enabled: true` in `~/.applypilot/searches.yaml` after validating a representative sample. Leave it `false` during initial rollout. Even when enabled, the browser agent still requires your per-job `SUBMIT` confirmation.

When the browser cannot confirm a submission, the job stays on hold. Check the employer portal first. Use `applypilot apply --mark-applied JOB_URL` for a confirmed submission, or `applypilot apply --mark-failed JOB_URL` if the employer did not receive it.

## Daily discovery quota

The example search configuration caps discovery at 50 new unique job URLs per London calendar day across all discovery sources. Duplicates do not consume the quota. Change `defaults.daily_unique_job_limit` in `~/.applypilot/searches.yaml` to another positive number; set it to `0` to disable the cap. The quota limits new records stored in SQLite, not the number of source queries or raw listings fetched, so source rate limits still apply.

## Operational notes

- Start with a small sample and inspect the reasons for each route.
- A generic "Remote" label does not establish UK applicant eligibility.
- Unknown applicant-country or work-authorisation evidence stays in review.
- Listings that state fixed daytime hours or require core-hours coverage are flagged for schedule review.
- The spreadsheet is not a secure place for passwords, national IDs, or other secrets; the exported queue contains job and decision metadata only.
