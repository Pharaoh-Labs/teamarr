"""Stream ordering switched off: Teamarr keeps the order Dispatcharr holds (#1321).

Another tool (a stream checker with failover) orders the streams on a channel.
With `settings.stream_ordering_enabled` off Teamarr adds a newly matched stream
at the END of the order it finds, removes one that is gone, and never sends a
list for order alone. Every writer of a channel's stream list goes through
`keep_remote_order`; the rules, the live pin and the stream limit do not apply.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from teamarr.consumers.generation import _run_stream_audit
from teamarr.consumers.lifecycle.timing import live_pin_enabled
from teamarr.consumers.lifecycle.types import StreamProcessResult
from teamarr.consumers.reconciliation import ChannelReconciler
from teamarr.database.channels.streams import (
    get_ordered_stream_ids,
    keep_remote_order,
    max_streams_per_channel,
    stream_ordering_enabled,
)
from teamarr.database.managed_team_channel_streams import reconcile_team_streams
from teamarr.database.settings import (
    get_stream_ordering_settings,
    update_max_streams_per_channel,
    update_stream_ordering_enabled,
)
from teamarr.dispatcharr.managers.channels import ChannelManager
from teamarr.dispatcharr.types import DispatcharrChannel
from teamarr.services import channel_stream_exclusion as exclusion
from tests.lifecycle import test_stream_flush_isolation as flush
from tests.lifecycle import test_stream_order_convergence as convergence
from tests.lifecycle import test_user_removed_streams as removed
from tests.lifecycle.test_stream_order_convergence import (
    D_CHANNEL_ID,
    _fake_manager,
    _pushed_streams,
    _run,
    _seed_channel,
)

team = removed.team  # the managed-team fixture, reused as is


def _off(conn) -> None:
    update_stream_ordering_enabled(conn, False)
    conn.commit()


def _manager(streams, *, fresh=None):
    """A manager whose cache holds `streams` and whose fresh read holds `fresh`."""
    cm = _fake_manager(streams)
    fresh_channel = _fake_manager(streams if fresh is None else fresh).get_channel.return_value
    cm.refresh_channels.return_value = [fresh_channel]
    return cm


# ---------------------------------------------------------------------------
# The one rule
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "remote, wanted, expected",
    [
        ([3, 1, 2], [1, 2, 3], [3, 1, 2]),  # same streams: the remote order stands
        ([3, 1], [1, 2, 3], [3, 1, 2]),  # a new stream goes at the end
        ([3, 1, 2], [1, 2], [1, 2]),  # one Teamarr no longer wants is dropped
        ([3, 9, 1], [1, 2, 3], [3, 1, 2]),  # an unknown stream is dropped, like today
        ([], [2, 1], [2, 1]),  # nothing there yet: Teamarr's order
        ([3, 1], [], []),  # nothing wanted: emptied
        ([3, 3, 1], [1, 1, 3], [3, 1]),  # duplicates on either side collapse
        ([1], [4, 2, 3, 1], [1, 4, 2, 3]),  # several new ones keep their priority order
    ],
)
def test_keep_remote_order(remote, wanted, expected):
    assert keep_remote_order(remote, wanted) == expected


def test_the_same_membership_returns_the_remote_list_unchanged():
    """Callers push only on a difference, so order alone never pushes."""
    remote = [5, 4, 3, 2, 1]
    assert keep_remote_order(remote, sorted(remote)) == remote


# ---------------------------------------------------------------------------
# The setting, and the two things it switches off at their readers
# ---------------------------------------------------------------------------


def test_ordering_is_on_by_default(db_conn):
    assert stream_ordering_enabled(db_conn) is True
    assert get_stream_ordering_settings(db_conn).stream_ordering_enabled is True


def test_an_unreadable_setting_reads_as_on():
    import sqlite3

    assert stream_ordering_enabled(sqlite3.connect(":memory:")) is True


def test_off_means_no_limit_and_no_pin(db_conn):
    update_max_streams_per_channel(db_conn, 2)
    db_conn.commit()
    assert max_streams_per_channel(db_conn) == 2
    assert live_pin_enabled(db_conn) is True
    _off(db_conn)
    assert max_streams_per_channel(db_conn) == 0
    assert live_pin_enabled(db_conn) is False
    # Back on, both return as stored: off changed neither setting.
    update_stream_ordering_enabled(db_conn, True)
    db_conn.commit()
    assert max_streams_per_channel(db_conn) == 2
    assert live_pin_enabled(db_conn) is True


def test_the_setting_round_trips_through_the_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from teamarr.api.app import app
    from teamarr.database.connection import init_db

    path = tmp_path / "api.db"
    init_db(path)
    monkeypatch.setenv("DATABASE_PATH", str(path))
    client = TestClient(app)
    url = "/api/v1/settings/stream-ordering"
    assert client.get(url).json()["stream_ordering_enabled"] is True
    body = {"rules": [], "stream_ordering_enabled": False}
    assert client.put(url, json=body).json()["stream_ordering_enabled"] is False
    # A rules-only save (the rule import) leaves the switch alone.
    assert client.put(url, json={"rules": []}).json()["stream_ordering_enabled"] is False


# ---------------------------------------------------------------------------
# The end-of-run pass
# ---------------------------------------------------------------------------


class TestOrderingPass:
    def test_a_different_order_is_left_alone(self, db_factory, db_conn):
        _seed_channel(db_conn, [456, 789])
        _off(db_conn)
        cm = _manager([789, 456])

        result = _run(db_factory, cm)

        assert _pushed_streams(cm) == []
        assert result["order_drift_synced"] == 0 and result["membership_synced"] == 0

    def test_with_ordering_on_the_same_channel_is_reordered(self, db_factory, db_conn):
        _seed_channel(db_conn, [456, 789])
        cm = _manager([789, 456])

        _run(db_factory, cm)

        assert _pushed_streams(cm) == [[456, 789]]
        cm.refresh_channels.assert_not_called()

    def test_a_new_stream_goes_at_the_end(self, db_factory, db_conn):
        _seed_channel(db_conn, [111, 456, 789])  # 111 ranks first by priority
        _off(db_conn)
        cm = _manager([789, 456])

        result = _run(db_factory, cm)

        assert _pushed_streams(cm) == [[789, 456, 111]]
        assert result["membership_synced"] == 1

    def test_a_stream_that_is_gone_is_removed_and_the_rest_stay_put(self, db_factory, db_conn):
        _seed_channel(db_conn, [456, 789])
        _off(db_conn)
        cm = _manager([789, 999, 456])

        _run(db_factory, cm)

        assert _pushed_streams(cm) == [[789, 456]]

    def test_a_closed_window_detaches_its_stream(self, db_factory, db_conn):
        _seed_channel(db_conn, [111, 456, 789])
        db_conn.execute(
            "UPDATE managed_channel_streams SET attach_at = '2000-01-01 00:00:00', "
            "detach_at = '2000-01-01 01:00:00' WHERE dispatcharr_stream_id = 789"
        )
        db_conn.commit()
        _off(db_conn)
        cm = _manager([456, 789, 111])

        _run(db_factory, cm)

        assert _pushed_streams(cm) == [[456, 111]]

    def test_the_order_is_read_fresh_not_from_the_cache(self, db_factory, db_conn):
        """The cache says [456, 789]; another tool has since made it [789, 456]."""
        _seed_channel(db_conn, [111, 456, 789])
        _off(db_conn)
        cm = _manager([456, 789], fresh=[789, 456])

        _run(db_factory, cm)

        cm.refresh_channels.assert_called_once()
        assert _pushed_streams(cm) == [[789, 456, 111]]

    def test_an_unreadable_dispatcharr_sends_nothing(self, db_factory, db_conn):
        """With no order to build on, any list sent would order the channel."""
        _seed_channel(db_conn, [111, 456, 789])
        _off(db_conn)
        cm = _manager([789, 456])
        cm.refresh_channels.return_value = None

        result = _run(db_factory, cm)

        assert _pushed_streams(cm) == []
        assert "error" not in result

    def test_a_channel_the_list_does_not_show_is_unknown_not_empty(self, db_factory, db_conn):
        _seed_channel(db_conn, [456, 789])
        _off(db_conn)
        cm = _manager([789, 456])
        cm.refresh_channels.return_value = []

        _run(db_factory, cm)

        assert _pushed_streams(cm) == []

    def test_rules_are_not_applied_and_priorities_are_not_rewritten(self, db_factory, db_conn):
        from teamarr.database.settings import update_stream_ordering_rules

        _seed_channel(db_conn, [456, 789])
        update_stream_ordering_rules(
            db_conn, [{"type": "regex", "value": "Stream 789", "priority": 1}]
        )
        _off(db_conn)
        cm = _manager([456, 789])

        result = _run(db_factory, cm)

        assert _pushed_streams(cm) == []
        assert result["streams_reordered"] == 0
        assert get_ordered_stream_ids(db_conn, 1) == [456, 789]

    def test_a_live_channel_is_not_pinned_and_the_limit_holds_nothing_back(
        self, db_factory, db_conn
    ):
        event_date, scheduled_delete_at = convergence.TestLivePinInteraction._live_dates()
        _seed_channel(db_conn, [1, 2, 3, 4], event_date, scheduled_delete_at)
        update_max_streams_per_channel(db_conn, 2)
        _off(db_conn)
        cm = _manager([4, 3])

        _run(db_factory, cm)

        assert _pushed_streams(cm) == [[4, 3, 1, 2]]

    def test_the_steady_state_sends_nothing_run_after_run(self, db_factory, db_conn):
        _seed_channel(db_conn, [456, 789])
        _off(db_conn)
        cm = _manager([789, 456])

        _run(db_factory, cm)
        _run(db_factory, cm)

        assert _pushed_streams(cm) == []


# ---------------------------------------------------------------------------
# The comparisons: order is not a finding
# ---------------------------------------------------------------------------


def _audit_log(db_factory, cm, caplog) -> str:
    import logging
    from unittest.mock import patch

    with (
        caplog.at_level(logging.DEBUG, logger="teamarr.consumers.generation"),
        patch("teamarr.consumers.generation.ChannelManager", return_value=cm),
    ):
        _run_stream_audit(db_factory, MagicMock())
    return caplog.text


def test_the_audit_does_not_report_order(db_factory, db_conn, caplog):
    _seed_channel(db_conn, [456, 789])
    _off(db_conn)
    assert "ORDER MISMATCH" not in _audit_log(db_factory, _manager([789, 456]), caplog)


def test_the_audit_still_reports_order_with_ordering_on(db_factory, db_conn, caplog):
    _seed_channel(db_conn, [456, 789])
    assert "ORDER MISMATCH" in _audit_log(db_factory, _manager([789, 456]), caplog)


def test_the_audit_still_reports_membership(db_factory, db_conn, caplog):
    _seed_channel(db_conn, [456, 789])
    _off(db_conn)
    assert "MISMATCH" in _audit_log(db_factory, _manager([789]), caplog)


def _stream_drift(db_conn, remote):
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


def test_reconciliation_sees_no_drift_in_order_alone(db_conn):
    _seed_channel(db_conn, [456, 789])
    assert _stream_drift(db_conn, [789, 456]) != []  # ordering on: drift
    _off(db_conn)
    assert _stream_drift(db_conn, [789, 456]) == []


def test_reconciliations_fix_keeps_the_order_it_finds(db_conn):
    """`expected` is written straight to Dispatcharr by the fix."""
    _seed_channel(db_conn, [111, 456, 789])
    _off(db_conn)
    (drift,) = _stream_drift(db_conn, [789, 456])
    assert drift["expected"] == [789, 456, 111]


# ---------------------------------------------------------------------------
# The other writers
# ---------------------------------------------------------------------------


def _queued_add(db_conn, *, now_on_dispatcharr):
    """One channel with a higher-ranked new stream queued; Dispatcharr's list
    has changed to `now_on_dispatcharr` since the stream was queued."""
    service, cm = flush._service()
    chan = flush._make_channel(db_conn, 1)
    _off(db_conn)
    flush._queue(service, db_conn, chan, flush._new(1))
    db_conn.execute(
        "UPDATE managed_channel_streams SET priority = "
        "CASE WHEN dispatcharr_stream_id = ? THEN 0 ELSE 50 END",
        (flush._new(1),),
    )
    db_conn.commit()
    if now_on_dispatcharr is None:
        cm.get_channel.return_value = None
    else:
        cm.get_channel.return_value = SimpleNamespace(streams=tuple(now_on_dispatcharr))
    return service, cm, chan


def test_a_stream_added_during_the_run_goes_at_the_end(db_conn):
    """The consolidate add used to send the channel's whole priority order."""
    service, cm, _ = _queued_add(db_conn, now_on_dispatcharr=[flush._on(1)])

    service._flush_pending_stream_pushes(db_conn, StreamProcessResult())

    assert _pushed_streams(cm) == [[flush._on(1), flush._new(1)]]


