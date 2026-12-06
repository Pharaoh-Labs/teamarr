"""Keyword channels as decimal sub-channels of their main channel (#1290).

With the event switch on, a keyword channel's number is its main channel's
number plus a decimal taken from the Exception Keywords list order, and it
takes no slot in the range. Off (the default), nothing here applies.
"""

import pytest

from teamarr.consumers.generation_pipeline.phases.channel_output import _numbers_to_push
from teamarr.database import channel_numbers as cn
from teamarr.utilities.channel_numbers import (
    format_channel_number,
    same_channel_number,
    whole_channel_number,
    wire_channel_number,
)


@pytest.fixture
def conn(db_conn):
    db_conn.execute("DELETE FROM consolidation_exception_keywords")
    db_conn.execute("UPDATE settings SET channel_range_start = 5000, channel_range_end = 5999")
    db_conn.execute("UPDATE settings SET keyword_sub_channels_event = 1")
    for order, (label, behavior) in enumerate(
        [("Spanish", "separate"), ("Blackout", "ignore"), ("4K", "consolidate")]
    ):
        db_conn.execute(
            "INSERT INTO consolidation_exception_keywords"
            " (label, match_terms, behavior, sort_order) VALUES (?, ?, ?, ?)",
            (label, label, behavior, order),
        )
    db_conn.commit()
    return db_conn


def _channel(conn, event, keyword=None, number=None, *, feed=None, when="2026-12-10 19:00:00"):
    cursor = conn.execute(
        """INSERT INTO managed_channels
           (event_id, event_provider, tvg_id, channel_name, channel_number, sport, league,
            event_date, exception_keyword, feed_team_id, dispatcharr_channel_id)
           VALUES (?, 'espn', ?, ?, ?, 'basketball', 'nba', ?, ?, ?, ?)""",
        (
            event,
            f"tvg-{event}-{keyword}-{feed}",
            f"{event} {keyword or 'main'}",
            number,
            when,
            keyword,
            feed,
            None,
        ),
    )
    conn.execute(
        "UPDATE managed_channels SET dispatcharr_channel_id = id + 900 WHERE id = ?",
        (cursor.lastrowid,),
    )
    return cursor.lastrowid


def _numbers(conn):
    return {
        row["channel_name"]: row["channel_number"]
        for row in conn.execute("SELECT channel_name, channel_number FROM managed_channels")
    }


def test_number_helpers_keep_a_decimal_exact():
    assert format_channel_number("5012.0") == "5012"
    assert format_channel_number(5012.1) == "5012.1"
    assert format_channel_number("5012.10") == "5012.1"
    assert whole_channel_number("5012.1") is None and whole_channel_number("5012.0") == 5012
    assert same_channel_number("5012", 5012.0) and not same_channel_number("5012.1", 5012)
    assert wire_channel_number("5012") == 5012 and wire_channel_number("5012.1") == 5012.1
    assert format_channel_number("abc") is None and format_channel_number(None) is None


def test_positions_follow_the_keyword_list_and_skip_keywords_that_make_no_channel(conn):
    assert cn.sub_channel_positions(conn) == {"spanish": 1, "4k": 2}
    # A disabled keyword keeps its place.
    conn.execute("UPDATE consolidation_exception_keywords SET enabled = 0 WHERE label = 'Spanish'")
    assert cn.sub_channel_positions(conn) == {"spanish": 1, "4k": 2}


def test_only_nine_keywords_get_a_decimal(conn):
    for i in range(10):
        conn.execute(
            "INSERT INTO consolidation_exception_keywords"
            " (label, match_terms, behavior, sort_order) VALUES (?, ?, 'separate', ?)",
            (f"K{i}", f"K{i}", 10 + i),
        )
    positions = cn.sub_channel_positions(conn)
    assert len(positions) == 9 and max(positions.values()) == 9
    assert "k7" not in positions  # the tenth channel-making keyword


def test_keyword_channels_take_no_slot(conn):
    _channel(conn, "A")
    _channel(conn, "A", "4K")
    _channel(conn, "A", "Spanish")
    _channel(conn, "B", when="2026-12-10 20:00:00")
    result = cn.reassign_all_channels(conn)
    assert _numbers(conn) == {
        "A main": "5000",
        "A Spanish": "5000.1",
        "A 4K": "5000.2",
        "B main": "5001",
    }
    assert result["channels_processed"] == 4
    # Settled: a second pass moves nothing.
    assert cn.reassign_all_channels(conn)["channels_moved"] == 0


def test_off_by_default_and_turning_it_off_returns_whole_numbers(conn):
    _channel(conn, "A")
    _channel(conn, "A", "Spanish")
    _channel(conn, "B", when="2026-12-10 20:00:00")
    cn.reassign_all_channels(conn)
    assert _numbers(conn)["A Spanish"] == "5000.1"
    conn.execute("UPDATE settings SET keyword_sub_channels_event = 0")
    cn.reassign_all_channels(conn)
    assert _numbers(conn) == {"A main": "5000", "A Spanish": "5001", "B main": "5002"}


