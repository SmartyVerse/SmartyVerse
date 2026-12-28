# Activity ledger

This folder is a transparent, automated activity log for `SmartyVerse/SmartyVerse`, maintained by:

- `.github/workflows/daily-activity.yml`
- `automation/daily_activity.py`

## What it does

- The workflow runs every 30 minutes on GitHub Actions (`ubuntu-latest`) and can also be started manually.
- On the first run after midnight IST, it randomly picks **2 to 10 updates** for the day.
- The plan-creation commit is update 1; the remaining updates are scheduled at varied times throughout the day with at least 30 minutes between targets.
- Each run creates at most one update, and only when a planned target is due.
- Every generated commit updates files only in `activity/` and records real execution metadata: IST/UTC timestamp, GitHub Actions run ID and URL, trigger, previous HEAD commit, repository commit count, and the planned slot.
- No application code, README files, or existing project files are modified by the activity workflow.
- No commit history is rewritten and no force-push is used.

## Files

- `activity/plans/YYYY-MM-DD.json` — the day's random count, target times, and duplicate-protection state.
- `activity/YYYY-MM-DD.md` — one human-readable section per generated commit.

## Manual testing

From the repository’s **Actions → Daily activity ledger → Run workflow**:

- Leave both inputs off to run a normal check (creates the plan if today’s plan does not exist yet, or records the next due update).
- Enable `dry_run` to inspect what would happen without changing the repository.
- Enable `force_next` to create the next pending planned update immediately for testing; it still counts toward the day's 2–10 update limit.

## Disabling

Disable or delete `.github/workflows/daily-activity.yml` in the GitHub Actions UI. Existing ledger files can stay as a historical record or be removed separately.