def test_the_add_builds_on_the_order_at_flush_time_not_at_queue_time(db_conn):
    """Another tool re-ordered the channel while the run was matching."""
    service, cm, chan = _queued_add(db_conn, now_on_dispatcharr=[777, flush._on(1)])
    db_conn.execute(
        "INSERT INTO managed_channel_streams (managed_channel_id, dispatcharr_stream_id, "
        "stream_name, priority) VALUES (?, 777, 'Other', 60)",
        (chan.id,),
    )
    db_conn.commit()

    service._flush_pending_stream_pushes(db_conn, StreamProcessResult())

    cm.get_channel.assert_called_with(flush._disp_id(1), use_cache=False)
    assert _pushed_streams(cm) == [[777, flush._on(1), flush._new(1)]]


def test_an_add_to_a_channel_that_cannot_be_read_is_not_recorded(db_conn):
    """Nothing to add it to without ordering the channel: same end state as a
    refused update, and the next run adds it again."""
    service, cm, chan = _queued_add(db_conn, now_on_dispatcharr=None)
    result = StreamProcessResult()

    service._flush_pending_stream_pushes(db_conn, result)

    assert _pushed_streams(cm) == []
    flush._assert_rolled_back(db_conn, chan, 1)
    assert result.streams_added == []


def test_with_ordering_on_the_stream_added_during_the_run_takes_its_rank(db_conn):
    service, cm = flush._service()
    chan = flush._make_channel(db_conn, 1)
    flush._queue(service, db_conn, chan, flush._new(1))
    db_conn.execute(
        "UPDATE managed_channel_streams SET priority = "
        "CASE WHEN dispatcharr_stream_id = ? THEN 0 ELSE 50 END",
        (flush._new(1),),
    )
    db_conn.commit()

    service._flush_pending_stream_pushes(db_conn, StreamProcessResult())

    assert _pushed_streams(cm) == [[flush._new(1), flush._on(1)]]


