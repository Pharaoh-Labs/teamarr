"""Dashboard generation status from retained run history and the scheduler."""

from datetime import datetime
from sqlite3 import Connection

from teamarr.config.runtime import scheduler_enabled
from teamarr.consumers.generation_status import is_in_progress
from teamarr.consumers.scheduler import (
    get_scheduler_status,
    next_cron_run,
    scheduler_now,
    seconds_until,
)
from teamarr.database.settings import get_epg_settings, get_scheduler_settings
from teamarr.database.stats import get_generation_outcomes

MISSED_RUN_GRACE_SECONDS = 60
STALE_AFTER_SECONDS = 24 * 60 * 60
VERY_STALE_AFTER_SECONDS = 3 * 24 * 60 * 60


def _seconds_past(moment: datetime, now: datetime) -> float:
    """Real seconds from ``moment`` to ``now``, both aware."""
    return seconds_until(now, moment)


def _freshness(finished_at: datetime, now: datetime) -> str:
    """Grade the age of a success: stale after a day, very_stale after three days."""
    age = _seconds_past(finished_at, now)
    if age >= VERY_STALE_AFTER_SECONDS:
        return "very_stale"
    if age >= STALE_AFTER_SECONDS:
        return "stale"
    return "fresh"


def get_generation_health(conn: Connection) -> dict:
    """Summarize the latest attempt, last success, and current generation schedule.

    With scheduling off there is no slot to miss, so the last success is graded
    by age in ``last_success_freshness`` instead. With scheduling on that key
    stays None and missed runs show through ``overdue``.
    """
    last, success = get_generation_outcomes(conn)
    in_progress = is_in_progress()
    health = {
        "last_success": success,
        "last_success_freshness": None,
        "unresolved_attempt": last if last != success else None,
        "in_progress": in_progress,
        "schedule": "manual",
        "next_run_at": None,
        "overdue": False,
    }
    if not scheduler_enabled() or not get_scheduler_settings(conn).enabled:
        if success and success["finished_at"]:
            health["last_success_freshness"] = _freshness(success["finished_at"], scheduler_now())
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
            health["overdue"] = _seconds_past(second_due, now) >= MISSED_RUN_GRACE_SECONDS
    except (ValueError, KeyError):
        # An invalid or impossible schedule must not break the Dashboard.
        pass

    return health
