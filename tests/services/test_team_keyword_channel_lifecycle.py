"""Keyword channels of a managed team: create, remove, reserve (#1289, step 3)."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from teamarr.database import managed_team_keyword_channels as kw
from teamarr.database.managed_team_channels import (
    get_managed_team_channel,
    upsert_managed_team_channel,
)
from teamarr.database.settings import update_dispatcharr_settings
from teamarr.services.team_channel_manager import TeamChannelManager
from teamarr.services.team_channel_templates import resolve_team_channel_name


@dataclass
class Remote:
    id: int
    uuid: str
    name: str
    channel_number: str
    tvg_id: str | None = None
    streams: tuple = ()
    channel_group_id: int | None = None
    channel_profile_ids: tuple | None = None
    stream_profile_id: int | None = None
    logo_id: int | None = None


class Dispatcharr:
    def __init__(self, *channels):
        self.channels = {c.id: c for c in channels}
        self.created, self.updated, self.deleted, self.reads = [], [], [], 0
        self._next = 500

    def fetch_channels(self):
        self.reads += 1
        return list(self.channels.values())

    def get_channels(self):
        return self.fetch_channels()

    def get_channel_existence(self, channel_id, use_cache=True):
        channel = self.channels.get(channel_id)
        return channel, channel is None

    def create_channel(self, **data):
        self._next += 1
        self.created.append(data)
        self.channels[self._next] = Remote(
            id=self._next,
            uuid=f"u{self._next}",
            name=data["name"],
            channel_number=str(data["channel_number"]),
            tvg_id=data["tvg_id"],
            streams=tuple(data.get("stream_ids") or ()),
            channel_group_id=data.get("channel_group_id"),
        )
        return SimpleNamespace(
            success=True, channel={"id": self._next, "uuid": f"u{self._next}"}, error=None
        )

    def update_channel(self, channel_id, changes):
        self.updated.append((channel_id, changes))
        return SimpleNamespace(success=True, error=None)

    def delete_channel(self, channel_id):
        self.deleted.append(channel_id)
        self.channels.pop(channel_id, None)
        return SimpleNamespace(success=True, error=None)


def _factory(conn):
    class Context:
        def __enter__(self):
            return conn

        def __exit__(self, *_):
            conn.commit()

    return Context


def _add_team(conn, name, pid, channel_id, number):
    cur = conn.execute(
        "INSERT INTO teams (provider, provider_team_id, primary_league, leagues, sport, "
        "team_name, channel_id, active, managed_channel_enabled) "
        "VALUES ('espn', ?, 'nfl', '[\"nfl\"]', 'football', ?, ?, 1, 1)",
        (pid, name, f"team.{pid}"),
    )
    upsert_managed_team_channel(
        conn,
        team_id=cur.lastrowid,
        dispatcharr_channel_id=channel_id,
        dispatcharr_uuid=f"main{channel_id}",
        channel_number=number,
        sync_status="ready",
    )
    return cur.lastrowid


@pytest.fixture
def setup(db_conn):
    db_conn.execute("DELETE FROM consolidation_exception_keywords")
    db_conn.execute(
        "INSERT INTO consolidation_exception_keywords (label, match_terms, behavior, enabled) "
        "VALUES ('Spanish', 'Spanish, (ESP)', 'separate', 1)"
    )
    db_conn.execute(
        "INSERT INTO event_epg_groups (id, name, leagues, enabled) VALUES (7, 'src', '[]', 1)"
    )
    team = _add_team(db_conn, "Detroit Lions", "8", 10, 9000)
    update_dispatcharr_settings(db_conn, managed_team_channel_exception_keywords=True)
    db_conn.commit()
    dispatcharr = Dispatcharr(
        Remote(10, "main10", "Detroit Lions", "9000", "team.8"),
        Remote(77, "x", "Someone else's channel", "9001"),
    )
    return db_conn, team, dispatcharr, TeamChannelManager(_factory(db_conn), dispatcharr)


def _matched(stream_id, name):
    event = SimpleNamespace(
        id="game-1",
        provider="espn",
        league="nfl",
        sport="football",
        name="Chicago Bears at Detroit Lions",
        short_name="CHI @ DET",
        start_time=datetime.now(UTC) - timedelta(minutes=5),
        status=SimpleNamespace(state="in", detail=None, period=None, clock=None),
        home_team=SimpleNamespace(id="8", name="Detroit Lions"),
        away_team=SimpleNamespace(id="3", name="Chicago Bears"),
        sessions=None,
    )
    return {
        "event": event,
        "stream": {"id": stream_id, "name": name},
        "source_group_id": 7,
        "match_method": "fuzzy",
    }


GAME = [_matched(1, "NFL: Bears at Lions"), _matched(2, "NFL: Bears at Lions (ESP)")]


def test_channel_exists_while_a_keyword_stream_is_attached_and_returns_as_itself(setup):
    conn, team, dispatcharr, manager = setup
    manager.sync_stream_memberships(GAME)
    result = manager.sync_keyword_channels()
    assert (result["created"], result["errors"], result["conflicts"]) == (1, 0, 0)
    created = dispatcharr.created[0]
    assert created["name"] == "Detroit Lions (Spanish)"
    assert created["tvg_id"] == "team.8.spanish"
    assert created["channel_number"] == 9002  # 9000 main, 9001 someone else's
    assert created["stream_ids"] == [2]
    row = kw.get_keyword_channel(conn, team, "Spanish")
    assert row.present and row.channel_number == "9002"

    # Steady state: nothing to change, nothing sent.
    again = manager.sync_keyword_channels()
    assert (again["created"], again["synced"]) == (0, 1)
    assert dispatcharr.updated == [] and dispatcharr.deleted == []

    # The game is over: its streams leave, and the channel with them.
    manager.sync_stream_memberships([])
    assert manager.sync_keyword_channels()["removed"] == 1
    assert dispatcharr.deleted == [row.dispatcharr_channel_id]
    away = kw.get_keyword_channel(conn, team, "Spanish")
    assert not away.present and (away.channel_number, away.tvg_id) == ("9002", "team.8.spanish")
    assert get_managed_team_channel(conn, team).dispatcharr_channel_id == 10  # main untouched

    # Next game: the same number and tvg-id.
    manager.sync_stream_memberships(GAME)
    manager.sync_keyword_channels()
    back = dispatcharr.created[-1]
    assert (back["channel_number"], back["tvg_id"]) == (9002, "team.8.spanish")
    assert kw.get_keyword_channel(conn, team, "Spanish").id == row.id


def test_off_or_idle_makes_no_dispatcharr_read_and_off_removes_the_channel(setup):
    conn, team, dispatcharr, manager = setup
    manager.sync_keyword_channels()
    assert dispatcharr.reads == 0  # on, but no keyword stream anywhere

    manager.sync_stream_memberships(GAME)
    manager.sync_keyword_channels()
    update_dispatcharr_settings(conn, managed_team_channel_exception_keywords=False)
    assert manager.sync_keyword_channels()["removed"] == 1
    assert not kw.get_keyword_channel(conn, team, "Spanish").present
    reads = dispatcharr.reads
    manager.sync_keyword_channels()
    assert dispatcharr.reads == reads


def test_a_reserved_number_is_not_given_to_a_team_while_its_channel_is_away(setup):
    conn, team, dispatcharr, manager = setup
    manager.sync_stream_memberships(GAME)
    manager.sync_keyword_channels()
    manager.sync_stream_memberships([])
    manager.sync_keyword_channels()  # away; 9002 no longer in Dispatcharr's list
    conn.execute(
        "INSERT INTO teams (provider, provider_team_id, primary_league, leagues, sport, "
        "team_name, channel_id, active, managed_channel_enabled) "
        "VALUES ('espn', '3', 'nfl', '[\"nfl\"]', 'football', 'Chicago Bears', 'team.3', 1, 1)"
    )
    conn.commit()
    manager.sync(relayout=True)
    handed_out = [c["channel_number"] for c in dispatcharr.created[1:]] + [
        changes["channel_number"]
        for _, changes in dispatcharr.updated
        if "channel_number" in changes
    ]
    assert handed_out and 9002 not in handed_out and 9001 not in handed_out


def test_a_number_taken_while_away_is_replaced_not_duplicated(setup):
    conn, team, dispatcharr, manager = setup
    manager.sync_stream_memberships(GAME)
    manager.sync_keyword_channels()
    manager.sync_stream_memberships([])
    manager.sync_keyword_channels()
    dispatcharr.channels[78] = Remote(78, "y", "Hand-made", "9002")
    manager.sync_stream_memberships(GAME)
    manager.sync_keyword_channels()
    assert dispatcharr.created[-1]["channel_number"] == 9003
    assert kw.get_keyword_channel(conn, team, "Spanish").channel_number == "9003"


def test_a_channel_teamarr_does_not_own_is_never_deleted_or_adopted(setup):
    conn, team, dispatcharr, manager = setup
    dispatcharr.channels[90] = Remote(90, "foreign", "Lions ES", "9500", "team.8.spanish")
    manager.sync_stream_memberships(GAME)
    result = manager.sync_keyword_channels()
    assert result["conflicts"] == 1 and dispatcharr.created == []
    assert not kw.get_keyword_channel(conn, team, "Spanish").present

    del dispatcharr.channels[90]
    manager.sync_keyword_channels()
    row = kw.get_keyword_channel(conn, team, "Spanish")
    dispatcharr.channels[row.dispatcharr_channel_id].uuid = "replaced"
    manager.sync_stream_memberships([])
    result = manager.sync_keyword_channels()
    assert result["conflicts"] == 1 and dispatcharr.deleted == []


def test_unmanaging_the_team_removes_its_keyword_channels_and_reservations(setup):
    conn, team, dispatcharr, manager = setup
    manager.sync_stream_memberships(GAME)
    manager.sync_keyword_channels()
    keyword_id = kw.get_keyword_channel(conn, team, "Spanish").dispatcharr_channel_id
    removed, error = manager.remove_team_channel(team)
    assert removed and error is None
    assert sorted(dispatcharr.deleted) == [10, keyword_id]
    assert kw.list_keyword_channels(conn, team) == []


def test_the_ordering_pass_keeps_each_channel_to_its_own_streams(setup):
    conn, team, dispatcharr, manager = setup
    manager.sync_stream_memberships(GAME + [_matched(3, "NFL: Bears at Lions Spanish HD")])
    manager.sync_keyword_channels()
    keyword_id = kw.get_keyword_channel(conn, team, "Spanish").dispatcharr_channel_id
    dispatcharr.channels[keyword_id].streams = (2,)  # 3 arrived after the create
    manager.sync_stream_ordering()
    pushed = dict(dispatcharr.updated)
    assert pushed[10] == {"streams": [1]}
    assert sorted(pushed[keyword_id]["streams"]) == [2, 3]


def test_keyword_channels_are_output_never_channel_source_input(setup):
    from teamarr.consumers.event_group_processor.stream_fetcher import managed_channel_ids

    conn, team, dispatcharr, manager = setup
    manager.sync_stream_memberships(GAME)
    manager.sync_keyword_channels()
    keyword_id = kw.get_keyword_channel(conn, team, "Spanish").dispatcharr_channel_id
    assert {10, keyword_id} <= managed_channel_ids(_factory(conn))


@pytest.mark.parametrize(
    ("template", "label", "expected"),
    [
        (None, None, "Detroit Lions"),
        (None, "Spanish", "Detroit Lions (Spanish)"),
        ("NFL | {team_name}", "Spanish", "NFL | Detroit Lions (Spanish)"),
        ("{team_name} [{exception_keyword}]", "Spanish", "Detroit Lions [Spanish]"),
        ("{team_name} [{exception_keyword}]", None, "Detroit Lions"),
        ("{team_name} - {exception_keyword}", None, "Detroit Lions"),
        ("{exception_keyword} | {team_name}", None, "Detroit Lions"),
    ],
)
def test_channel_name_places_or_appends_the_keyword(
    db_conn, db_factory, monkeypatch, template, label, expected
):
    import teamarr.services.league_mappings as lm

    monkeypatch.setattr(lm, "_league_mapping_service", None, raising=False)
    lm.init_league_mapping_service(db_factory)
    team = {
        "team_name": "Detroit Lions",
        "primary_league": "nfl",
        "sport": "football",
        "provider": "espn",
        "provider_team_id": "8",
        "channel_id": "team.8",
    }
    assert resolve_team_channel_name(db_conn, team, template, label) == expected


def test_with_no_team_group_configured_the_keyword_channel_follows_the_main_channel(setup):
    """Seen on the first live test: the main channel sat in the user's own group
    and the keyword channel was created in Dispatcharr's default group."""
    conn, team, dispatcharr, manager = setup
    dispatcharr.channels[10].channel_group_id = 4368
    manager.sync_stream_memberships(GAME)
    manager.sync_keyword_channels()
    assert dispatcharr.created[0]["channel_group_id"] == 4368

    # The user moves the main channel: the keyword channel is moved after it.
    keyword_id = kw.get_keyword_channel(conn, team, "Spanish").dispatcharr_channel_id
    dispatcharr.channels[10].channel_group_id = 5000
    manager.sync_keyword_channels()
    assert (keyword_id, {"channel_group_id": 5000}) in dispatcharr.updated