def _team_pass(db_factory, remote, **kwargs):
    from teamarr.services.team_channel_manager import TeamChannelManager

    channels = MagicMock()
    channels.fetch_channels.return_value = [
        SimpleNamespace(id=removed.TEAM_DISP_ID, streams=tuple(remote))
    ]
    channels.update_channel.return_value = SimpleNamespace(success=True, error=None)
    TeamChannelManager(db_factory, channels).sync_stream_ordering(**kwargs)
    return _pushed_streams(channels)


def test_the_team_pass_keeps_the_order_and_syncs_membership(db_factory, team):
    good, bad, other = removed.GOOD, removed.BAD, 333
    with db_factory() as conn:
        reconcile_team_streams(conn, [removed._membership(team, s) for s in (good, bad, other)])
    # Ordering on: Teamarr's order (by priority) replaces the one it finds.
    assert _team_pass(db_factory, [other, bad, good]) == [[good, bad, other]]
    with db_factory() as conn:
        _off(conn)
    assert _team_pass(db_factory, [other, bad, good]) == []
    assert _team_pass(db_factory, [other, good]) == [[other, good, bad]]
    assert _team_pass(db_factory, [other, 999, bad, good]) == [[other, bad, good]]
    # The caller's read of Dispatcharr failed: nothing is built on the old list.
    assert _team_pass(db_factory, [other, good], order_known=False) == []


