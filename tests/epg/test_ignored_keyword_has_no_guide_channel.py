"""A stream whose keyword is Ignore gets no guide channel (#1350).

The creator skips such a stream, so no managed channel carries the keyword's
tvg-id. The guide renderer annotated it anyway and wrote a <channel> and a full
set of programmes for `teamarr-event-<id>-<keyword>`: guide data for a channel
that does not exist.
"""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from teamarr.core.types import Event, EventStatus, Team
from tests.fakes import FakeGroup


def _team(team_id: str, name: str, abbrev: str) -> Team:
    return Team(
        id=team_id,
        provider="espn",
        name=name,
        short_name=name.split()[-1],
        abbreviation=abbrev,
        league="nfl",
        sport="football",
    )


def _event() -> Event:
    return Event(
        id="401873140",
        provider="espn",
        name="Houston Texans at Philadelphia Eagles",
        short_name="HOU @ PHI",
        start_time=datetime.now(UTC) + timedelta(hours=6),
        home_team=_team("21", "Philadelphia Eagles", "PHI"),
        away_team=_team("34", "Houston Texans", "HOU"),
        status=EventStatus(state="scheduled"),
        league="nfl",
        sport="football",
    )


def _rendered(db_factory, names: list[str]) -> list[tuple[str, str | None]] | None:
    """(stream name, keyword) of each entry handed to the programme generator.

    None when the renderer returned before generating anything.
    """
    from teamarr.consumers.event_group_processor import EventGroupProcessor

    with patch("teamarr.consumers.event_group_processor.processor.create_default_service"):
        proc = EventGroupProcessor(db_factory=db_factory)
    event = _event()
    matched = [
        {"stream": {"id": 100 + i, "name": name}, "event": event} for i, name in enumerate(names)
    ]
    seen: list[list[dict]] = []

    def capture(streams, options):
        seen.append(streams)
        return [], []

    proc._epg_generator.generate_for_matched_streams = capture
    with db_factory() as conn:
        proc._generate_xmltv(matched, FakeGroup(id=1, name="src"), conn)
    if not seen:
        return None
    return [(m["stream"]["name"], m.get("_exception_keyword")) for m in seen[0]]


def _keyword(conn, label: str, behavior: str) -> None:
    conn.execute(
        "INSERT INTO consolidation_exception_keywords (label, match_terms, behavior, enabled)"
        " VALUES (?, ?, ?, 1)",
        (label, label, behavior),
    )
    conn.commit()


def test_ignore_keyword_stream_is_not_rendered(db_factory):
    with db_factory() as conn:
        conn.execute("DELETE FROM consolidation_exception_keywords")
        _keyword(conn, "French", "ignore")
        _keyword(conn, "4K", "consolidate")
    assert _rendered(
        db_factory,
        [
            "NFL 01: Texans at Eagles",
            "NFL 02: Texans at Eagles 4K",
            "NFL 03: Texans at Eagles French",
        ],
    ) == [("NFL 01: Texans at Eagles", None), ("NFL 02: Texans at Eagles 4K", "4K")]


def test_only_ignored_streams_render_nothing(db_factory):
    with db_factory() as conn:
        conn.execute("DELETE FROM consolidation_exception_keywords")
        _keyword(conn, "French", "ignore")
    assert _rendered(db_factory, ["NFL 03: Texans at Eagles French"]) is None