def test_channels_page_lists_a_keyword_channel_and_its_own_streams(setup, monkeypatch):
    from teamarr.api.routes import channels as route

    conn, team, dispatcharr, manager = setup
    manager.sync_stream_memberships(GAME)
    manager.sync_keyword_channels()
    monkeypatch.setattr(route, "get_db", _factory(conn))
    monkeypatch.setattr(route, "get_dispatcharr_connection", lambda *_: None)

    listed = route.list_managed_channels(
        group_id=None, sport=None, league=None, include_deleted=False
    ).channels
    rows = {c.id: c for c in listed if c.channel_type == "team"}
    main, keyword = rows[-team], next(c for c in rows.values() if c.exception_keyword)
    assert main.exception_keyword is None and main.tvg_id == "team.8"
    assert keyword.id <= -route.KEYWORD_CHANNEL_ID_BASE
    assert (keyword.channel_name, keyword.channel_number, keyword.tvg_id) == (
        "Detroit Lions (Spanish)",
        "9002",
        "team.8.spanish",
    )
    assert route._team_channel_ref(conn, keyword.id) == (team, "Spanish")
    assert route._team_channel_ref(conn, -team) == (team, None)

    # Away again: the reservation is not a channel, so it is not listed.
    manager.sync_stream_memberships([])
    manager.sync_keyword_channels()
    listed = route.list_managed_channels(
        group_id=None, sport=None, league=None, include_deleted=False
    ).channels
    assert not [c for c in listed if c.exception_keyword]