def test_team_remove_takes_one_stream_out_and_leaves_the_order(db_factory, team):
    good, bad, other = removed.GOOD, removed.BAD, 333
    with db_factory() as conn:
        reconcile_team_streams(conn, [removed._membership(team, s) for s in (good, bad, other)])
        _off(conn)
    cm = removed._team_manager([other, bad, good])  # not Teamarr's order

    exclusion.remove_team_stream(db_factory, cm, removed.TEAM, bad)

    cm.update_channel.assert_called_once_with(removed.TEAM_DISP_ID, {"streams": [other, good]})


def test_team_undo_puts_the_stream_back_at_the_end(db_factory, team):
    good, bad, other = removed.GOOD, removed.BAD, 333
    with db_factory() as conn:
        reconcile_team_streams(conn, [removed._membership(team, s) for s in (good, bad, other)])
        _off(conn)
    exclusion.remove_team_stream(
        db_factory, removed._team_manager([other, bad, good]), removed.TEAM, bad
    )
    cm = removed._team_manager([other, good])

    exclusion.restore_team_stream(db_factory, cm, removed.TEAM, bad)

    cm.update_channel.assert_called_once_with(removed.TEAM_DISP_ID, {"streams": [other, good, bad]})


# ---------------------------------------------------------------------------
# The fresh read
# ---------------------------------------------------------------------------


