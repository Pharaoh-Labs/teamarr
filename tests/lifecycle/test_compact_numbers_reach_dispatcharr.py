"""Channel numbers placed by Teamarr reach Dispatcharr (#1323).

In compact mode the processor renumbers the database during group processing
and drops the list of moves. The end-of-run pass is the only one that pushes,
and since #1292 it finds nothing left to move — so it must compare with what
Dispatcharr holds, not with what it moved itself.

The fake below keeps Dispatcharr's numbers the way Dispatcharr does (floats) and
answers `fetch_channel_numbers` from them, so each test reads the final state a user
would see in Dispatcharr.
"""

import sqlite3
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from teamarr.consumers.generation_pipeline.phases.channel_output import (
    reassign_global_channels,
)
from teamarr.database import channel_numbers as cn

START = 5022


@pytest.fixture
def db():
    conn = sqlite3.connect(":memory:", check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        f"""
        CREATE TABLE settings (
          id INTEGER PRIMARY KEY,
          channel_range_start INTEGER DEFAULT {START},
          channel_range_end INTEGER,
          global_channel_mode TEXT DEFAULT 'auto',
          league_channel_starts TEXT DEFAULT '{{}}',
          global_consolidation_mode TEXT DEFAULT 'consolidate',
          channel_stability_mode TEXT DEFAULT 'compact',
          channel_gap_size INTEGER DEFAULT 1,
          channel_daily_reset_enabled INTEGER DEFAULT 0,
          channel_daily_reset_time TEXT DEFAULT '04:00',
          last_channel_reset_at TEXT,
          force_channel_relayout_pending INTEGER DEFAULT 0
        );
        CREATE TABLE event_epg_groups (id INTEGER PRIMARY KEY, enabled INTEGER DEFAULT 1);
        CREATE TABLE managed_channels (
          id INTEGER PRIMARY KEY, dispatcharr_channel_id INTEGER, channel_number TEXT,
          channel_number_locked INTEGER DEFAULT 0, channel_name TEXT, event_epg_group_id INTEGER,
          primary_stream_id INTEGER, event_id TEXT, sport TEXT, league TEXT,
          home_team TEXT, away_team TEXT, event_date TEXT, exception_keyword TEXT,
          created_at TEXT, deleted_at TEXT
        );
        CREATE TABLE channel_sort_priorities (
          id INTEGER PRIMARY KEY, sport TEXT, league_code TEXT, sort_priority INTEGER,
          created_at TEXT, updated_at TEXT
        );
        CREATE TABLE channel_priority_teams (id INTEGER PRIMARY KEY, sport TEXT, team_name TEXT);
        INSERT INTO settings (id) VALUES (1);
        """
    )
    return conn


class FakeDispatcharr:
    """Holds channel numbers as floats, like Dispatcharr's FloatField."""

    def __init__(self):
        self.numbers: dict[int, float | None] = {}
        self.pushes: list[tuple[int, int]] = []
        self.readable = True
        self.refuse: set[int] = set()
        self.channels = self

    def fetch_channel_numbers(self):
        if not self.readable:
            return None
        return dict(self.numbers)

    def update_channel(self, channel_id, data):
        if channel_id in self.refuse:
            return SimpleNamespace(success=False, error="500")
        self.pushes.append((channel_id, data["channel_number"]))
        self.numbers[channel_id] = float(data["channel_number"])
        return SimpleNamespace(success=True, error=None)


def _add(conn, remote, cid, name, number, event_date, event_id, keyword=None, in_remote=True):
    """A managed channel that Dispatcharr holds on the same number."""
    conn.execute(
        """INSERT INTO managed_channels
           (id, dispatcharr_channel_id, channel_name, channel_number, event_date, event_id,
            exception_keyword, sport, league)
           VALUES (?, ?, ?, ?, ?, ?, ?, 'soccer', 'eng.1')""",
        (cid, 9000 + cid, name, str(number), event_date, event_id, keyword),
    )
    if in_remote:
        remote.numbers[9000 + cid] = float(number)


