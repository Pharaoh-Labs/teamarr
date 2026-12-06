"""Schema and persistence for a managed team's keyword channels (#1289)."""

import sqlite3

import pytest

from teamarr.database import managed_team_keyword_channels as kw
from teamarr.database.connection import get_connection, init_db
from teamarr.database.managed_team_channels import (
    get_managed_team_channel,
    upsert_managed_team_channel,
)


def _team(conn, name="Detroit Lions", pid="8") -> int:
    cur = conn.execute(
        "INSERT INTO teams (provider, provider_team_id, primary_league, leagues, sport, "
        "team_name, channel_id) VALUES ('espn', ?, 'nfl', '[\"nfl\"]', 'football', ?, ?)",
        (pid, name, f"team.{pid}"),
    )
    return cur.lastrowid


def test_reservation_keeps_number_and_tvg_id_while_the_channel_comes_and_goes(db_conn):
    team = _team(db_conn)
    first = kw.reserve_keyword_channel(
        db_conn,
        team_id=team,
        exception_keyword="Spanish",
        tvg_id="team.8.spanish",
        channel_number="6021",
    )
    assert not first.present

    kw.set_keyword_channel_presence(
        db_conn, first.id, dispatcharr_channel_id=901, dispatcharr_uuid="u", sync_status="in_sync"
    )
    assert kw.get_keyword_channel(db_conn, team, "Spanish").present
    assert [c.id for c in kw.list_keyword_channels(db_conn, present_only=True)] == [first.id]

    kw.set_keyword_channel_presence(
        db_conn, first.id, dispatcharr_channel_id=None, dispatcharr_uuid=None, sync_status="idle"
    )
    assert kw.list_keyword_channels(db_conn, present_only=True) == []

    # The next game asks again with whatever is free now; the reservation wins.
    again = kw.reserve_keyword_channel(
        db_conn, team_id=team, exception_keyword="spanish", tvg_id="other", channel_number="7000"
    )
    assert (again.id, again.channel_number, again.tvg_id) == (first.id, "6021", "team.8.spanish")
    assert len(kw.list_keyword_channels(db_conn, team)) == 1


def test_keyword_channels_leave_the_main_channel_table_alone(db_conn):
    team, other = _team(db_conn), _team(db_conn, "Chicago Bears", "3")
    upsert_managed_team_channel(
        db_conn,
        team_id=team,
        dispatcharr_channel_id=10,
        dispatcharr_uuid="m",
        channel_number=6020,
        sync_status="in_sync",
    )
    kw.reserve_keyword_channel(
        db_conn, team_id=team, exception_keyword="Spanish", tvg_id="a", channel_number="6020.1"
    )
    kw.reserve_keyword_channel(
        db_conn, team_id=team, exception_keyword="4K", tvg_id="b", channel_number="6020.2"
    )
    kw.reserve_keyword_channel(
        db_conn, team_id=other, exception_keyword="Spanish", tvg_id="c", channel_number="6031"
    )
    assert db_conn.execute("SELECT COUNT(*) FROM managed_team_channels").fetchone()[0] == 1
    assert get_managed_team_channel(db_conn, team).channel_number == 6020
    assert [c.exception_keyword for c in kw.list_keyword_channels(db_conn, team)] == [
        "4K",
        "Spanish",
    ]
    assert kw.delete_keyword_channels(db_conn, team) == 2
    assert len(kw.list_keyword_channels(db_conn)) == 1


def test_deleting_the_team_drops_its_reservations(db_conn):
    team = _team(db_conn)
    kw.reserve_keyword_channel(
        db_conn, team_id=team, exception_keyword="Spanish", tvg_id="a", channel_number="1"
    )
    db_conn.execute("PRAGMA foreign_keys = ON")
    db_conn.execute("DELETE FROM teams WHERE id = ?", (team,))
    assert kw.list_keyword_channels(db_conn) == []


def test_a_stream_row_defaults_to_the_main_channel(db_conn):
    cols = {r[1]: r for r in db_conn.execute("PRAGMA table_info(managed_team_channel_streams)")}
    assert "exception_keyword" in cols
    assert cols["exception_keyword"][3] == 0 and cols["exception_keyword"][4] is None


def test_an_existing_database_gains_the_table_and_column_on_startup(tmp_path):
    """Upgrade path: reconciliation adds the column, executescript the table."""
    path = tmp_path / "old.db"
    init_db(path)
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE managed_team_keyword_channels")
    conn.execute("ALTER TABLE managed_team_channel_streams DROP COLUMN exception_keyword")
    conn.commit()
    conn.close()

    init_db(path)
    conn = get_connection(path)
    try:
        assert "exception_keyword" in {
            r[1] for r in conn.execute("PRAGMA table_info(managed_team_channel_streams)")
        }
        team = _team(conn)
        kw.reserve_keyword_channel(
            conn, team_id=team, exception_keyword="Spanish", tvg_id="a", channel_number="1"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO managed_team_keyword_channels "
                "(team_id, exception_keyword, tvg_id, channel_number) "
                "VALUES (?, 'SPANISH', 'b', '2')",
                (team,),
            )
    finally:
        conn.close()
