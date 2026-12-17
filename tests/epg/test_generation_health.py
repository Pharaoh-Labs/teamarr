"""Dashboard health follows generation outcomes and actual cron slots."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from teamarr.database.settings import update_scheduler_settings
from teamarr.database.stats import create_run, save_run
from teamarr.services import generation_health


def _record_run(conn, status, finished_at):
    run = create_run(conn, run_type="full_epg")
    run.started_at = finished_at - timedelta(minutes=2)
    run.completed_at = finished_at
    run.duration_ms = 120_000
    run.status = status
    save_run(conn, run)


def test_success_stays_visible_after_recent_history_fills_with_failures(db_conn, monkeypatch):
    now = datetime(2026, 12, 13, 12, tzinfo=UTC)
    monkeypatch.setattr(generation_health, "scheduler_now", lambda: now)
    success_at = now - timedelta(hours=2)
    _record_run(db_conn, "completed", success_at)
    for minutes_ago in range(12, 0, -1):
        _record_run(db_conn, "failed", now - timedelta(minutes=minutes_ago))
    create_run(db_conn, run_type="full_epg")

    health = generation_health.get_generation_health(db_conn)
    assert health["last_success"]["finished_at"] == success_at
    assert health["unresolved_attempt"]["status"] == "failed"
    assert health["unresolved_attempt"]["finished_at"] == now - timedelta(minutes=1)

    _record_run(db_conn, "completed", now)

    health = generation_health.get_generation_health(db_conn)
    assert health["last_success"]["finished_at"] == now
    assert health["unresolved_attempt"] is None


def test_two_missed_slots_allow_start_grace_and_active_run(db_conn, monkeypatch):
    zone = ZoneInfo("America/New_York")
    now = datetime(2026, 12, 13, 12, 30, tzinfo=zone)
    active = False
    monkeypatch.setattr(generation_health, "scheduler_now", lambda: now)
    monkeypatch.setattr(generation_health, "is_in_progress", lambda: active)
    monkeypatch.setattr(
        generation_health,
        "get_scheduler_status",
        lambda: {"running": True, "cron_expression": "*/15 * * * *"},
    )
    _record_run(db_conn, "completed", now.replace(minute=4))

    health = generation_health.get_generation_health(db_conn)
    assert health["next_run_at"] == now.replace(minute=45).isoformat()
    assert health["overdue"] is False

    now += timedelta(minutes=1)
    assert generation_health.get_generation_health(db_conn)["overdue"] is True

    active = True
    assert generation_health.get_generation_health(db_conn)["overdue"] is False

    active = False
    _record_run(db_conn, "failed", now)
    health = generation_health.get_generation_health(db_conn)
    assert health["overdue"] is False
    assert health["unresolved_attempt"]["status"] == "failed"

    now += timedelta(hours=2)
    update_scheduler_settings(db_conn, enabled=False)
    health = generation_health.get_generation_health(db_conn)
    assert health["schedule"] == "manual"
    assert health["next_run_at"] is None
    assert health["overdue"] is False
