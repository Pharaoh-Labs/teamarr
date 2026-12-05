"""Provider calls made by specialty stream and programme matching (#1329)."""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from teamarr.consumers.matching.classifier import classify_stream
from teamarr.consumers.matching.matcher import StreamMatcher

DAY = date(2026, 12, 4)


def _matcher(subscribed):
    service = Mock()
    service.get_events.return_value = []
    cache = Mock()
    cache.get.return_value = None
    matcher = StreamMatcher(
        service=service,
        cache=cache,
        db_factory=None,
        group_id=1,
        generation=1,
        days_ahead=2,
        user_tz=ZoneInfo("UTC"),
        search_leagues=["atp", "wta", "f1", "pfl"],
        include_leagues=subscribed,
    )
    matcher._league_sports = {"atp": "tennis", "wta": "tennis", "f1": "racing", "pfl": "mma"}
    matcher._league_event_types = {
        "atp": "event",
        "wta": "event",
        "f1": "event",
        "pfl": "event_card",
    }
    return matcher, service


def test_unsubscribed_specialty_routes_do_not_fetch():
    matcher, service = _matcher([])
    stream = classify_stream("F1: Monaco Grand Prix", league_event_type="event")
    matcher._match_racing_event(stream, 1, DAY)
    card = classify_stream("PFL 5: Main Card", league_event_type="event_card")
    matcher._match_event_card(card, 1, DAY)
    tennis = classify_stream(
        "Wimbledon: Zheng vs Norrie", league_event_type="event", event_league_sport="tennis"
    )
    matcher._match_tennis_event(tennis, 1, DAY)
    program = SimpleNamespace(start_dt=datetime(2026, 12, 4, tzinfo=UTC), description="")
    assert not matcher._program_names_tennis_tournament(program, "US Open", DAY)
    service.get_events.assert_not_called()


@pytest.mark.parametrize("offset", [-31, 3])
def test_extracted_dates_outside_configured_window_do_not_fetch(offset):
    matcher, service = _matcher(["atp", "f1"])
    for text, sport in [
        ("Wimbledon: Zheng vs Norrie", "tennis"),
        ("Wimbledon No 1 Court", "tennis"),
        ("F1: Monaco Grand Prix", "racing"),
    ]:
        stream = classify_stream(text, league_event_type="event", event_league_sport=sport)
        stream.normalized.extracted_date = DAY + timedelta(days=offset)
        matcher._route_to_outcomes(stream, 1, DAY)
    service.get_events.assert_not_called()


def test_archival_year_does_not_fetch():
    matcher, service = _matcher(["f1"])
    stream = classify_stream("2008 Belgian Grand Prix", league_event_type="event")
    matcher._match_racing_event(stream, 1, DAY)
    service.get_events.assert_not_called()


def test_tennis_epg_at_window_edge_fetches_only_subscribed_days():
    matcher, service = _matcher(["wta"])
    program = SimpleNamespace(start_dt=datetime(2026, 12, 6, tzinfo=UTC), description="")
    matcher._program_names_tennis_tournament(program, "US Open", DAY)
    assert [call.args for call in service.get_events.call_args_list] == [
        ("wta", date(2026, 12, 5)),
        ("wta", date(2026, 12, 6)),
    ]
