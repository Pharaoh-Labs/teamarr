"""A stream limit per channel: the best N by the ordering rules stay attached (#1170).

The limit lives in the readers of "the set we push to Dispatcharr"
(``get_ordered_stream_ids`` / ``get_all_ordered_stream_ids`` and the team
channel's ``active_stream_ids``), so the ordering pass, the audit and
reconciliation all agree on it. Every row stays in the database: the limit
decides what is attached, and a later run can attach a different N.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest

from teamarr.consumers.generation import _apply_stream_ordering, _run_stream_audit
from teamarr.consumers.reconciliation import ChannelReconciler
from teamarr.database.channels.streams import (
    apply_stream_cap,
    get_all_ordered_stream_ids,
    get_ordered_stream_ids,
    max_streams_per_channel,
    with_live_pin,
)
from teamarr.dispatcharr.types import DispatcharrChannel, OperationResult

D_CHANNEL_ID = 100


def _set_limit(conn, limit):
    conn.execute("UPDATE settings SET max_streams_per_channel = ? WHERE id = 1", (limit,))
    conn.commit()


def _seed_channel(conn, streams, *, live=False, keywords=None):
    """One managed channel; ``streams`` in priority order."""
    now = datetime.now(UTC)
    event_date = (now - timedelta(minutes=30)).isoformat() if live else None
    delete_at = (now + timedelta(hours=3)).isoformat() if live else None
    conn.execute(
        """INSERT INTO managed_channels
           (id, event_id, event_provider, tvg_id, channel_name,
            channel_number, dispatcharr_channel_id, dispatcharr_uuid,
            event_date, scheduled_delete_at)
           VALUES (1, '123', 'espn', 'teamarr-event-123', 'Test Channel',
                   '5001', ?, 'uuid-100', ?, ?)""",
        (D_CHANNEL_ID, event_date, delete_at),
    )
    for priority, stream_id in enumerate(streams):
        conn.execute(
            """INSERT INTO managed_channel_streams
               (managed_channel_id, dispatcharr_stream_id, stream_name, priority,
                exception_keyword)
               VALUES (1, ?, ?, ?, ?)""",
            (stream_id, f"Stream {stream_id}", priority, (keywords or {}).get(stream_id)),
        )
    conn.commit()


def _fake_manager(dispatcharr_streams):
    channel = DispatcharrChannel(
        id=D_CHANNEL_ID,
        uuid="uuid-100",
        name="Test Channel",
        channel_number="5001",
        tvg_id="teamarr-event-123",
        streams=tuple(dispatcharr_streams),
    )
    cm = MagicMock()
    cm.get_channels.return_value = [channel]
    cm.get_channel.return_value = channel
    cm.update_channel.return_value = OperationResult(success=True)
    return cm


def _run(db_factory, cm):
    with patch("teamarr.consumers.generation.ChannelManager", return_value=cm):
        return _apply_stream_ordering(db_factory, MagicMock(), MagicMock(), manual=False)


def _pushed(cm):
    return [
        call.args[1]["streams"]
        for call in cm.update_channel.call_args_list
        if "streams" in call.args[1]
    ]


class TestApplyStreamCap:
    def test_zero_is_unlimited(self):
        assert apply_stream_cap([(1, False), (2, False), (3, False)], 0) == [1, 2, 3]

    def test_keeps_the_best_n_in_order(self):
        assert apply_stream_cap([(1, False), (2, False), (3, False)], 2) == [1, 2]

    def test_a_keyword_stream_is_never_counted_or_dropped(self):
        rows = [(1, False), (2, True), (3, False), (4, True), (5, False)]
        assert apply_stream_cap(rows, 2) == [1, 2, 3, 4]

    def test_the_pinned_stream_is_never_dropped(self):
        rows = [(1, False), (2, False), (3, False), (4, False)]
        assert apply_stream_cap(rows, 2, keep=4) == [1, 2, 4]
        # Inside the best N it uses its own place: N streams, not N + 1.
        assert apply_stream_cap(rows, 2, keep=1) == [1, 2]

    def test_the_pin_and_the_comparisons_agree_on_every_case(self):
        """The ordering pass (keep) and the audit/reconciliation (with_live_pin)."""
        rows = [(1, False), (2, True), (3, False), (4, False), (5, False)]
        active = [stream_id for stream_id, _ in rows]
        for limit in (1, 2, 3, 10):
            capped = apply_stream_cap(rows, limit)
            for pinned in [*active, 99, None]:
                pushed = apply_stream_cap(rows, limit, keep=pinned)
                assert sorted(pushed) == sorted(with_live_pin(capped, active, pinned))

    def test_with_live_pin_restores_only_a_stream_that_is_ours(self):
        assert with_live_pin([1, 2], [1, 2, 3, 4], 4) == [4, 1, 2]
        assert with_live_pin([1, 2], [1, 2, 3, 4], 2) == [1, 2]
        assert with_live_pin([1, 2], [1, 2, 3, 4], 99) == [1, 2]
        assert with_live_pin([1, 2], [1, 2, 3, 4], None) == [1, 2]


class TestReaders:
    def test_default_is_unlimited(self, db_conn):
        _seed_channel(db_conn, [11, 12, 13])
        assert max_streams_per_channel(db_conn) == 0
        assert get_ordered_stream_ids(db_conn, 1) == [11, 12, 13]
        assert get_all_ordered_stream_ids(db_conn) == {1: [11, 12, 13]}

    def test_both_readers_apply_the_setting(self, db_conn):
        _seed_channel(db_conn, [11, 12, 13, 14])
        _set_limit(db_conn, 2)
        assert get_ordered_stream_ids(db_conn, 1) == [11, 12]
        assert get_all_ordered_stream_ids(db_conn) == {1: [11, 12]}

    def test_an_explicit_zero_reads_the_whole_list_under_a_limit(self, db_conn):
        _seed_channel(db_conn, [11, 12, 13, 14])
        _set_limit(db_conn, 2)
        assert get_ordered_stream_ids(db_conn, 1, max_streams=0) == [11, 12, 13, 14]
        assert get_all_ordered_stream_ids(db_conn, max_streams=0) == {1: [11, 12, 13, 14]}

    def test_keyword_streams_and_the_pinned_stream_are_outside_the_count(self, db_conn):
        _seed_channel(db_conn, [11, 12, 13, 14, 15], keywords={13: "Spanish"})
        _set_limit(db_conn, 2)
        assert get_ordered_stream_ids(db_conn, 1) == [11, 12, 13]
        assert get_ordered_stream_ids(db_conn, 1, keep=15) == [11, 12, 13, 15]
        assert get_all_ordered_stream_ids(db_conn, keep={1: 15}) == {1: [11, 12, 13, 15]}

    def test_a_stream_outside_its_window_does_not_use_a_place(self, db_conn):
        _seed_channel(db_conn, [11, 12, 13])
        future = (datetime.now(UTC) + timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S")
        later = (datetime.now(UTC) + timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
        db_conn.execute(
            "UPDATE managed_channel_streams SET attach_at = ?, detach_at = ? "
            "WHERE dispatcharr_stream_id = 11",
            (future, later),
        )
        _set_limit(db_conn, 2)
        assert get_ordered_stream_ids(db_conn, 1) == [12, 13]

    def test_a_database_without_the_setting_is_unlimited(self):
        import sqlite3

        conn = sqlite3.connect(":memory:")
        assert max_streams_per_channel(conn) == 0
        conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO settings (id) VALUES (1)")
        assert max_streams_per_channel(conn) == 0
        conn.close()


class TestOrderingPass:
    def test_trims_a_channel_to_the_best_n(self, db_factory, db_conn):
        _seed_channel(db_conn, [11, 12, 13, 14, 15])
        _set_limit(db_conn, 2)
        cm = _fake_manager([11, 12, 13, 14, 15])

        _run(db_factory, cm)

        assert _pushed(cm) == [[11, 12]]
        # Nothing is removed from the database: the rest stay candidates.
        live = db_conn.execute(
            "SELECT COUNT(*) FROM managed_channel_streams WHERE removed_at IS NULL"
        ).fetchone()[0]
        assert live == 5

    def test_a_trimmed_channel_is_quiet_on_the_next_run(self, db_factory, db_conn):
        """The streams held back are not drift: no push, no re-add (#712)."""
        _seed_channel(db_conn, [11, 12, 13, 14, 15])
        _set_limit(db_conn, 2)
        cm = _fake_manager([11, 12])

        result = _run(db_factory, cm)

        assert _pushed(cm) == []
        assert result["order_drift_synced"] == 0

    def test_a_stream_that_now_ranks_higher_takes_a_place(self, db_factory, db_conn):
        _seed_channel(db_conn, [11, 12, 13])
        _set_limit(db_conn, 2)
        db_conn.execute(
            "UPDATE managed_channel_streams SET priority = -1 WHERE dispatcharr_stream_id = 13"
        )
        db_conn.commit()
        cm = _fake_manager([11, 12])

        _run(db_factory, cm)

        assert _pushed(cm) == [[13, 11]]

    def test_removing_the_limit_puts_every_stream_back(self, db_factory, db_conn):
        _seed_channel(db_conn, [11, 12, 13])
        cm = _fake_manager([11, 12])

        _run(db_factory, cm)

        assert _pushed(cm) == [[11, 12, 13]]

    def test_the_live_pinned_stream_stays_outside_the_count(self, db_factory, db_conn):
        """Slot 1 of a live channel is what somebody is watching (#232)."""
        _seed_channel(db_conn, [11, 12, 13, 14], live=True)
        _set_limit(db_conn, 2)
        cm = _fake_manager([14, 11, 12, 13])

        _run(db_factory, cm)

        assert _pushed(cm) == [[14, 11, 12]]

    def test_a_pinned_channel_at_its_limit_is_quiet(self, db_factory, db_conn):
        _seed_channel(db_conn, [11, 12, 13, 14], live=True)
        _set_limit(db_conn, 2)
        cm = _fake_manager([14, 11, 12])

        _run(db_factory, cm)

        assert _pushed(cm) == []

    def test_a_pinned_stream_inside_the_limit_adds_no_extra(self, db_factory, db_conn, caplog):
        """Found on the first live test: every live channel went to N + 1 and
        the audit reported each one as a mismatch on every run."""
        _seed_channel(db_conn, [11, 12, 13, 14], live=True)
        _set_limit(db_conn, 2)
        cm = _fake_manager([12, 11, 13, 14])

        _run(db_factory, cm)

        assert _pushed(cm) == [[12, 11]]
        after = _fake_manager([12, 11])
        _run(db_factory, after)
        assert _pushed(after) == []
        client = MagicMock()
        with (
            patch("teamarr.consumers.generation.ChannelManager", return_value=after),
            caplog.at_level("DEBUG", logger="teamarr.consumers.generation"),
        ):
            _run_stream_audit(db_factory, client)
        assert "MISMATCH" not in caplog.text.replace("ORDER MISMATCH", "")

    def test_with_the_pin_off_a_live_channel_is_trimmed_like_any_other(self, db_factory, db_conn):
        _seed_channel(db_conn, [11, 12, 13, 14], live=True)
        _set_limit(db_conn, 2)
        db_conn.execute("UPDATE settings SET pin_top_stream_while_live = 0 WHERE id = 1")
        db_conn.commit()
        cm = _fake_manager([14, 11, 12, 13])

        _run(db_factory, cm)

        assert _pushed(cm) == [[11, 12]]

    def test_keyword_streams_stay_on_top_of_the_limit(self, db_factory, db_conn):
        _seed_channel(db_conn, [11, 12, 13, 14], keywords={14: "4K"})
        _set_limit(db_conn, 2)
        cm = _fake_manager([11, 12, 13, 14])

        _run(db_factory, cm)

        assert _pushed(cm) == [[11, 12, 14]]


class TestAuditAndReconciliation:
    def _audit(self, db_factory, cm, caplog):
        client = MagicMock()
        with (
            patch("teamarr.consumers.generation.ChannelManager", return_value=cm),
            caplog.at_level("DEBUG", logger="teamarr.consumers.generation"),
        ):
            _run_stream_audit(db_factory, client)
        return caplog.text

    def test_audit_accepts_a_trimmed_channel(self, db_factory, db_conn, caplog):
        _seed_channel(db_conn, [11, 12, 13, 14])
        _set_limit(db_conn, 2)
        text = self._audit(db_factory, _fake_manager([11, 12]), caplog)
        assert "MISMATCH" not in text

    def test_audit_reports_a_channel_over_its_limit(self, db_factory, db_conn, caplog):
        _seed_channel(db_conn, [11, 12, 13, 14])
        _set_limit(db_conn, 2)
        text = self._audit(db_factory, _fake_manager([11, 12, 13, 14]), caplog)
        assert "MISMATCH" in text

    def test_audit_accepts_the_pinned_stream_on_a_live_channel(self, db_factory, db_conn, caplog):
        _seed_channel(db_conn, [11, 12, 13, 14], live=True)
        _set_limit(db_conn, 2)
        text = self._audit(db_factory, _fake_manager([14, 11, 12]), caplog)
        assert "MISMATCH" not in text

    def _drift(self, db_conn, remote):
        cm = MagicMock()
        cm.get_channel.return_value = DispatcharrChannel(
            id=D_CHANNEL_ID,
            uuid="uuid-100",
            name="Test Channel",
            channel_number="5001",
            tvg_id="teamarr-event-123",
            streams=tuple(remote),
            channel_profile_ids=None,
        )
        reconciler = ChannelReconciler(db_factory=lambda: db_conn, channel_manager=cm)
        return [
            field
            for issue in reconciler._detect_drift(db_conn)
            for field in issue.details["drift_fields"]
            if field["field"] == "streams"
        ]

    def test_reconciliation_sees_no_drift_on_a_trimmed_channel(self, db_conn):
        _seed_channel(db_conn, [11, 12, 13, 14])
        _set_limit(db_conn, 2)
        assert self._drift(db_conn, [11, 12]) == []

    def test_reconciliation_expects_the_trimmed_list(self, db_conn):
        """The expected value is written straight back by the auto-fix (#712)."""
        _seed_channel(db_conn, [11, 12, 13, 14])
        _set_limit(db_conn, 2)
        assert self._drift(db_conn, [11, 12, 13, 14]) == [
            {"field": "streams", "expected": [11, 12], "actual": [11, 12, 13, 14]}
        ]

    def test_reconciliation_accepts_the_pinned_stream_on_a_live_channel(self, db_conn):
        _seed_channel(db_conn, [11, 12, 13, 14], live=True)
        _set_limit(db_conn, 2)
        assert self._drift(db_conn, [14, 11, 12]) == []


class TestTeamChannels:
    @pytest.fixture
    def team(self, db_conn):
        from teamarr.database.managed_team_channel_streams import active_stream_ids

        db_conn.execute("PRAGMA foreign_keys = OFF")
        for priority, stream_id in enumerate([21, 22, 23, 24]):
            db_conn.execute(
                """INSERT INTO managed_team_channel_streams
                   (team_id, dispatcharr_stream_id, event_id, event_provider,
                    source_group_id, stream_name, priority, event_start)
                   VALUES (1, ?, 'game-1', 'espn', 7, ?, ?, '2026-01-01 00:00:00')""",
                (stream_id, f"Stream {stream_id}", priority),
            )
        db_conn.commit()
        return lambda: active_stream_ids(db_conn, 1)

    def test_unlimited_by_default(self, team):
        assert team() == [21, 22, 23, 24]

    def test_the_limit_keeps_the_best_n(self, db_conn, team):
        _set_limit(db_conn, 3)
        assert team() == [21, 22, 23]



class TestConsolidateAdd:
    """The attach path of a run (#1170): a stream past the limit is recorded, not pushed."""

    @staticmethod
    def _setup(db_factory, remote, limit):
        from test_user_removed_streams import (
            BAD,
            GOOD,
            _attach,
            _channel,
            _channel_manager,
            _lifecycle,
        )

        from teamarr.consumers.lifecycle.types import StreamProcessResult
        from teamarr.database.groups import create_group

        with db_factory() as conn:
            group_id = create_group(conn, name="NFL Game Pass", leagues=["nfl"])
            channel_id = _channel(conn, group_id)
            _attach(conn, channel_id, GOOD, source_group_id=group_id)
            _attach(conn, channel_id, BAD, source_group_id=group_id)
            conn.execute(
                "UPDATE managed_channel_streams SET priority = "
                "CASE dispatcharr_stream_id WHEN ? THEN 0 ELSE 1 END",
                (GOOD,),
            )
            conn.execute("UPDATE settings SET max_streams_per_channel = ? WHERE id = 1", (limit,))
        cm = _channel_manager(remote)
        service = _lifecycle(cm)
        service._sync_channel_settings = MagicMock(return_value=StreamProcessResult())
        return service, cm, channel_id, GOOD, BAD

    def test_a_held_back_stream_seen_again_is_not_pushed(self, db_factory):
        """Missing from Dispatcharr on purpose: not drift, so no push (#712)."""
        from test_user_removed_streams import BAD, GOOD, _consolidate

        service, cm, channel_id, _, _ = self._setup(db_factory, [GOOD], 1)
        with db_factory() as conn:
            result = _consolidate(service, conn, channel_id, BAD)
            service._flush_pending_stream_pushes(conn, result)
        cm.update_channel.assert_not_called()

    def test_without_a_limit_the_same_stream_is_drift_and_is_pushed(self, db_factory):
        from test_user_removed_streams import BAD, GOOD, _consolidate

        service, cm, channel_id, _, _ = self._setup(db_factory, [GOOD], 0)
        with db_factory() as conn:
            result = _consolidate(service, conn, channel_id, BAD)
            service._flush_pending_stream_pushes(conn, result)
        assert _pushed(cm) == [[GOOD, BAD]]

    def test_a_new_stream_past_the_limit_is_kept_as_a_candidate(self, db_factory):
        from test_user_removed_streams import BAD, GOOD, _consolidate, _live_ids

        service, cm, channel_id, _, _ = self._setup(db_factory, [GOOD, BAD], 2)
        with db_factory() as conn:
            result = _consolidate(service, conn, channel_id, 7777)
            service._flush_pending_stream_pushes(conn, result)
            assert sorted(_live_ids(conn, channel_id)) == [GOOD, BAD, 7777]
        cm.update_channel.assert_not_called()