class _Client:
    _base_url = "http://ordering-off.test"

    def __init__(self):
        self.streams = [1, 2, 3]
        self.fail = False
        self.asked_complete = None

    def paginated_get_or_none(self, *args, require_complete=False, **kwargs):
        self.asked_complete = require_complete
        if self.fail:
            return None
        return [{"id": 10, "name": "c", "channel_number": 5, "streams": list(self.streams)}]


def test_the_cache_outlives_a_run_and_refresh_replaces_it():
    client = _Client()
    try:
        assert list(ChannelManager(client).get_channels()[0].streams) == [1, 2, 3]
        client.streams = [3, 1, 2]  # another tool re-orders the channel
        # The next run builds a new manager and still sees the old order.
        manager = ChannelManager(client)
        assert list(manager.get_channels()[0].streams) == [1, 2, 3]
        assert list(manager.refresh_channels()[0].streams) == [3, 1, 2]
        assert list(manager.get_channels()[0].streams) == [3, 1, 2]
    finally:
        ChannelManager._caches.pop(client._base_url, None)


def test_a_failed_refresh_keeps_the_cache_it_had():
    """An emptied cache makes every reader that creates on "missing" duplicate."""
    client = _Client()
    try:
        manager = ChannelManager(client)
        manager.get_channels()
        client.fail = True
        assert manager.refresh_channels() is None
        assert list(manager.get_channels()[0].streams) == [1, 2, 3]
        # A list with a page missing must read as a failure, not a shorter list.
        assert client.asked_complete is True
    finally:
        ChannelManager._caches.pop(client._base_url, None)


def test_the_run_starts_from_a_fresh_channel_list():
    from types import SimpleNamespace

    from teamarr.consumers.generation_pipeline.phases import preparation

    channels = MagicMock()
    preparation.refresh_channel_snapshot(
        SimpleNamespace(dispatcharr_client=SimpleNamespace(channels=channels))
    )
    channels.refresh_channels.assert_called_once()
    # No Dispatcharr, or a failing read, is not an error.
    preparation.refresh_channel_snapshot(SimpleNamespace(dispatcharr_client=None))
    channels.refresh_channels.side_effect = RuntimeError("down")
    preparation.refresh_channel_snapshot(
        SimpleNamespace(dispatcharr_client=SimpleNamespace(channels=channels))
    )


# ---------------------------------------------------------------------------
# The writers that edit a channel's list in place read it now, not the cache
# ---------------------------------------------------------------------------


def _detach(db_factory, cm, stream_id):
    from teamarr.consumers.lifecycle.service import ChannelLifecycleService

    sports = MagicMock()
    service = ChannelLifecycleService(
        db_factory=db_factory,
        sports_service=sports,
        channel_manager=cm,
        logo_manager=MagicMock(),
        epg_manager=MagicMock(),
        m3u_manager=MagicMock(),
    )
    service._remove_stream_from_dispatcharr_channel(D_CHANNEL_ID, stream_id)
    return _pushed_streams(cm)


def _cached_and_fresh(cached, fresh):
    cm = _fake_manager(cached)
    fresh_channel = _fake_manager(fresh).get_channel.return_value
    cm.get_channel.side_effect = lambda _id, use_cache=True: (
        cm.get_channel.return_value if use_cache else fresh_channel
    )
    return cm


