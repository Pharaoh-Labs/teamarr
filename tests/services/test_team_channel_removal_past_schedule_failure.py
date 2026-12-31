"""A team channel is removed when only the past-games read failed (#1407).

ESPN answers HTTP 500 for the team schedule of every rugby league, so the
schedule came back incomplete on every read and the removal rule, which
refuses to act on an unreadable schedule (#826), held a rugby team's channel
for ever. The day-by-day scoreboards were read in full each time. The provider
now says from which day its list is whole, and removal trusts it when that day
is far enough back to hold any game still inside its window.
"""

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

from teamarr.core import IncompleteEvents
from teamarr.providers.espn.provider import PAST_FALLBACK_DAYS, ESPNProvider
from teamarr.services.team_channel_manager import TeamChannelManager
from tests.services.test_team_channel_lifecycle import Game, Timing


class Sports:
    def __init__(self, schedule):
        self.schedule = schedule

    def get_team_schedule(self, team_id, league, days_ahead=14):
        return self.schedule


TEAM = {
    "id": 1,
    "active": 1,
    "provider_team_id": "25925",
    "primary_league": "urc",
    "leagues": '["urc"]',
    "team_name": "Munster",
}


def _partial(games, days_back):
    schedule = IncompleteEvents(games)
    if days_back is not None:
        schedule.complete_from = date.today() - timedelta(days=days_back)
    return schedule


def _verdict(schedule, timing=None):
    manager = TeamChannelManager.__new__(TeamChannelManager)
    manager._sports_service = Sports(schedule)
    manager._unverified_team_ids = set()
    manager._team_leagues = lambda team: {"urc"}
    manager._schedule_days_ahead = lambda conn: 30
    return manager._lifecycle_verdict(MagicMock(), TEAM, timing or Timing())


def _game(**delta):
    return Game("g1", datetime.now(UTC) + timedelta(**delta), league="urc", sport="rugby")


class TestRemovalRule:
    def test_no_game_in_the_window_removes_the_channel(self):
        wanted, note = _verdict(_partial([_game(days=9)], PAST_FALLBACK_DAYS))
        assert wanted is False
        assert "No game in the lifecycle window" in note

    def test_a_game_inside_its_window_keeps_the_channel(self):
        wanted, note = _verdict(_partial([_game(hours=-1)], PAST_FALLBACK_DAYS))
        assert wanted is True and note.startswith("Game day")

    def test_an_unreadable_schedule_still_holds(self):
        """Nothing known to be whole: the scoreboard half failed too."""
        wanted, note = _verdict(_partial([_game(days=9)], None))
        assert wanted is None and "incomplete" in note

    def test_a_list_whole_only_from_today_holds(self):
        """A game that ended last night could still be inside its window."""
        wanted, _ = _verdict(_partial([_game(days=9)], 0))
        assert wanted is None

    def test_a_long_post_event_buffer_holds(self):
        """Three days back does not cover a three-day buffer."""
        timing = Timing()
        timing.post_buffer_minutes = 3 * 24 * 60
        wanted, _ = _verdict(_partial([_game(days=9)], PAST_FALLBACK_DAYS), timing)
        assert wanted is None


def _provider(schedule_page, days):
    """An ESPN provider whose scoreboard days come from ``days`` (offset -> events)."""
    provider = ESPNProvider.__new__(ESPNProvider)
    provider._client = MagicMock()
    provider._client.get_team_schedule.return_value = schedule_page
    provider._get_sport_league_from_db = lambda league: ("rugby", "270557")
    provider._cricket_panel_format = lambda sport_league: None
    provider._cricket_series_id = lambda league: None
    asked = []

    def cached(league, day):
        asked.append((day - date.today()).days)
        return days.get((day - date.today()).days, [])

    provider._cached_events_fn = cached
    return provider, asked


def _event(event_id, team_id="25925"):
    side = SimpleNamespace(id=team_id)
    return SimpleNamespace(
        id=event_id,
        home_team=side,
        away_team=SimpleNamespace(id="other"),
        start_time=datetime.now(UTC),
    )


class TestProvider:
    def test_a_failed_past_read_scans_recent_days_and_says_so(self):
        provider, asked = _provider(None, {-1: [_event("yesterday")], 2: [_event("next")]})

        schedule = provider.get_team_schedule("25925", "urc", days_ahead=5)

        assert isinstance(schedule, IncompleteEvents)
        assert {e.id for e in schedule} == {"yesterday", "next"}
        assert schedule.complete_from == date.today() - timedelta(days=PAST_FALLBACK_DAYS)
        assert asked == list(range(-PAST_FALLBACK_DAYS, 5))

    def test_a_good_past_read_scans_from_today_as_before(self):
        provider, asked = _provider({"events": []}, {2: [_event("next")]})

        schedule = provider.get_team_schedule("25925", "urc", days_ahead=5)

        assert not isinstance(schedule, IncompleteEvents)
        assert asked == list(range(5))

    def test_a_failed_scoreboard_day_claims_nothing(self):
        provider, _ = _provider(None, {1: IncompleteEvents([_event("next")])})

        schedule = provider.get_team_schedule("25925", "urc", days_ahead=5)

        assert isinstance(schedule, IncompleteEvents)
        assert schedule.complete_from is None


def test_the_service_passes_the_day_on():
    from teamarr.services.sports_data import SportsDataService

    partial = IncompleteEvents()
    partial.complete_from = date.today() - timedelta(days=PAST_FALLBACK_DAYS)
    provider = MagicMock()
    provider.supports_league.return_value = True
    provider.get_team_schedule.return_value = partial
    service = SportsDataService(providers=[provider])

    schedule = service.get_team_schedule("25925", "urc", 5)

    assert isinstance(schedule, IncompleteEvents)
    assert schedule.complete_from == partial.complete_from
