"""Exception keywords on managed team channels: routing (#1289, step 2)."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from teamarr.database.managed_team_channel_streams import (
    active_stream_ids,
    get_assigned_team_streams,
)
from teamarr.database.managed_team_channels import (
    list_recording_targets,
    upsert_managed_team_channel,
)
from teamarr.database.settings import get_dispatcharr_settings, update_dispatcharr_settings
from teamarr.services.team_channel_manager import TeamChannelManager


class _Channels:
    """Stands in for the Dispatcharr channel manager; routing never calls it."""


@pytest.fixture
def team(db_conn):
    db_conn.execute("DELETE FROM consolidation_exception_keywords")
    cur = db_conn.execute(
        "INSERT INTO teams (provider, provider_team_id, primary_league, leagues, sport, "
        "team_name, channel_id, active, managed_channel_enabled, managed_channel_record) "
        "VALUES ('espn', '8', 'nfl', '[\"nfl\"]', 'football', 'Detroit Lions', 'team.8', 1, 1, 1)"
    )
    upsert_managed_team_channel(
        db_conn,
        team_id=cur.lastrowid,
        dispatcharr_channel_id=10,
        dispatcharr_uuid="u",
        channel_number=9000,
        sync_status="in_sync",
    )
    db_conn.execute(
        "INSERT INTO event_epg_groups (id, name, leagues, enabled) VALUES (7, 'src', '[]', 1)"
    )
    for label, terms, behavior in (
        ("Spanish", "Spanish, (ESP)", "separate"),
        ("Radio", "Radio", "ignore"),
        ("4K", "4K", "consolidate"),
    ):
        db_conn.execute(
            "INSERT INTO consolidation_exception_keywords (label, match_terms, behavior, enabled) "
            "VALUES (?, ?, ?, 1)",
            (label, terms, behavior),
        )
    db_conn.commit()
    return cur.lastrowid


def _factory(conn):
    class Context:
        def __enter__(self):
            return conn

        def __exit__(self, *_):
            conn.commit()

    return Context


def _matched(stream_id, name, **extra):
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
        **extra,
    }


STREAMS = [
    (1, "NFL: Bears at Lions"),
    (2, "NFL: Bears at Lions (ESP)"),
    (3, "NFL: Bears at Lions Radio"),
    (4, "NFL: Bears at Lions 4K"),
]


def _sync(conn):
    manager = TeamChannelManager(_factory(conn), _Channels())
    return manager.sync_stream_memberships([_matched(i, n) for i, n in STREAMS])


def _keywords(conn):
    return {
        r["dispatcharr_stream_id"]: r["exception_keyword"]
        for r in conn.execute("SELECT * FROM managed_team_channel_streams WHERE removed_at IS NULL")
    }


def test_setting_is_off_by_default_and_every_stream_stays_on_the_main_channel(db_conn, team):
    assert get_dispatcharr_settings(db_conn).managed_team_channel_exception_keywords is False
    result = _sync(db_conn)
    assert result["memberships"] == 4 and "ignored" not in result
    assert _keywords(db_conn) == {1: None, 2: None, 3: None, 4: None}
    assert sorted(active_stream_ids(db_conn, team)) == [1, 2, 3, 4]


def test_ignore_drops_and_both_channel_making_behaviours_route(db_conn, team):
    update_dispatcharr_settings(db_conn, managed_team_channel_exception_keywords=True)
    result = _sync(db_conn)
    assert result["memberships"] == 3 and result["ignored"] == 1
    # "consolidate" is the list's Sub-Consolidate: on an event it makes a
    # keyword channel, so it does here too.
    assert _keywords(db_conn) == {1: None, 2: "Spanish", 4: "4K"}

    # The main channel never carries the keyword channel's stream, and the reverse.
    assert sorted(active_stream_ids(db_conn, team)) == [1]
    assert active_stream_ids(db_conn, team, exception_keyword="Spanish") == [2]
    assert active_stream_ids(db_conn, team, exception_keyword="4K") == [4]
    assert [r["dispatcharr_stream_id"] for r in get_assigned_team_streams(db_conn, team)] == [1]
    assert [
        r["dispatcharr_stream_id"]
        for r in get_assigned_team_streams(db_conn, team, exception_keyword="Spanish")
    ] == [2]


def test_turning_the_setting_on_and_off_moves_an_attached_stream(db_conn, team):
    _sync(db_conn)
    update_dispatcharr_settings(db_conn, managed_team_channel_exception_keywords=True)
    _sync(db_conn)
    assert _keywords(db_conn) == {1: None, 2: "Spanish", 4: "4K"}  # 3 released, 2 and 4 moved
    update_dispatcharr_settings(db_conn, managed_team_channel_exception_keywords=False)
    _sync(db_conn)
    assert _keywords(db_conn) == {1: None, 2: None, 3: None, 4: None}


def test_a_game_with_only_a_keyword_stream_is_not_recorded(db_conn, team):
    """Recordings stay on the main channel, and a channel with no stream records nothing."""
    update_dispatcharr_settings(db_conn, managed_team_channel_exception_keywords=True)
    manager = TeamChannelManager(_factory(db_conn), _Channels())
    manager.sync_stream_memberships([_matched(2, "NFL: Bears at Lions (ESP)")])
    assert list_recording_targets(db_conn) == []
    manager.sync_stream_memberships(
        [_matched(2, "NFL: Bears at Lions (ESP)"), _matched(1, "NFL: Bears at Lions")]
    )
    assert [t["event_id"] for t in list_recording_targets(db_conn)] == ["game-1"]


def test_keyword_evidence_from_the_guide_programme_is_read(db_conn, team):
    update_dispatcharr_settings(db_conn, managed_team_channel_exception_keywords=True)
    manager = TeamChannelManager(_factory(db_conn), _Channels())
    manager.sync_stream_memberships(
        [_matched(9, "ESPN Deportes", epg_program_title="NFL en Spanish | Bears at Lions")]
    )
    assert _keywords(db_conn) == {9: "Spanish"}


def test_settings_api_round_trip(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from teamarr.api.app import app
    from teamarr.database.connection import init_db

    path = tmp_path / "api.db"
    init_db(path)
    monkeypatch.setenv("DATABASE_PATH", str(path))
    client = TestClient(app)
    key = "managed_team_channel_exception_keywords"
    assert client.get("/api/v1/settings/dispatcharr").json()[key] is False
    resp = client.put("/api/v1/settings/dispatcharr", json={key: True})
    assert resp.status_code == 200 and resp.json()[key] is True
    resp = client.put("/api/v1/settings/dispatcharr", json={"cleanup_unused_logos": True})
    assert resp.json()[key] is True