def test_a_detach_edits_the_list_dispatcharr_holds_now(db_factory, db_conn):
    _off(db_conn)
    cm = _cached_and_fresh([1, 2, 3], [3, 1, 2])
    assert _detach(db_factory, cm, 2) == [[3, 1]]


def test_with_ordering_on_a_detach_edits_the_cached_list_as_before(db_factory, db_conn):
    cm = _cached_and_fresh([1, 2, 3], [3, 1, 2])
    assert _detach(db_factory, cm, 2) == [[1, 3]]


def test_a_keyword_move_edits_both_lists_as_dispatcharr_holds_them(db_factory, db_conn):
    from teamarr.consumers.enforcement.keywords import KeywordEnforcer

    _off(db_conn)
    cm = _cached_and_fresh([1, 2, 3], [3, 1, 2])
    KeywordEnforcer(db_factory, cm)._move_stream_in_dispatcharr(D_CHANNEL_ID, D_CHANNEL_ID, 9)
    assert _pushed_streams(cm) == [[3, 1, 2], [3, 1, 2, 9]]


def test_the_bulk_scans_skip_deleted_channels_and_keep_their_order(db_conn):
    """The scans start from live channels; a deleted channel's rows stay behind."""
    from teamarr.database.channels.streams import (
        get_active_dispatcharr_stream_ids,
        get_all_channel_streams,
        get_all_ordered_stream_ids,
    )

    _seed_channel(db_conn, [30, 10, 20])
    db_conn.execute(
        "INSERT INTO managed_channels (id, event_id, event_provider, tvg_id, channel_name, "
        "channel_number, dispatcharr_channel_id, deleted_at) "
        "VALUES (2, '9', 'espn', 'gone', 'Gone', '5002', 200, '2026-01-01 00:00:00')"
    )
    db_conn.execute(
        "INSERT INTO managed_channel_streams (managed_channel_id, dispatcharr_stream_id, "
        "stream_name, priority) VALUES (2, 99, 'Left behind', 0)"
    )
    db_conn.commit()

    assert get_all_ordered_stream_ids(db_conn) == {1: [30, 10, 20]}
    assert {
        cid: [s.dispatcharr_stream_id for s in rows]
        for cid, rows in get_all_channel_streams(db_conn).items()
    } == {1: [30, 10, 20]}
    assert sorted(get_active_dispatcharr_stream_ids(db_conn)) == [10, 20, 30]
    assert get_all_ordered_stream_ids(db_conn)[1] == get_ordered_stream_ids(db_conn, 1)


# ---------------------------------------------------------------------------
# Streams Teamarr did not add: removed by default, left when the setting says so
# ---------------------------------------------------------------------------


def _keep(conn) -> None:
    from teamarr.database.settings import update_keep_unmanaged_streams

    update_keep_unmanaged_streams(conn, True)
    conn.commit()


@pytest.mark.parametrize(
    "remote, wanted, known, expected",
    [
        ([9, 3, 1], [1, 3], {1, 3}, [9, 3, 1]),  # 9 is somebody else's: it stays
        ([9, 3, 1], [1, 3], {1, 3, 9}, [3, 1]),  # 9 is one Teamarr took off: it goes
        ([9, 3], [1, 3], {1, 3}, [9, 3, 1]),  # a new stream still goes at the end
        ([9], [], set(), [9]),  # a channel Teamarr wants nothing on keeps it
        ([9, 3, 1], [1, 3], None, [3, 1]),  # not asked to keep: as before
    ],
)
def test_streams_teamarr_has_no_row_for_keep_their_place(remote, wanted, known, expected):
    assert keep_remote_order(remote, wanted, known) == expected


def test_the_setting_is_read_only_with_ordering_off(db_conn):
    from teamarr.database.channels.streams import keeps_unmanaged_streams, known_stream_ids

    _keep(db_conn)
    assert keeps_unmanaged_streams(db_conn) is False  # ordering is on
    assert known_stream_ids(db_conn, 1) is None
    _off(db_conn)
    assert keeps_unmanaged_streams(db_conn) is True
    update_stream_ordering_enabled(db_conn, True)
    db_conn.commit()
    assert keeps_unmanaged_streams(db_conn) is False


