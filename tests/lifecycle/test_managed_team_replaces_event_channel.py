"""Opt-in: a game on a managed team channel gets no event channel (#1353).

The team filter cannot do this: a team channel is fed from the matches left
after the team filter, so excluding the team empties its own channel. The
drop therefore runs after the team channels have collected their matches.
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from teamarr.database.managed_team_channels import upsert_managed_team_channel
from teamarr.database.settings import get_dispatcharr_settings, update_dispatcharr_settings

SETTING = "managed_team_channel_replaces_event_channel"


@pytest.fixture
def processor(db_factory):
    from teamarr.consumers.event_group_processor import EventGroupProcessor

    with patch("teamarr.consumers.event_group_processor.processor.create_default_service"):
        return EventGroupProcessor(db_factory=db_factory)


def _team(conn, *, team_id="8", name="Detroit Lions", channel=10, active=1, managed=1):
    cur = conn.execute(
        "INSERT INTO teams (provider, provider_team_id, primary_league, leagues, sport, "
        "team_name, channel_id, active, managed_channel_enabled) "
        "VALUES ('espn', ?, 'nfl', '[\"nfl\"]', 'football', ?, ?, ?, ?)",
        (team_id, name, f"team.{team_id}", active, managed),
    )
    if channel is not None:
        upsert_managed_team_channel(
            conn,
            team_id=cur.lastrowid,
            dispatcharr_channel_id=channel,
            dispatcharr_uuid=f"u{team_id}",
            channel_number=9000 + int(team_id),
            sync_status="in_sync",
        )
    conn.commit()


def _match(event_id, home, away, league="nfl", provider="espn", **extra):
    event = SimpleNamespace(
        id=event_id,
        provider=provider,
        league=league,
        home_team=SimpleNamespace(id=home),
        away_team=SimpleNamespace(id=away),
    )
    return {"event": event, "stream": {"id": int(event_id), "name": f"s{event_id}"}, **extra}


GAMES = [_match("1", "8", "3"), _match("2", "3", "8"), _match("3", "5", "6")]


def test_off_by_default_and_drops_nothing(processor, db_conn):
    _team(db_conn)
    assert getattr(get_dispatcharr_settings(db_conn), SETTING) is False
    kept, dropped = processor._filter_managed_team_games(list(GAMES), db_conn)
    assert kept == GAMES and dropped == set()


def test_on_drops_the_teams_home_and_away_games_only(processor, db_conn):
    _team(db_conn)
    update_dispatcharr_settings(db_conn, **{SETTING: True})
    kept, dropped = processor._filter_managed_team_games(list(GAMES), db_conn)
    assert [m["event"].id for m in kept] == ["3"]
    assert dropped == {"1", "2"}


@pytest.mark.parametrize(
    "team_kwargs",
    [
        {"channel": None},  # channel not created in Dispatcharr yet
        {"active": 0},  # team deactivated: its channel takes no streams
        {"managed": 0},  # not a managed team
    ],
)
def test_a_team_whose_channel_takes_no_games_keeps_its_event_channels(
    processor, db_conn, team_kwargs
):
    _team(db_conn, **team_kwargs)
    update_dispatcharr_settings(db_conn, **{SETTING: True})
    kept, dropped = processor._filter_managed_team_games(list(GAMES), db_conn)
    assert kept == GAMES and dropped == set()


def test_a_game_outside_the_teams_leagues_or_provider_is_kept(processor, db_conn):
    _team(db_conn)
    update_dispatcharr_settings(db_conn, **{SETTING: True})
    games = [
        _match("4", "8", "3", league="ncaaf"),  # same id, another league
        _match("5", "8", "3", provider="tsdb"),  # same id, another provider
    ]
    kept, dropped = processor._filter_managed_team_games(list(games), db_conn)
    assert kept == games and dropped == set()


def test_a_segment_channel_is_dropped_under_its_own_id(processor, db_conn):
    _team(db_conn)
    update_dispatcharr_settings(db_conn, **{SETTING: True})
    _, dropped = processor._filter_managed_team_games(
        [_match("1", "8", "3", segment="prelims")], db_conn
    )
    assert dropped == {"1-prelims"}


def test_an_existing_event_channel_is_removed_with_its_own_reason(processor, db_conn):
    from tests.fakes import FakeGroup

    channels = [SimpleNamespace(id=1, event_id="1", channel_name="Bears at Lions")]
    events = {"1": GAMES[0]["event"], "3": GAMES[2]["event"]}
    with (
        patch("teamarr.database.channels.get_managed_channels_for_group", return_value=channels),
        patch.object(processor, "_delete_channel_for_team_filter", return_value=True) as delete,
    ):
        removed = processor._cleanup_team_filtered_channels(
            FakeGroup(id=1), db_conn, events, passed_event_ids={"3"}, managed_team_event_ids={"1"}
        )
    assert removed == 1
    assert delete.call_args.kwargs["reason"] == "managed_team_channel"


def test_the_setting_round_trips_through_the_api(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from teamarr.api.app import app
    from teamarr.database.connection import init_db

    path = tmp_path / "api.db"
    init_db(path)
    monkeypatch.setenv("DATABASE_PATH", str(path))
    client = TestClient(app)
    assert client.get("/api/v1/settings/dispatcharr").json()[SETTING] is False
    assert client.put("/api/v1/settings/dispatcharr", json={SETTING: True}).status_code == 200
    assert client.get("/api/v1/settings/dispatcharr").json()[SETTING] is True


def test_team_channels_collect_their_matches_before_the_drop():
    """The drop must follow the callback that feeds team channels."""
    import inspect

    from teamarr.consumers.event_group_processor import processor as module

    source = inspect.getsource(module)
    assert source.index("self._matched_stream_callback(group.id, matched_streams)") < source.index(
        "self._filter_managed_team_games("
    )
