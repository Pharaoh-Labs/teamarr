"""v106 removes the Nations Championship league from existing installs (#1377)."""

import json

from teamarr.database.migrations.versioned import _migrate_v106_remove_natchamp, _run_migrations


def _seed(conn):
    conn.execute(
        "INSERT OR REPLACE INTO leagues (league_code, provider, provider_league_id, "
        "display_name, sport) VALUES ('natchamp', 'espn', 'rugby/17567', "
        "'Nations Championship', 'rugby')"
    )


def test_fresh_database_has_no_nations_championship(db_conn):
    count = db_conn.execute(
        "SELECT count(*) FROM leagues WHERE league_code = 'natchamp'"
    ).fetchone()[0]
    assert count == 0


def test_row_subscriptions_and_caches_go_other_leagues_stay(db_conn):
    conn = db_conn
    _seed(conn)
    conn.execute(
        "UPDATE sports_subscription SET leagues = ?, auto_source_leagues = ? WHERE id = 1",
        (json.dumps(["6n", "natchamp", "nfl"]), json.dumps(["natchamp"])),
    )
    conn.execute(
        "INSERT INTO event_epg_groups (name, leagues, subscription_leagues) VALUES ('Rugby', ?, ?)",
        (json.dumps(["natchamp", "urc"]), json.dumps(["natchamp"])),
    )
    conn.execute(
        "INSERT INTO team_cache (team_name, provider, provider_team_id, league, sport) "
        "VALUES ('Wales', 'espn', '4', 'natchamp', 'rugby')"
    )
    _migrate_v106_remove_natchamp(conn)

    def count(sql):
        return conn.execute(sql).fetchone()[0]

    assert count("SELECT count(*) FROM leagues WHERE league_code = 'natchamp'") == 0
    assert count("SELECT count(*) FROM leagues WHERE league_code = '6n'") == 1
    assert count("SELECT count(*) FROM team_cache WHERE league = 'natchamp'") == 0
    sub = conn.execute(
        "SELECT leagues, auto_source_leagues FROM sports_subscription WHERE id = 1"
    ).fetchone()
    assert json.loads(sub["leagues"]) == ["6n", "nfl"]
    assert json.loads(sub["auto_source_leagues"]) == []
    group = conn.execute(
        "SELECT leagues, subscription_leagues FROM event_epg_groups WHERE name = 'Rugby'"
    ).fetchone()
    assert json.loads(group["leagues"]) == ["urc"]
    assert json.loads(group["subscription_leagues"]) == []
    _migrate_v106_remove_natchamp(conn)  # idempotent


def test_versioned_upgrade_removes_the_row(db_conn):
    _seed(db_conn)
    db_conn.execute("UPDATE settings SET schema_version = 105")
    _run_migrations(db_conn)
    assert db_conn.execute("SELECT schema_version FROM settings").fetchone()[0] >= 106
    assert (
        db_conn.execute("SELECT count(*) FROM leagues WHERE league_code = 'natchamp'").fetchone()[0]
        == 0
    )