class TestUnmanagedStreams:
    def test_removed_by_default(self, db_factory, db_conn):
        _seed_channel(db_conn, [456, 789])
        _off(db_conn)
        cm = _manager([789, 999, 456])
        _run(db_factory, cm)
        assert _pushed_streams(cm) == [[789, 456]]

    def test_left_alone_with_the_setting_on(self, db_factory, db_conn):
        _seed_channel(db_conn, [456, 789])
        _off(db_conn)
        _keep(db_conn)
        cm = _manager([789, 999, 456])
        result = _run(db_factory, cm)
        assert _pushed_streams(cm) == []
        assert result["membership_synced"] == 0

    def test_a_new_stream_is_added_after_them(self, db_factory, db_conn):
        _seed_channel(db_conn, [111, 456, 789])
        _off(db_conn)
        _keep(db_conn)
        cm = _manager([999, 789, 456])
        _run(db_factory, cm)
        assert _pushed_streams(cm) == [[999, 789, 456, 111]]

    def test_a_stream_teamarr_took_off_is_still_removed(self, db_factory, db_conn):
        """It has a row, so it is Teamarr's and not somebody else's."""
        _seed_channel(db_conn, [456, 789])
        db_conn.execute(
            "UPDATE managed_channel_streams SET removed_at = CURRENT_TIMESTAMP, "
            "remove_reason = 'user_removed' WHERE dispatcharr_stream_id = 789"
        )
        db_conn.commit()
        _off(db_conn)
        _keep(db_conn)
        cm = _manager([789, 999, 456])
        _run(db_factory, cm)
        assert _pushed_streams(cm) == [[999, 456]]

    def test_with_ordering_on_the_setting_does_nothing(self, db_factory, db_conn):
        _seed_channel(db_conn, [456, 789])
        _keep(db_conn)
        cm = _manager([789, 999, 456])
        _run(db_factory, cm)
        assert _pushed_streams(cm) == [[456, 789]]

    def test_the_audit_and_reconciliation_do_not_report_them(self, db_factory, db_conn, caplog):
        _seed_channel(db_conn, [456, 789])
        _off(db_conn)
        assert "MISMATCH" in _audit_log(db_factory, _manager([789, 999, 456]), caplog)
        assert _stream_drift(db_conn, [789, 999, 456]) != []
        caplog.clear()
        _keep(db_conn)
        assert "MISMATCH" not in _audit_log(db_factory, _manager([789, 999, 456]), caplog)
        assert _stream_drift(db_conn, [789, 999, 456]) == []

    def test_the_mid_run_add_keeps_them(self, db_conn):
        service, cm, _ = _queued_add(db_conn, now_on_dispatcharr=[999, flush._on(1)])
        _keep(db_conn)
        service._flush_pending_stream_pushes(db_conn, StreamProcessResult())
        assert _pushed_streams(cm) == [[999, flush._on(1), flush._new(1)]]

    def test_team_channels_keep_them(self, db_factory, team):
        good, bad = removed.GOOD, removed.BAD
        with db_factory() as conn:
            reconcile_team_streams(conn, [removed._membership(team, s) for s in (good, bad)])
            _off(conn)
        assert _team_pass(db_factory, [999, bad, good]) == [[bad, good]]
        with db_factory() as conn:
            _keep(conn)
        assert _team_pass(db_factory, [999, bad, good]) == []
        cm = removed._team_manager([999, bad, good])
        exclusion.remove_team_stream(db_factory, cm, removed.TEAM, bad)
        cm.update_channel.assert_called_once_with(removed.TEAM_DISP_ID, {"streams": [999, good]})


def test_the_keep_setting_round_trips_through_the_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from teamarr.api.app import app
    from teamarr.database.connection import init_db

    path = tmp_path / "api.db"
    init_db(path)
    monkeypatch.setenv("DATABASE_PATH", str(path))
    client = TestClient(app)
    url = "/api/v1/settings/stream-ordering"
    assert client.get(url).json()["keep_unmanaged_streams"] is False
    body = {"rules": [], "keep_unmanaged_streams": True}
    assert client.put(url, json=body).json()["keep_unmanaged_streams"] is True
    assert client.put(url, json={"rules": []}).json()["keep_unmanaged_streams"] is True
