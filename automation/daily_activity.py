#!/usr/bin/env python3
"""Maintain a transparent, daily activity ledger for SmartyVerse/SmartyVerse.

How it works
------------
The first run of each IST day creates ``activity/plans/YYYY-MM-DD.json`` with a
randomly chosen number of updates between 2 and 10.  The plan commit is update
1; the remaining targets are spread across the rest of the day with a minimum
spacing.  Later runs (every 30 minutes) check the plan and create at most one
ledger update when a target is due.

Every generated commit only touches files in ``activity/`` and records real
execution metadata: IST/UTC time, workflow run ID/URL, trigger, previous HEAD
commit, repository commit count, and the planned slot.  Existing source files
are never modified by this script.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import subprocess
import time
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
IST = timezone(timedelta(hours=5, minutes=30), name="IST")
ACTIVITY_DIR = ROOT / "activity"
PLANS_DIR = ACTIVITY_DIR / "plans"

MIN_COMMITS_PER_DAY = 2
MAX_COMMITS_PER_DAY = 10
MIN_GAP_MINUTES = 30
MIN_LEAD_MINUTES = 30
MAX_PUSH_ATTEMPTS = 3

LOG = logging.getLogger("daily-activity")


def env_bool(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def ist_now() -> datetime:
    """Current time in IST. ACTIVITY_NOW is an optional local-testing override."""
    override = os.environ.get("ACTIVITY_NOW")
    if override:
        parsed = datetime.fromisoformat(override)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=IST)
        return parsed.astimezone(IST)
    return datetime.now(IST)


def ceil_minute(value: datetime) -> datetime:
    base = value.replace(second=0, microsecond=0)
    return base if value == base else base + timedelta(minutes=1)


def git(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *args],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"git {' '.join(args)} failed ({result.returncode}): {detail}")
    return result


def ensure_identity() -> None:
    name = git("config", "user.name", check=False).stdout.strip()
    email = git("config", "user.email", check=False).stdout.strip()
    if not name or not email:
        raise RuntimeError(
            "Git identity is not configured. Configure user.name and user.email before running."
        )
    LOG.info("Git identity configured: %s", name)


def git_snapshot() -> tuple[str, str, str]:
    sha = git("rev-parse", "HEAD").stdout.strip()
    subject = git("log", "-1", "--pretty=%s").stdout.strip()
    count = git("rev-list", "--count", "HEAD").stdout.strip()
    return sha, subject, count


def run_meta() -> dict[str, str]:
    run_id = os.environ.get("GITHUB_RUN_ID", "local")
    server = os.environ.get("GITHUB_SERVER_URL", "").rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    run_url = f"{server}/{repo}/actions/runs/{run_id}" if server and repo and run_id != "local" else ""
    return {
        "run_id": run_id,
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", "1"),
        "run_url": run_url,
        "event": os.environ.get("GITHUB_EVENT_NAME", "local"),
        "workflow": os.environ.get("GITHUB_WORKFLOW", "local"),
        "actor": os.environ.get("GITHUB_ACTOR", "local"),
    }


def make_plan(now: datetime) -> dict:
    """Build a daily plan with a random 2-10 update count and varied target times."""
    day = now.date()
    day_end = datetime.combine(day, dt_time(23, 55), tzinfo=IST)
    earliest = ceil_minute(now + timedelta(minutes=MIN_LEAD_MINUTES))
    if earliest >= day_end:
        earliest = ceil_minute(now + timedelta(minutes=5))
    latest = max(day_end, earliest)

    # Cryptographically random daily count: 2 through 10 inclusive.
    commit_count = MIN_COMMITS_PER_DAY + secrets.randbelow(
        MAX_COMMITS_PER_DAY - MIN_COMMITS_PER_DAY + 1
    )
    target_count = commit_count - 1

    total_minutes = max(0, int((latest - earliest).total_seconds() // 60))
    max_slots = max(1, 1 + total_minutes // MIN_GAP_MINUTES)
    if target_count > max_slots:
        # Only relevant for a very late first run; keep the daily range valid.
        target_count = max_slots
        commit_count = target_count + 1

    targets: list[datetime] = []
    previous: datetime | None = None
    for index in range(target_count):
        remaining = target_count - 1 - index
        window_start = earliest + timedelta(
            minutes=int(total_minutes * index / target_count)
        )
        window_end = earliest + timedelta(
            minutes=int(total_minutes * (index + 1) / target_count)
        )
        if index == target_count - 1:
            window_end = latest

        feasible_low = window_start
        if previous is not None:
            feasible_low = max(
                feasible_low, previous + timedelta(minutes=MIN_GAP_MINUTES)
            )
        feasible_high = min(
            window_end, latest - timedelta(minutes=MIN_GAP_MINUTES * remaining)
        )
        if feasible_low > feasible_high:
            feasible_low = feasible_high
        span = max(0, int((feasible_high - feasible_low).total_seconds() // 60))
        chosen = feasible_low + timedelta(minutes=secrets.randbelow(span + 1))
        if previous is not None and chosen <= previous:
            chosen = previous + timedelta(minutes=MIN_GAP_MINUTES)
        if chosen > latest:
            chosen = latest
        targets.append(chosen)
        previous = chosen

    return {
        "date": day.isoformat(),
        "timezone": "Asia/Kolkata (IST, UTC+05:30)",
        "created_at": now.isoformat(timespec="seconds"),
        "commit_count": commit_count,
        "min_gap_minutes": MIN_GAP_MINUTES,
        "plan_slot": 1,
        "created_by_run": run_meta()["run_id"],
        "targets": [
            {
                "slot": index + 2,
                "at": target.isoformat(timespec="seconds"),
                "status": "pending",
            }
            for index, target in enumerate(targets)
        ],
    }


def load_plan(path: Path, expected_day: date) -> dict | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - surface a clear workflow error
        raise RuntimeError(f"Plan file {path} is not valid JSON: {exc}") from exc

    if data.get("date") != expected_day.isoformat():
        raise RuntimeError(
            f"Plan file {path} is for {data.get('date')!r}, expected {expected_day.isoformat()!r}"
        )
    count = data.get("commit_count")
    if not isinstance(count, int) or not MIN_COMMITS_PER_DAY <= count <= MAX_COMMITS_PER_DAY:
        raise RuntimeError(f"Plan {path} has invalid commit_count: {count!r}")
    targets = data.get("targets")
    if not isinstance(targets, list) or len(targets) != count - 1:
        raise RuntimeError(
            f"Plan {path} must contain exactly {count - 1} targets, found "
            f"{len(targets) if isinstance(targets, list) else 'none'}"
        )
    for index, target in enumerate(targets):
        if not isinstance(target, dict) or target.get("slot") != index + 2:
            raise RuntimeError(f"Plan {path} target {index} has an invalid slot")
        try:
            datetime.fromisoformat(target["at"])
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"Plan {path} target {index} has an invalid time: {exc}") from exc
        if target.get("status") not in {"pending", "done"}:
            raise RuntimeError(f"Plan {path} target {index} has an invalid status")
    return data


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def append_ledger(day: date, title: str, lines: list[str]) -> Path:
    path = ACTIVITY_DIR / f"{day.isoformat()}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        header = (
            f"# Daily activity ledger — {day.isoformat()} (IST)\n\n"
            "Automated, transparent activity log for `SmartyVerse/SmartyVerse`. "
            "Each section below is one commit created by the daily activity workflow. "
            "Entries record real execution metadata; no application code is changed here.\n\n"
        )
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(header)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"## {title}\n\n")
        for line in lines:
            handle.write(f"- {line}\n")
        handle.write("\n")
    return path


def entry_lines(
    now: datetime,
    meta: dict[str, str],
    sha: str,
    subject: str,
    commit_count: str,
    extras: list[str],
) -> list[str]:
    lines = [
        f"**Time:** {now.strftime('%H:%M:%S')} IST (`{now.isoformat(timespec='seconds')}`)",
        f"**Trigger:** `{meta['event']}` (run `{meta['run_id']}`, attempt {meta['run_attempt']})",
    ]
    if meta["run_url"]:
        lines.append(f"**Run:** {meta['run_url']}")
    else:
        lines.append("**Run:** local execution")
    lines.extend(
        [
            f"**Previous HEAD:** `{sha[:7]}` — {subject}",
            f"**Repository commits before this update:** {commit_count}",
        ]
    )
    lines.extend(extras)
    return lines


def write_step_summary(day: date, action: str, extras: list[str]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [f"### Daily activity — {day.isoformat()} (IST)", "", f"- **Action:** {action}"]
    lines.extend(f"- {item}" for item in extras)
    with open(path, "a", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines) + "\n\n")


def commit_and_push(message: str, paths: list[Path]) -> None:
    rels = [str(path.relative_to(ROOT)).replace("\\", "/") for path in paths]
    missing = [rel for rel in rels if not (ROOT / rel).exists()]
    if missing:
        raise RuntimeError(f"Cannot commit missing paths: {', '.join(missing)}")

    git("add", "--", *rels)
    if git("diff", "--cached", "--quiet", "--", *rels, check=False).returncode == 0:
        raise RuntimeError("No staged changes to commit; refusing to create an empty commit")

    commit = git("commit", "-m", message, check=False)
    if commit.returncode != 0:
        detail = (commit.stderr or commit.stdout or "").strip()
        raise RuntimeError(f"git commit failed: {detail}")

    for attempt in range(1, MAX_PUSH_ATTEMPTS + 1):
        push = git("push", "origin", "HEAD:main", check=False)
        if push.returncode == 0:
            sha = git("rev-parse", "HEAD").stdout.strip()
            LOG.info("Pushed commit %s", sha[:12])
            return
        LOG.warning("Push attempt %d/%d failed: %s", attempt, MAX_PUSH_ATTEMPTS, (push.stderr or push.stdout).strip())
        if attempt < MAX_PUSH_ATTEMPTS:
            time.sleep(3 * attempt)
            pull = git("pull", "--rebase", "--autostash", "origin", "main", check=False)
            if pull.returncode != 0:
                git("rebase", "--abort", check=False)
                detail = (pull.stderr or pull.stdout or "").strip()
                raise RuntimeError(f"git pull --rebase failed while recovering from push rejection: {detail}")
    raise RuntimeError(f"git push failed after {MAX_PUSH_ATTEMPTS} attempts")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    dry_run = env_bool("DRY_RUN")
    force_next = env_bool("FORCE_NEXT")
    meta = run_meta()
    now = ist_now()
    day = now.date()
    plan_path = PLANS_DIR / f"{day.isoformat()}.json"
    log_path = ACTIVITY_DIR / f"{day.isoformat()}.md"

    LOG.info(
        "Daily activity tick: now=%s dry_run=%s force_next=%s run=%s event=%s",
        now.isoformat(timespec="seconds"),
        dry_run,
        force_next,
        meta["run_id"],
        meta["event"],
    )

    if not dry_run:
        git("pull", "--ff-only", "origin", "main")
        ensure_identity()
    else:
        LOG.info("Dry-run mode: no files will be written and no git pull/commit/push will run")

    plan = load_plan(plan_path, day)

    if plan is None:
        plan = make_plan(now)
        count = plan["commit_count"]
        target_times = [datetime.fromisoformat(target["at"]) for target in plan["targets"]]
        sha, subject, commit_count = git_snapshot()
        extras = [
            f"**Planned updates today:** {count} (randomly selected, {MIN_COMMITS_PER_DAY}–{MAX_COMMITS_PER_DAY} range)",
            "**Planned target slots (IST):** "
            + ", ".join(f"#{target['slot']} {datetime.fromisoformat(target['at']).strftime('%H:%M')}" for target in plan["targets"]),
            f"**Minimum spacing:** {MIN_GAP_MINUTES} minutes",
            f"**Action:** daily plan initialized; this commit is update 1 of {count}",
        ]
        lines = entry_lines(now, meta, sha, subject, commit_count, extras)
        title = f"{now.strftime('%H:%M')} IST — update 1 of {count} · daily plan initialized"
        summary_extras = [
            f"Planned commits today: **{count}**",
            "Targets (IST): "
            + ", ".join(target.strftime("%H:%M") for target in target_times),
        ]
        if dry_run:
            LOG.info("Dry-run: would create plan: %s", json.dumps(plan, ensure_ascii=False))
            write_step_summary(day, "dry-run — would create today's plan (no commit)", summary_extras)
            return 0

        write_json(plan_path, plan)
        append_ledger(day, title, lines)
        commit_and_push(
            f"activity: create daily plan for {day.isoformat()} ({count} updates)",
            [plan_path, log_path],
        )
        LOG.info("Created daily plan with %d planned commits", count)
        write_step_summary(day, f"committed update 1/{count} — daily plan initialized", summary_extras)
        return 0

    pending = [target for target in plan["targets"] if target.get("status") == "pending"]
    if not pending:
        LOG.info("All %d planned updates for %s are complete; nothing to do", plan["commit_count"], day.isoformat())
        write_step_summary(day, "no-op — all planned updates already complete", [])
        return 0

    due: list[tuple[datetime, dict]] = []
    for target in pending:
        target_time = datetime.fromisoformat(target["at"])
        if target_time <= now:
            due.append((target_time, target))

    chosen: dict | None = None
    forced = False
    if due:
        due.sort(key=lambda item: item[0])
        chosen = due[0][1]
    elif force_next:
        chosen = min(pending, key=lambda target: datetime.fromisoformat(target["at"]))
        forced = True

    if chosen is None:
        next_target = min(pending, key=lambda target: datetime.fromisoformat(target["at"]))
        next_time = datetime.fromisoformat(next_target["at"]).strftime("%H:%M")
        LOG.info(
            "Nothing due at %s; next target is slot %s at %s IST",
            now.strftime("%H:%M"),
            next_target["slot"],
            next_time,
        )
        write_step_summary(
            day,
            "no-op — nothing due yet",
            [f"Next target: slot {next_target['slot']} at {next_time} IST"],
        )
        return 0

    slot = chosen["slot"]
    count = plan["commit_count"]
    scheduled_at = datetime.fromisoformat(chosen["at"])
    sha, subject, commit_count = git_snapshot()
    extras = [
        f"**Scheduled target:** slot {slot} of {count} at {scheduled_at.strftime('%H:%M')} IST",
        f"**Recorded update:** {slot} of {count}",
    ]
    if forced:
        extras.append("**Manual test override:** `force_next=true` executed this target ahead of its planned time")
    lines = entry_lines(now, meta, sha, subject, commit_count, extras)
    title = f"{now.strftime('%H:%M')} IST — update {slot} of {count}" + (" · manual test" if forced else "")
    summary_extras = [
        f"Update **{slot} of {count}**",
        f"Scheduled target: {scheduled_at.strftime('%H:%M')} IST",
        f"Trigger: `{meta['event']}`",
    ]
    if forced:
        summary_extras.append("Executed early via manual `force_next` test input")

    if dry_run:
        LOG.info("Dry-run: would record update %s/%s for target %s", slot, count, chosen["at"])
        write_step_summary(day, f"dry-run — would commit update {slot}/{count} (no commit)", summary_extras)
        return 0

    chosen["status"] = "done"
    chosen["done_at"] = now.isoformat(timespec="seconds")
    chosen["run_id"] = meta["run_id"]
    chosen["trigger"] = meta["event"]
    if forced:
        chosen["forced"] = True
    if all(target.get("status") == "done" for target in plan["targets"]):
        plan["completed_at"] = now.isoformat(timespec="seconds")

    write_json(plan_path, plan)
    append_ledger(day, title, lines)
    message = (
        f"activity: log update {slot}/{count} for {day.isoformat()} at {now.strftime('%H:%M')} IST"
        + (" (manual test)" if forced else "")
    )
    commit_and_push(message, [plan_path, log_path])
    LOG.info("Recorded update %s/%s for %s", slot, count, day.isoformat())
    write_step_summary(day, f"committed update {slot}/{count}", summary_extras)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:  # noqa: BLE001 - log a clear error and fail the workflow
        LOG.exception("Daily activity workflow failed: %s", exc)
        raise SystemExit(1)