def _create(conn, remote, cid, name, event_date, event_id, keyword=None):
    """What the creator does: the next free number, in Dispatcharr and the database."""
    number = cn.get_next_channel_number(conn)
    _add(conn, remote, cid, name, number, event_date, event_id, keyword)
    return number


def _end_of_run(conn, remote):
    @contextmanager
    def factory():
        yield conn

    return reassign_global_channels(factory, remote, lambda *a, **k: None)


def _teamarr(conn):
    return {
        r["channel_name"]: int(r["channel_number"])
        for r in conn.execute("SELECT * FROM managed_channels WHERE deleted_at IS NULL")
    }


def _in_dispatcharr(conn, remote):
    names = {
        9000 + r["id"]: r["channel_name"] for r in conn.execute("SELECT * FROM managed_channels")
    }
    return {names[i]: n for i, n in remote.numbers.items()}


def _three_events(conn, remote):
    _add(conn, remote, 1, "Liverpool vs Sunderland", START, "2026-12-05 15:00:00", "e1")
    _add(conn, remote, 2, "Arsenal vs Fulham", START + 1, "2026-12-06 15:00:00", "e2")
    _add(conn, remote, 3, "Leeds vs Everton", START + 2, "2026-12-07 20:00:00", "e3")


def test_new_keyword_channel_sits_next_to_its_event_in_dispatcharr(db):
    """The report: 5022 Liverpool vs Sunderland, and its 4K channel far below."""
    remote = FakeDispatcharr()
    _three_events(db, remote)
    created_at = _create(
        db, remote, 4, "Liverpool vs Sunderland (4K)", "2026-12-05 15:00:00", "e1", "4K"
    )
    assert created_at == START + 3  # created at the end of the range

    cn.reassign_all_channels(db)  # the processor's post-process pass; its moves are dropped
    _end_of_run(db, remote)

    assert _in_dispatcharr(db, remote) == {
        "Liverpool vs Sunderland": START,
        "Liverpool vs Sunderland (4K)": START + 1,
        "Arsenal vs Fulham": START + 2,
        "Leeds vs Everton": START + 3,
    }
    assert _in_dispatcharr(db, remote) == _teamarr(db)


def test_a_channel_in_place_is_not_pushed(db):
    """#1292 stays fixed: a steady-state run sends no number."""
    remote = FakeDispatcharr()
    _three_events(db, remote)

    cn.reassign_all_channels(db)
    _end_of_run(db, remote)
    _end_of_run(db, remote)

    assert remote.pushes == []


def test_only_the_numbers_that_differ_are_pushed(db):
    remote = FakeDispatcharr()
    _three_events(db, remote)
    _create(db, remote, 4, "Leeds vs Everton (4K)", "2026-12-07 20:00:00", "e3", "4K")

    cn.reassign_all_channels(db)
    _end_of_run(db, remote)

    # The new channel was created on the number it sorts to; nothing moves.
    assert remote.pushes == []
    assert _in_dispatcharr(db, remote) == _teamarr(db)


def test_an_install_already_out_of_step_converges(db):
    """A database renumbered by v2.28.0/1 with Dispatcharr never told."""
    remote = FakeDispatcharr()
    _three_events(db, remote)
    _add(
        db, remote, 4, "Liverpool vs Sunderland (4K)", START + 1, "2026-12-05 15:00:00", "e1", "4K"
    )
    db.execute("UPDATE managed_channels SET channel_number = ? WHERE id = 2", (str(START + 2),))
    db.execute("UPDATE managed_channels SET channel_number = ? WHERE id = 3", (str(START + 3),))
    # Dispatcharr still has the numbers the channels were created with.
    remote.numbers = {9001: START, 9002: START + 1, 9003: START + 2, 9004: START + 3}

    result = cn.reassign_all_channels(db)
    assert result["channels_moved"] == 0  # nothing left for the allocator to move

    _end_of_run(db, remote)

    assert _in_dispatcharr(db, remote) == _teamarr(db)
    assert len(remote.pushes) == 3


