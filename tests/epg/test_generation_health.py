"""Dashboard health follows generation outcomes and actual cron slots."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from teamarr.database.settings import update_scheduler_settings
from teamarr.database.stats import create_run, save_run
from teamarr.services import generation_health


def _record_run(conn, status, finished_at):
    run = create_run(conn, run_type="full_epg")
    run.completed_at = finished_at
    run.duration_ms = 120_000
    run.status = status
    save_run(conn, run)


def _scheduled(monkeypatch, now, cron="0 * * * *"):
    monkeypatch.setattr(generation_health, "scheduler_now", lambda: now)
    monkeypatch.setattr(
        generation_health,
        "get_scheduler_status",
        lambda: {"running": True, "cron_expression": cron},
    )


def test_success_stays_visible_after_recent_history_fills_with_failures(db_conn, monkeypatch):
    now = datetime(2026, 12, 13, 12, tzinfo=UTC)
    monkeypatch.setattr(generation_health, "scheduler_now", lambda: now)
    monkeypatch.setattr(generation_health, "get_scheduler_status", lambda: {"running": False})
    success_at = now - timedelta(hours=2)
    _record_run(db_conn, "completed", success_at)
    for minutes_ago in range(12, 0, -1):
        _record_run(db_conn, "failed", now - timedelta(minutes=minutes_ago))
    create_run(db_conn, run_type="full_epg")

    health = generation_health.get_generation_health(db_conn)
    assert health["last_success"]["finished_at"] == success_at
    assert health["last_success_freshness"] is None
    assert health["unresolved_attempt"]["status"] == "failed"
    assert health["unresolved_attempt"]["finished_at"] == now - timedelta(minutes=1)
    assert health["schedule"] == "unavailable"
    assert health["next_run_at"] is None
    assert health["overdue"] is False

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
    assert health["last_success_freshness"] == "fresh"


def test_missed_runs_count_real_time_across_the_repeated_hour(db_conn, monkeypatch):
    zone = ZoneInfo("America/New_York")
    done = datetime(2026, 11, 1, 0, 30, tzinfo=zone)
    _scheduled(monkeypatch, done)
    _record_run(db_conn, "completed", done)

    def health_at(**clock):
        now = datetime(2026, 11, 1, 1, tzinfo=zone, **clock)
        monkeypatch.setattr(generation_health, "scheduler_now", lambda: now)
        return generation_health.get_generation_health(db_conn)

    first_pass = health_at(minute=0, second=30)
    assert first_pass["overdue"] is False
    assert first_pass["next_run_at"] == "2026-11-01T01:00:00-05:00"

    assert health_at(minute=30, fold=0)["overdue"] is False
    assert health_at(minute=0, second=30, fold=1)["overdue"] is False
    assert health_at(minute=1, fold=1)["overdue"] is True


def test_a_failed_first_run_still_counts_missed_slots(db_conn, monkeypatch):
    now = datetime(2026, 12, 13, 14, 1, tzinfo=UTC)
    _scheduled(monkeypatch, now)
    _record_run(db_conn, "failed", now.replace(hour=12))

    health = generation_health.get_generation_health(db_conn)
    assert health["last_success"] is None
    assert health["last_success_freshness"] is None
    assert health["unresolved_attempt"]["status"] == "failed"
    assert health["overdue"] is True


def test_runtime_scheduler_off_overrides_enabled_schedule(db_conn, monkeypatch):
    now = datetime(2026, 12, 13, 14, 1, tzinfo=UTC)
    monkeypatch.setattr(generation_health, "scheduler_now", lambda: now)
    monkeypatch.setattr(generation_health, "get_scheduler_status", lambda: {"running": False})
    update_scheduler_settings(db_conn, enabled=True)
    _record_run(db_conn, "completed", now - timedelta(days=2))
    _record_run(db_conn, "cancelled", now - timedelta(hours=5))

    monkeypatch.setenv("SCHEDULER", "on")
    health = generation_health.get_generation_health(db_conn)
    assert health["schedule"] == "unavailable"
    assert health["overdue"] is True

    monkeypatch.setenv("SCHEDULER", "off")
    health = generation_health.get_generation_health(db_conn)
    assert health["schedule"] == "manual"
    assert health["next_run_at"] is None
    assert health["overdue"] is False
    assert health["last_success_freshness"] == "stale"
    assert health["unresolved_attempt"]["status"] == "cancelled"


def test_invalid_schedule_keeps_the_outcomes_readable(db_conn, monkeypatch):
    now = datetime(2026, 12, 13, 14, 1, tzinfo=UTC)
    _scheduled(monkeypatch, now, cron="every hour")
    _record_run(db_conn, "completed", now - timedelta(days=2))

    health = generation_health.get_generation_health(db_conn)
    assert health["last_success"]["finished_at"] == now - timedelta(days=2)
    assert health["schedule"] == "unavailable"
    assert health["next_run_at"] is None
    assert health["overdue"] is False


def test_manual_mode_grades_the_last_success_by_age(db_conn, monkeypatch):
    now = datetime(2026, 12, 13, 12, tzinfo=UTC)
    monkeypatch.setattr(generation_health, "scheduler_now", lambda: now)
    update_scheduler_settings(db_conn, enabled=False)

    health = generation_health.get_generation_health(db_conn)
    assert health["schedule"] == "manual"
    assert health["last_success_freshness"] is None

    for age, freshness in [
        (timedelta(hours=2), "fresh"),
        (timedelta(days=1), "stale"),
        (timedelta(days=2), "stale"),
        (timedelta(days=3), "very_stale"),
    ]:
        _record_run(db_conn, "completed", now - age)
        health = generation_health.get_generation_health(db_conn)
        assert health["last_success_freshness"] == freshness
        assert health["overdue"] is False