def test_remove_and_undo_reach_the_keyword_channel_the_stream_is_on(setup):
    from teamarr.services import channel_stream_exclusion as exclusion

    conn, team, dispatcharr, manager = setup
    manager.sync_stream_memberships(GAME)
    manager.sync_keyword_channels()
    keyword_id = kw.get_keyword_channel(conn, team, "Spanish").dispatcharr_channel_id
    dispatcharr.channels[10].streams = (1,)

    exclusion.remove_team_stream(_factory(conn), dispatcharr, team, 2)
    assert dispatcharr.updated == [(keyword_id, {"streams": []})]  # main list unchanged

    # The run does not put it back, and the emptied keyword channel goes away.
    manager.sync_stream_memberships(GAME)
    assert manager.sync_keyword_channels()["removed"] == 1

    dispatcharr.updated.clear()
    exclusion.restore_team_stream(_factory(conn), dispatcharr, team, 2)
    manager.sync_keyword_channels()
    assert dispatcharr.created[-1]["stream_ids"] == [2]


def _sub_channels(conn, on):
    conn.execute("UPDATE settings SET keyword_sub_channels_team = ?", (int(on),))
    conn.commit()


def test_as_a_sub_channel_the_keyword_channel_takes_the_main_number_and_a_decimal(setup):
    conn, team, dispatcharr, manager = setup
    _sub_channels(conn, True)
    manager.sync_stream_memberships(GAME)
    manager.sync_keyword_channels()
    assert dispatcharr.created[-1]["channel_number"] == "9000.1"
    assert kw.get_keyword_channel(conn, team, "Spanish").channel_number == "9000.1"
    # No whole number is held, so the team range loses nothing.
    assert kw.reserved_keyword_numbers(conn) == set()

    # The main channel is renumbered: the keyword channel follows it.
    conn.execute(
        "UPDATE managed_team_channels SET channel_number = 9005 WHERE team_id = ?", (team,)
    )
    conn.commit()
    dispatcharr.updated.clear()
    manager.sync_keyword_channels()
    assert [c for _, c in dispatcharr.updated if "channel_number" in c] == [
        {"channel_number": 9005.1}
    ]
    assert kw.get_keyword_channel(conn, team, "Spanish").channel_number == "9005.1"