def test_a_deleted_channel_closes_the_gap_in_dispatcharr(db):
    remote = FakeDispatcharr()
    _three_events(db, remote)
    db.execute("UPDATE managed_channels SET deleted_at = '2026-12-05' WHERE id = 1")
    del remote.numbers[9001]

    cn.reassign_all_channels(db)  # next run's pre-process pass
    _end_of_run(db, remote)

    assert _in_dispatcharr(db, remote) == {
        "Arsenal vs Fulham": START,
        "Leeds vs Everton": START + 1,
    }


def test_a_refused_push_is_sent_again_next_run(db):
    remote = FakeDispatcharr()
    _three_events(db, remote)
    _create(db, remote, 4, "Liverpool vs Sunderland (4K)", "2026-12-05 15:00:00", "e1", "4K")
    cn.reassign_all_channels(db)

    remote.refuse = {9002}
    _end_of_run(db, remote)
    assert _in_dispatcharr(db, remote)["Arsenal vs Fulham"] == START + 1  # still the old number

    remote.refuse = set()
    _end_of_run(db, remote)
    assert _in_dispatcharr(db, remote) == _teamarr(db)


@pytest.mark.parametrize("held", ["5023.0", 5023.0, "5023", 5023])
def test_dispatcharr_number_formats_are_the_same_number(db, held):
    """Dispatcharr answers 5023.0; Teamarr stores '5023'."""
    remote = FakeDispatcharr()
    _three_events(db, remote)
    remote.numbers[9002] = held

    _end_of_run(db, remote)

    assert remote.pushes == []


@pytest.mark.parametrize("held", [None, "", "None", "abc", float("nan"), float("inf"), 5023.1])
def test_a_number_dispatcharr_does_not_hold_is_sent(db, held):
    """No number, an unreadable one, or 5023.1 where 5023 was placed."""
    remote = FakeDispatcharr()
    _three_events(db, remote)
    remote.numbers[9002] = held

    _end_of_run(db, remote)

    assert remote.pushes == [(9002, START + 1)]


def test_a_read_that_raises_falls_back_to_this_pass(db):
    remote = FakeDispatcharr()
    _three_events(db, remote)
    db.execute("UPDATE managed_channels SET channel_number = '5099' WHERE id = 3")

    def boom():
        raise RuntimeError("connection reset")

    remote.fetch_channel_numbers = boom

    _end_of_run(db, remote)

    assert remote.pushes == [(9003, START + 2)]


def test_a_channel_this_pass_moved_is_pushed_even_when_dispatcharr_does_not_list_it(db):
    """What happened before the comparison existed must still happen."""
    remote = FakeDispatcharr()
    _three_events(db, remote)
    db.execute("UPDATE managed_channels SET channel_number = '5099' WHERE id = 3")
    del remote.numbers[9003]

    _end_of_run(db, remote)

    assert remote.pushes == [(9003, START + 2)]


def test_numbers_taken_by_other_channels_are_skipped_and_left_alone(db):
    """Channels Teamarr does not manage keep their numbers; placement steps over them."""
    remote = FakeDispatcharr()
    _three_events(db, remote)
    remote.numbers[77] = float(START + 1)  # someone else's channel
    cn.reassign_all_channels(db, external_occupied={START + 1})

    @contextmanager
    def factory():
        yield db

    reassign_global_channels(factory, remote, lambda *a, **k: None, {START + 1})

    assert remote.numbers[77] == START + 1
    assert _teamarr(db) == {
        "Liverpool vs Sunderland": START,
        "Arsenal vs Fulham": START + 2,
        "Leeds vs Everton": START + 3,
    }
    assert {i: n for i, n in remote.numbers.items() if i != 77} == {
        9001: START,
        9002: START + 2,
        9003: START + 3,
    }


