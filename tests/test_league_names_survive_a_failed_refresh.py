"""A league never reaches the interface without a name (#1316).

A league Teamarr discovers from ESPN gets its display name from one request
per league during the directory refresh. When that request failed, the name
was stored empty — and the table is rewritten whole, so the empty name
replaced a good one. On one install 68 of 351 leagues were nameless, and a
subscription holding three of them blanked the Stream Priority page, whose
sort compared names with no guard.

Three layers: the refresh keeps what it already knew, the league list shows a
nameless league by its code, and the interface sorts tolerate a missing name
(frontend, not tested here).
"""

import pytest
from fastapi.testclient import TestClient

from teamarr.api.app import app
from teamarr.consumers.cache.refresh import CacheRefresher, _carry_over_league_labels
from teamarr.database import init_db
from teamarr.database.connection import get_connection, get_db


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    init_db()
    conn = get_connection(str(path))
    yield conn, (lambda: get_db(str(path)))
    conn.close()


def _league(slug, name, logo=None, provider="espn"):
    return {
        "league_slug": slug,
        "provider": provider,
        "league_name": name,
        "sport": "soccer",
        "logo_url": logo,
        "team_count": 0,
    }


def _stored(conn, slug):
    row = conn.execute(
        "SELECT league_name, logo_url FROM league_cache WHERE league_slug = ?", (slug,)
    ).fetchone()
    return (row[0], row[1]) if row else None


def test_denied_roster_survives_while_other_league_is_replaced(db):
    conn, factory = db
    refresh = CacheRefresher(factory)
    team = {
        "provider": "espn",
        "league": "bad",
        "sport": "soccer",
        "provider_team_id": "1",
        "team_name": "original",
    }
    refresh._save_cache([team], [_league("bad", "Original"), _league("ok", "Old")])
    refresh._save_cache([], [{**_league("bad", None), "_denied": True}, _league("ok", "New")])
    assert _stored(conn, "bad")[0] == "Original"
    assert _stored(conn, "ok")[0] == "New"
    assert (
        conn.execute("SELECT team_name FROM team_cache WHERE league='bad'").fetchone()[0]
        == "original"
    )


def test_a_refresh_that_could_not_fetch_a_name_keeps_the_one_it_had(db):
    conn, db_factory = db
    refresher = CacheRefresher(db_factory=db_factory)
    refresher._save_cache([], [_league("col.copa", "Copa Colombia", "https://x/logo.png")])
    refresher._save_cache([], [_league("col.copa", None, None)])
    assert _stored(conn, "col.copa") == ("Copa Colombia", "https://x/logo.png")


def test_a_fetched_name_replaces_the_old_one(db):
    conn, db_factory = db
    refresher = CacheRefresher(db_factory=db_factory)
    refresher._save_cache([], [_league("col.copa", "Copa Colombia")])
    refresher._save_cache([], [_league("col.copa", "Copa BetPlay")])
    assert _stored(conn, "col.copa")[0] == "Copa BetPlay"


def test_a_league_never_seen_before_stays_nameless_in_the_table(db):
    conn, db_factory = db
    CacheRefresher(db_factory=db_factory)._save_cache([], [_league("new.league", None)])
    assert _stored(conn, "new.league") == (None, None)


def test_a_league_that_left_the_directory_is_not_resurrected(db):
    conn, db_factory = db
    refresher = CacheRefresher(db_factory=db_factory)
    refresher._save_cache([], [_league("col.copa", "Copa Colombia"), _league("gone", "Gone")])
    refresher._save_cache([], [_league("col.copa", None)])
    assert _stored(conn, "gone") is None


def test_the_same_slug_on_another_provider_is_another_league(db):
    conn, db_factory = db
    refresher = CacheRefresher(db_factory=db_factory)
    refresher._save_cache([], [_league("shared", "ESPN Name", provider="espn")])
    leagues = [_league("shared", None, provider="tsdb")]
    kept = _carry_over_league_labels(conn.cursor(), leagues)
    assert kept == (0, 0) and leagues[0]["league_name"] is None


def test_the_single_league_refresh_keeps_the_name_too(db):
    conn, db_factory = db
    refresher = CacheRefresher(db_factory=db_factory)
    refresher._save_cache([], [_league("col.copa", "Copa Colombia", "https://x/logo.png")])
    refresher._save_league_teams(
        "col.copa", "espn", "soccer", display_name=None, logo_url=None, teams=[]
    )
    assert _stored(conn, "col.copa") == ("Copa Colombia", "https://x/logo.png")


def test_the_carry_over_counts_what_it_kept(db):
    conn, db_factory = db
    CacheRefresher(db_factory=db_factory)._save_cache(
        [], [_league("a", "A", "logo-a"), _league("b", "B", None)]
    )
    leagues = [_league("a", None, None), _league("b", None, None), _league("c", None, None)]
    assert _carry_over_league_labels(conn.cursor(), leagues) == (2, 1)
    assert [league["league_name"] for league in leagues] == ["A", "B", None]


def test_the_league_list_shows_a_nameless_league_by_its_code(db):
    conn, db_factory = db
    CacheRefresher(db_factory=db_factory)._save_cache(
        [], [_league("zzz.nameless", None), _league("zzz.named", "Named League")]
    )
    leagues = TestClient(app).get("/api/v1/cache/leagues").json()["leagues"]
    by_slug = {league["slug"]: league["name"] for league in leagues}
    assert by_slug["zzz.nameless"] == "zzz.nameless"
    assert by_slug["zzz.named"] == "Named League"
    assert all(league["name"] for league in leagues)