def test_without_a_main_channel_the_first_keyword_channel_holds_the_whole_number(conn):
    first = _channel(conn, "A", "4K")
    _channel(conn, "A", "Spanish")
    cn.reassign_all_channels(conn)
    assert _numbers(conn) == {"A 4K": "5000", "A Spanish": "5000.1"}

    # The main feed appears: it takes the whole number, the promoted channel its decimal.
    _channel(conn, "A")
    cn.reassign_all_channels(conn)
    assert _numbers(conn) == {"A main": "5000", "A 4K": "5000.2", "A Spanish": "5000.1"}
    assert first


def test_sticky_mode_hands_the_whole_number_to_a_late_main_channel(conn):
    conn.execute("UPDATE settings SET channel_stability_mode = 'strict'")
    _channel(conn, "A", "Spanish")
    _channel(conn, "B", when="2026-12-10 20:00:00")
    cn.reassign_all_channels(conn)
    assert _numbers(conn) == {"A Spanish": "5000", "B main": "5001"}

    _channel(conn, "A")
    result = cn.reassign_all_channels(conn)
    assert _numbers(conn) == {"A main": "5000", "A Spanish": "5000.1", "B main": "5001"}
    moved = {d["channel_name"]: d["new_number"] for d in result["drift_details"]}
    assert moved == {"A main": 5000, "A Spanish": 5000.1}


def test_home_and_away_feed_channels_are_parents_not_sub_channels(conn):
    _channel(conn, "A", feed="1")
    _channel(conn, "A", feed="2")
    _channel(conn, "A", "Spanish", feed="2")
    cn.reassign_all_channels(conn)
    spanish = conn.execute(
        "SELECT channel_number FROM managed_channels WHERE exception_keyword = 'Spanish'"
    ).fetchone()[0]
    away = conn.execute(
        "SELECT channel_number FROM managed_channels"
        " WHERE feed_team_id = '2' AND exception_keyword IS NULL"
    ).fetchone()[0]
    assert spanish == f"{away}.1"
    every = [r[0] for r in conn.execute("SELECT channel_number FROM managed_channels")]
    assert sorted(every, key=float) == ["5000", "5001", "5001.1"]


def test_race_feeds_and_unlisted_keywords_keep_whole_numbers(conn):
    conn.execute(
        "INSERT INTO race_feeds (league, feed_key, kind, label, match_terms, behavior)"
        " VALUES ('nba', 'spanish', 'variant', 'Spanish', 'x', 'separate')"
    )
    _channel(conn, "A")
    _channel(conn, "A", "Spanish")  # a race feed of this league by label
    _channel(conn, "A", "Gone")  # a keyword no longer in the list
    cn.reassign_all_channels(conn)
    assert sorted(_numbers(conn).values()) == ["5000", "5001", "5002"]


def test_a_keyword_block_elsewhere_wins_over_the_decimal(conn):
    from teamarr.database import numbering_exceptions as ne

    ne.add_numbering_exception(
        conn, scope="sport", sport="basketball", start=7000, keyword="label:Spanish"
    )
    _channel(conn, "A")
    _channel(conn, "A", "Spanish")
    _channel(conn, "A", "4K")
    cn.reassign_all_channels(conn)
    assert _numbers(conn) == {"A main": "5000", "A Spanish": "7000", "A 4K": "5000.2"}


def test_a_new_keyword_channel_is_created_on_its_decimal(conn):
    _channel(conn, "A", number="5004")
    number = cn.get_next_channel_number(
        conn, "nba", sport="basketball", exception_keyword="4K", event_id="A"
    )
    assert number == "5004.2"
    # No main channel yet: a whole number, settled by the numbering pass.
    assert (
        cn.get_next_channel_number(
            conn, "nba", sport="basketball", exception_keyword="4K", event_id="B"
        )
        == 5000
    )
    conn.execute("UPDATE settings SET keyword_sub_channels_event = 0")
    assert (
        cn.get_next_channel_number(
            conn, "nba", sport="basketball", exception_keyword="4K", event_id="A"
        )
        == 5000
    )


def test_a_decimal_number_reaches_dispatcharr_as_a_decimal(conn):
    _channel(conn, "A")
    _channel(conn, "A", "Spanish")
    cn.reassign_all_channels(conn)
    placed = [ch for ch in cn.get_all_channels_sorted(conn)]
    remote = {ch["dispatcharr_channel_id"]: 5999.0 for ch in placed}
    moves = {m["channel_name"]: m["new_number"] for m in _numbers_to_push(placed, remote, [])}
    assert moves == {"A main": 5000, "A Spanish": 5000.1}
    # In place in Dispatcharr (it reports floats): nothing to send.
    remote = {ch["dispatcharr_channel_id"]: float(ch["channel_number"]) for ch in placed}
    assert _numbers_to_push(placed, remote, []) == []