def test_a_dry_run_sends_nothing(db, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "true")
    remote = FakeDispatcharr()
    _three_events(db, remote)
    remote.numbers[9002] = 6000.0

    _end_of_run(db, remote)

    assert remote.pushes == []


def test_a_channel_dispatcharr_does_not_list_is_not_pushed(db):
    remote = FakeDispatcharr()
    _three_events(db, remote)
    _add(
        db,
        remote,
        4,
        "Gone from Dispatcharr",
        START + 3,
        "2026-12-08 20:00:00",
        "e4",
        in_remote=False,
    )
    db.execute(
        "INSERT INTO managed_channels (id, channel_name, channel_number, event_date, event_id,"
        " sport, league) VALUES (5, 'Never created', ?, '2026-12-09 20:00:00', 'e5', 'soccer',"
        " 'eng.1')",
        (str(START + 4),),
    )

    _end_of_run(db, remote)

    assert remote.pushes == []


def test_unreadable_dispatcharr_pushes_only_what_this_pass_moved(db):
    remote = FakeDispatcharr()
    _three_events(db, remote)
    db.execute("UPDATE managed_channels SET channel_number = '5099' WHERE id = 3")
    remote.numbers[9003] = 5099.0
    remote.readable = False

    _end_of_run(db, remote)

    assert remote.pushes == [(9003, START + 2)]


def test_unreadable_dispatcharr_and_nothing_moved_pushes_nothing(db):
    remote = FakeDispatcharr()
    _three_events(db, remote)
    remote.readable = False

    _end_of_run(db, remote)

    assert remote.pushes == []


def test_without_dispatcharr_the_database_is_still_renumbered(db):
    remote = FakeDispatcharr()
    _three_events(db, remote)
    db.execute("UPDATE managed_channels SET channel_number = '5099' WHERE id = 3")

    @contextmanager
    def factory():
        yield db

    assert reassign_global_channels(factory, None, lambda *a, **k: None) is False
    assert _teamarr(db)["Leeds vs Everton"] == START + 2


def test_a_shift_is_pushed_in_number_order(db):
    """Every target is another channel's current number, so the pushes stay serial."""
    remote = FakeDispatcharr()
    _three_events(db, remote)
    _create(db, remote, 4, "Liverpool vs Sunderland (4K)", "2026-12-05 15:00:00", "e1", "4K")
    cn.reassign_all_channels(db)

    _end_of_run(db, remote)

    assert [number for _, number in remote.pushes] == [START + 1, START + 2, START + 3]


def test_independent_moves_all_arrive(db):
    """No target is a current number: the parallel path."""
    remote = FakeDispatcharr()
    _three_events(db, remote)
    remote.numbers = {9001: 7001.0, 9002: 7002.0, 9003: 7003.0}

    _end_of_run(db, remote)

    assert _in_dispatcharr(db, remote) == _teamarr(db)
    assert len(remote.pushes) == 3


@pytest.mark.parametrize("mode", ["gap", "strict"])
def test_sticky_modes_push_a_number_dispatcharr_lost(db, mode):
    """Gap and strict modes send a locked number Dispatcharr does not hold, once."""
    remote = FakeDispatcharr()
    db.execute("UPDATE settings SET channel_stability_mode = ?", (mode,))
    _three_events(db, remote)
    db.execute("UPDATE managed_channels SET channel_number_locked = 1")
    remote.numbers[9002] = 6000.0

    _end_of_run(db, remote)
    assert remote.pushes == [(9002, START + 1)]

    _end_of_run(db, remote)
    assert len(remote.pushes) == 1


