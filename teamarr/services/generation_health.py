"""Dashboard generation status from retained run history and the scheduler."""

from sqlite3 import Connection

from teamarr.consumers.generation_status import is_in_progress
from teamarr.consumers.scheduler import (
    GENERATION_START_GRACE_SECONDS,
    get_scheduler_status,
    next_cron_run,
    scheduler_now,
    seconds_until,
)
from teamarr.database.settings import get_epg_settings, get_scheduler_settings
from teamarr.database.stats import get_generation_outcomes


def get_generation_health(conn: Connection) -> dict:
    """Summarize the latest attempt, last success, and current generation schedule."""
    last, success = get_generation_outcomes(conn)
    in_progress = is_in_progress()
    health = {
        "last_success": success,
        "unresolved_attempt": last if last != success else None,
        "in_progress": in_progress,
        "schedule": "manual",
        "next_run_at": None,
        "overdue": False,
    }
    if not get_scheduler_settings(conn).enabled:
        return health

    scheduler = get_scheduler_status()
    health["schedule"] = "unavailable"
    now = scheduler_now()
    cron = scheduler.get("cron_expression") or get_epg_settings(conn).cron_expression
    if not cron:
        cron = "0 * * * *"

    try:
        if scheduler.get("running"):
            health["next_run_at"] = next_cron_run(cron, now).isoformat()
            health["schedule"] = "scheduled"

        # Count slots after the last finished attempt, including failed attempts.
        # Never count slots during a run; long runs can span several cron ticks.
        if not in_progress and last and last["finished_at"]:
            first_due = next_cron_run(cron, last["finished_at"].astimezone(now.tzinfo))
            second_due = next_cron_run(cron, first_due)
            health["overdue"] = seconds_until(now, second_due) >= GENERATION_START_GRACE_SECONDS
    except (ValueError, KeyError):
        # An invalid or impossible schedule must not break the Dashboard.
        pass

    return health