def test_switching_sub_channels_moves_an_existing_keyword_channel_both_ways(setup):
    conn, team, dispatcharr, manager = setup
    manager.sync_stream_memberships(GAME)
    manager.sync_keyword_channels()
    keyword_id = kw.get_keyword_channel(conn, team, "Spanish").dispatcharr_channel_id
    assert dispatcharr.channels[keyword_id].channel_number == "9002"

    _sub_channels(conn, True)
    manager.sync_keyword_channels()
    assert dispatcharr.updated[-1] == (keyword_id, {"channel_number": 9000.1})
    dispatcharr.channels[keyword_id].channel_number = "9000.1"

    _sub_channels(conn, False)
    manager.sync_keyword_channels()
    assert dispatcharr.updated[-1] == (keyword_id, {"channel_number": 9002})
    assert kw.get_keyword_channel(conn, team, "Spanish").channel_number == "9002"


def test_a_keyword_without_a_decimal_keeps_a_whole_number_as_a_team_sub_channel(setup):
    conn, team, dispatcharr, manager = setup
    _sub_channels(conn, True)
    # Nine channel-making keywords ahead of Spanish in the list.
    conn.execute("UPDATE consolidation_exception_keywords SET sort_order = 99")
    for i in range(9):
        conn.execute(
            "INSERT INTO consolidation_exception_keywords"
            " (label, match_terms, behavior, sort_order) VALUES (?, ?, 'separate', ?)",
            (f"K{i}", f"zz{i}", i),
        )
    conn.commit()
    manager.sync_stream_memberships(GAME)
    manager.sync_keyword_channels()
    assert dispatcharr.created[-1]["channel_number"] == 9002