def test_a_week_of_runs_keeps_dispatcharr_in_step(db):
    """Create and delete across many runs; after every run both sides agree."""
    remote = FakeDispatcharr()
    next_id = 1
    for day in range(1, 8):
        # pre-process pass, as the processor runs it at the start of a run
        cn.reassign_all_channels(db)
        for slot in range(3):
            event = f"e{day}-{slot}"
            when = f"2026-12-{day:02d} {12 + slot * 3}:00:00"
            _create(db, remote, next_id, f"Game {event}", when, event)
            cn.reassign_all_channels(db)
            next_id += 1
            if slot == 1:
                _create(db, remote, next_id, f"Game {event} (4K)", when, event, "4K")
                cn.reassign_all_channels(db)
                next_id += 1
        _end_of_run(db, remote)

        live = _teamarr(db)
        assert _in_dispatcharr(db, remote) == live
        assert sorted(live.values()) == list(range(START, START + len(live)))
        for name, number in live.items():
            main = name[: -len(" (4K)")]
            if name.endswith("(4K)") and main in live:
                assert live[main] == number - 1

        # deletions happen after the numbering stage; yesterday's first game ends
        oldest = db.execute(
            "SELECT id, dispatcharr_channel_id FROM managed_channels WHERE deleted_at IS NULL"
            " ORDER BY event_date, id LIMIT 1"
        ).fetchone()
        db.execute("UPDATE managed_channels SET deleted_at = 'x' WHERE id = ?", (oldest["id"],))
        del remote.numbers[oldest["dispatcharr_channel_id"]]


# --- the real ChannelManager over a fake HTTP client -------------------------


class _Response:
    def __init__(self, payload, status=200):
        self._payload, self.status_code = payload, status

    def json(self):
        return self._payload


def _manager(pages):
    """A ChannelManager whose client serves `pages` (a list per page; None = failed page)."""
    from teamarr.dispatcharr.client import DispatcharrClient
    from teamarr.dispatcharr.managers.channels import ChannelManager

    client = DispatcharrClient.__new__(DispatcharrClient)
    client._base_url = "http://numbers.test"

    def get(url):
        page = int(url.split("page=")[1].split("&")[0]) if "page=" in url else 1
        rows = pages[page - 1]
        if rows is None:
            return _Response({}, 500)
        nxt = (
            f"/api/channels/channels/?page={page + 1}&page_size=1000" if page < len(pages) else None
        )
        return _Response(
            {"count": sum(len(p or []) for p in pages) or 1, "next": nxt, "results": rows}
        )

    client.get = get
    ChannelManager._caches.pop(client._base_url, None)
    return ChannelManager(client)


def test_the_manager_reads_numbers_from_dispatcharr_not_from_its_cache():
    """The cache is cleared only by reconciliation; a number changed since is not in it."""
    from teamarr.dispatcharr.types import DispatcharrChannel

    manager = _manager([[{"id": 1, "name": "A", "channel_number": 7777.0}]])
    manager._cache.populate(
        [DispatcharrChannel.from_api({"id": 1, "name": "A", "channel_number": 5022.0})]
    )

    assert manager.fetch_channel_numbers() == {1: 7777.0}
    assert manager._cache.get_by_id(1).channel_number == "5022.0"  # the cache is left alone


def test_the_manager_answers_none_when_dispatcharr_cannot_be_read():
    assert _manager([None]).fetch_channel_numbers() is None


def test_the_manager_reads_an_empty_dispatcharr_as_empty():
    assert _manager([[]]).fetch_channel_numbers() == {}


def test_the_manager_answers_none_when_a_later_page_fails():
    """A list with a page missing would read as 'those channels are gone'."""
    first = [{"id": i, "name": str(i), "channel_number": float(i)} for i in (1, 2)]
    assert _manager([first, None]).fetch_channel_numbers() is None


def test_the_manager_reads_every_page():
    first = [{"id": i, "name": str(i), "channel_number": float(i)} for i in (1, 2)]
    second = [{"id": i, "name": str(i), "channel_number": float(i)} for i in (3, 4)]
    assert _manager([first, second]).fetch_channel_numbers() == {1: 1.0, 2: 2.0, 3: 3.0, 4: 4.0}
