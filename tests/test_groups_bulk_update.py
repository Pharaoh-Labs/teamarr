"""Bulk edit covers stream filters, custom regex and the subscription override (#551).

The DB layer always accepted every field; the bulk request model exposed only a
handful. Bulk carries one control per regex: setting a pattern also switches
it on for every selected source, clearing it switches it off. Fields the
request does not mention are left exactly as they were.
"""

import sqlite3

import pytest
from fastapi.testclient import TestClient

from teamarr.api.app import app
from teamarr.database import init_db

client = TestClient(app)


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    init_db()


def _make_group(name: str, **extra) -> int:
    resp = client.post("/api/v1/groups", json={"name": name, "leagues": ["eng.1"], **extra})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def _get(gid: int) -> dict:
    return client.get(f"/api/v1/groups/{gid}").json()


def test_streaming_only_team_feed_setting_is_per_source_and_defaults_off(isolated_db):
    opted_in = _make_group("A", team_streams_enabled=True, skip_streaming_only_team_feeds=True)
    default = _make_group("B", team_streams_enabled=True)
    assert _get(opted_in)["skip_streaming_only_team_feeds"] is True
    assert _get(default)["skip_streaming_only_team_feeds"] is False

    response = client.put(
        f"/api/v1/groups/{opted_in}", json={"skip_streaming_only_team_feeds": False}
    )
    assert response.status_code == 200, response.text
    assert _get(opted_in)["skip_streaming_only_team_feeds"] is False


def test_an_existing_database_gains_the_streaming_only_column_on_startup(tmp_path):
    """Upgrade path: reconciliation adds the column to a database from before it."""
    path = tmp_path / "old.db"
    init_db(path)
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE event_epg_groups DROP COLUMN skip_streaming_only_team_feeds")
    conn.commit()
    conn.close()

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv("DATABASE_PATH", str(path))
    try:
        init_db(path)
        group_id = _make_group("A", skip_streaming_only_team_feeds=True)
        assert _get(group_id)["skip_streaming_only_team_feeds"] is True
    finally:
        monkeypatch.undo()
    conn = sqlite3.connect(path)
    try:
        (notnull, default) = conn.execute(
            "SELECT [notnull], dflt_value FROM pragma_table_info('event_epg_groups') "
            "WHERE name = 'skip_streaming_only_team_feeds'"
        ).fetchone()
        assert (notnull, default) == (1, "0")
    finally:
        conn.close()


class TestBulkRegex:
    def test_setting_a_pattern_also_enables_it_on_every_group(self, isolated_db):
        a, b = _make_group("A"), _make_group("B")

        resp = client.put(
            "/api/v1/groups/bulk",
            json={
                "group_ids": [a, b],
                "stream_include_regex": r"EPL|Premier",
                "custom_regex_teams": r"(?P<team1>\w+) v (?P<team2>\w+)",
            },
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["total_updated"] == 2

        for gid in (a, b):
            got = _get(gid)
            assert got["stream_include_regex"] == r"EPL|Premier"
            assert got["stream_include_regex_enabled"] is True
            assert got["custom_regex_teams"] == r"(?P<team1>\w+) v (?P<team2>\w+)"
            assert got["custom_regex_teams_enabled"] is True

    def test_clearing_a_pattern_also_disables_it(self, isolated_db):
        gid = _make_group("A", stream_exclude_regex=r"\(ALT\)", stream_exclude_regex_enabled=True)
        assert _get(gid)["stream_exclude_regex_enabled"] is True

        resp = client.put(
            "/api/v1/groups/bulk",
            json={"group_ids": [gid], "clear_stream_exclude_regex": True},
        )
        assert resp.status_code == 200, resp.text
        got = _get(gid)
        assert got["stream_exclude_regex"] is None
        assert got["stream_exclude_regex_enabled"] is False

    def test_unmentioned_fields_are_left_alone(self, isolated_db):
        gid = _make_group(
            "A",
            custom_regex_date=r"(?P<day>\d+)/(?P<month>\d+)",
            custom_regex_date_enabled=True,
            skip_builtin_filter=True,
        )

        resp = client.put(
            "/api/v1/groups/bulk",
            json={"group_ids": [gid], "custom_regex_league": r"(?P<league>NHL)"},
        )
        assert resp.status_code == 200, resp.text
        got = _get(gid)
        assert got["custom_regex_date"] == r"(?P<day>\d+)/(?P<month>\d+)"
        assert got["custom_regex_date_enabled"] is True
        assert got["skip_builtin_filter"] is True
        assert got["custom_regex_league"] == r"(?P<league>NHL)"
        assert got["custom_regex_league_enabled"] is True

    def test_skip_builtin_filter_is_bulk_settable(self, isolated_db):
        a, b = _make_group("A"), _make_group("B", skip_builtin_filter=True)

        resp = client.put(
            "/api/v1/groups/bulk", json={"group_ids": [a, b], "skip_builtin_filter": False}
        )
        assert resp.status_code == 200, resp.text
        assert _get(a)["skip_builtin_filter"] is False
        assert _get(b)["skip_builtin_filter"] is False


class TestBulkSubscriptionOverride:
    def test_set_and_clear_subscription_leagues(self, isolated_db):
        a, b = _make_group("A"), _make_group("B")

        resp = client.put(
            "/api/v1/groups/bulk",
            json={"group_ids": [a, b], "subscription_leagues": ["nfl", "eng.1"]},
        )
        assert resp.status_code == 200, resp.text
        assert _get(a)["subscription_leagues"] == ["nfl", "eng.1"]
        assert _get(b)["subscription_leagues"] == ["nfl", "eng.1"]

        resp = client.put(
            "/api/v1/groups/bulk",
            json={"group_ids": [a], "clear_subscription_leagues": True},
        )
        assert resp.status_code == 200, resp.text
        assert _get(a)["subscription_leagues"] is None
        assert _get(b)["subscription_leagues"] == ["nfl", "eng.1"]
