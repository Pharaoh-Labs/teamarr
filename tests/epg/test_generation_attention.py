"""Generation notices use saved read evidence and clear on recovery."""

import json
from datetime import UTC, datetime

from teamarr.database.groups import create_group
from teamarr.database.settings import update_scheduler_settings
from teamarr.services.generation_attention import get_generation_attention


def _record_run(conn, minute, group_id, *, guide_ok):
    stamp = f"2026-12-13 12:{minute:02d}:00"
    metrics = {
        "groups": [{"id": group_id, "guide_read_ok": guide_ok, "matched": 78, "fetched": 93}],
        # A provider failure never adds a notice (#1366 review): one failed
        # request per run would otherwise hold it up.
        "provider_calls": {"espn:scoreboard": 3},
        "provider_call_failures": {"espn:scoreboard:403": 1},
    }
    conn.execute(
        """
        INSERT INTO processing_runs (run_type, status, created_at, started_at,
                                     completed_at, extra_metrics)
        VALUES ('full_epg', 'completed', ?, ?, ?, ?)
        """,
        (stamp, stamp, stamp, json.dumps(metrics)),
    )


def test_repeated_read_failures_are_visible_even_with_matches_and_clear(db_conn):
    source_id = create_group(db_conn, name="Sports", leagues=["nba"])
    db_conn.execute("UPDATE event_epg_groups SET epg_match_enabled = 1 WHERE id = ?", (source_id,))
    _record_run(db_conn, 0, source_id, guide_ok=True)
    _record_run(db_conn, 15, source_id, guide_ok=False)
    assert get_generation_attention(db_conn) == []

    _record_run(db_conn, 30, source_id, guide_ok=False)
    notices = get_generation_attention(db_conn)
    assert [notice["kind"] for notice in notices] == ["guide_failed"]
    assert notices[0]["source_id"] == source_id
    assert notices[0]["last_success_at"] == datetime(2026, 12, 13, 12, tzinfo=UTC)

    _record_run(db_conn, 45, source_id, guide_ok=True)
    assert get_generation_attention(db_conn) == []


def test_missing_source_deadline_uses_removal_policy_and_clears_when_seen(db_conn):
    source_id = create_group(db_conn, name="Missing", leagues=["nba"])
    db_conn.execute(
        "UPDATE event_epg_groups SET source_missing = 1, source_last_seen = ? WHERE id = ?",
        ("2026-12-13 10:00:00", source_id),
    )
    assert get_generation_attention(db_conn)[0]["removal_at"] is None

    update_scheduler_settings(db_conn, source_missing_delete_days=3)
    notice = get_generation_attention(db_conn)[0]
    assert notice["kind"] == "source_missing"
    assert notice["source_id"] == source_id
    assert notice["removal_at"] == datetime(2026, 12, 16, 10, tzinfo=UTC)

    # Auto-added sources are handled by the source lifecycle, so they are not listed.
    db_conn.execute("UPDATE event_epg_groups SET managed = 1 WHERE id = ?", (source_id,))
    assert get_generation_attention(db_conn) == []

    # A channel source has no automatic removal, but still needs a fix.
    db_conn.execute(
        "UPDATE event_epg_groups SET managed = 0, is_channel_source = 1 WHERE id = ?",
        (source_id,),
    )
    assert get_generation_attention(db_conn) == [
        {
            "kind": "source_missing",
            "source_id": source_id,
            "name": "Missing",
            "last_success_at": datetime(2026, 12, 13, 10, tzinfo=UTC),
            "removal_at": None,
        }
    ]

    db_conn.execute(
        "UPDATE event_epg_groups SET source_missing = 0, is_channel_source = 0 WHERE id = ?",
        (source_id,),
    )
    assert get_generation_attention(db_conn) == []
