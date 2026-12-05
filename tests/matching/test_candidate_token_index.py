"""Candidate narrowing by inverted token index (#747, enabled by default).

The index only ever removes candidates that share no word with the stream, and
such an event cannot clear a `token_set_ratio` floor — so narrowing must not
change a single verdict. Measured against a live install: 11 sources, 1,879
streams, identical result signatures with the flag off and on, 13.76s -> 2.07s.

These tests pin the parts that make that true, and the two design choices the
measurement forced:

  * `short_name` and `abbreviation` MUST be indexed. Full names alone lost 8.98%
    of real matches (abbreviation streams like "MORG vs. ASU").
  * The index must never narrow a category the safety measurement did not cover.
"""

from datetime import UTC, datetime, time
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from teamarr.config import set_matchup_orders
from teamarr.consumers.matching.candidate_index import (
    CandidateTokenIndex,
    event_tokens,
    tokenize,
)
from teamarr.consumers.matching.classifier import classify_stream
from teamarr.consumers.matching.result import ResultCategory
from teamarr.consumers.matching.team_matcher import MatchContext
from teamarr.core.types import Event, EventStatus, Team
from tests.fakes import make_team_matcher

TODAY = datetime.now(UTC).date()


def _team(name, short, abbr, league="mlb", sport="baseball"):
    return Team(
        id=name.lower().replace(" ", "-"),
        provider="espn",
        name=name,
        short_name=short,
        abbreviation=abbr,
        league=league,
        sport=sport,
    )


def _event(home, away, eid="1", league=None):
    start = datetime.combine(TODAY, datetime.min.time(), tzinfo=UTC).replace(hour=23)
    return Event(
        id=eid,
        provider="espn",
        name=f"{away.name} at {home.name}",
        short_name=f"{away.short_name} at {home.short_name}",
        start_time=start,
        home_team=home,
        away_team=away,
        status=EventStatus(state="scheduled"),
        league=league or home.league,
        sport=home.sport,
    )


RAYS = _team("Tampa Bay Rays", "Rays", "TB")
TIGERS = _team("Detroit Tigers", "Tigers", "DET")
METS = _team("New York Mets", "Mets", "NYM")
YANKEES = _team("New York Yankees", "Yankees", "NYY")
ASU = _team("Arizona State Sun Devils", "Arizona St", "ASU", "college-football", "football")
MORGAN = _team("Morgan State Bears", "Morgan St", "MORG", "college-football", "football")


class TestTokenize:
    def test_drops_short_tokens_and_stopwords(self):
        assert tokenize("Rays vs TB at the Stadium") == {"rays", "stadium"}

    def test_empty_text_is_empty(self):
        assert tokenize("") == set()
        assert tokenize(None) == set()

    def test_normalizes_like_the_scorer_does(self):
        assert "montreal" in tokenize("Montréal Canadiens")


class TestEventTokens:
    def test_indexes_full_names(self):
        toks = event_tokens(_event(RAYS, TIGERS))
        assert {"tampa", "rays", "detroit", "tigers"} <= toks

    def test_indexes_abbreviations(self):
        """Load-bearing: full names alone lost 8.98% of real matches."""
        toks = event_tokens(_event(ASU, MORGAN))
        assert "asu" in toks
        assert "morg" in toks

    def test_indexes_short_names(self):
        assert "arizona" in event_tokens(_event(ASU, MORGAN))

    def test_indexes_two_letter_team_abbreviations(self):
        assert "tb" in event_tokens(_event(RAYS, TIGERS))


class TestIndex:
    def _candidates(self):
        return (
            ("mlb", _event(RAYS, TIGERS, "e1")),
            ("mlb", _event(METS, YANKEES, "e2")),
            ("college-football", _event(ASU, MORGAN, "e3")),
        )

    def test_narrows_to_events_sharing_a_word(self):
        cands = self._candidates()
        got = CandidateTokenIndex(cands).narrow({"rays", "tigers"}, cands)
        assert [e.id for _lg, e in got] == ["e1"]

    def test_abbreviation_stream_still_finds_its_event(self):
        cands = self._candidates()
        got = CandidateTokenIndex(cands).narrow(tokenize("MORG vs. ASU"), cands)
        assert [e.id for _lg, e in got] == ["e3"]

    def test_no_shared_word_yields_an_empty_list_not_none(self):
        """An empty list is a real answer; None means 'cannot speak'."""
        cands = self._candidates()
        assert CandidateTokenIndex(cands).narrow({"liverpool"}, cands) == []

    def test_no_tokens_defers(self):
        cands = self._candidates()
        assert CandidateTokenIndex(cands).narrow(set(), cands) is None

    def test_refuses_a_sequence_it_was_not_built_over(self):
        """Positions are meaningless against another list — must not narrow it."""
        cands = self._candidates()
        other = (cands[2],)
        assert CandidateTokenIndex(cands).narrow({"rays"}, other) is None

    def test_preserves_candidate_order(self):
        """Equal-score ranking reads sequence order, so a reshuffle can flip ties."""
        cands = self._candidates()
        got = CandidateTokenIndex(cands).narrow({"new", "york", "tampa"}, cands)
        assert [e.id for _lg, e in got] == ["e1", "e2"]


def _ctx(name, category_source=None):
    classified = classify_stream(category_source or name)
    from zoneinfo import ZoneInfo

    return MatchContext(
        stream_name=name,
        stream_id=1,
        group_id=1,
        target_date=TODAY,
        generation=1,
        user_tz=ZoneInfo("UTC"),
        classified=classified,
        team1=classified.team1,
        team2=classified.team2,
    )


class TestFlagAndScope:
    @pytest.fixture
    def matcher(self):
        return make_team_matcher()

    def _cands(self):
        return (
            ("mlb", _event(RAYS, TIGERS, "e1")),
            ("mlb", _event(METS, YANKEES, "e2")),
        )

    def test_enabled_by_default(self, matcher, monkeypatch):
        monkeypatch.delenv("TEAMARR_TOKEN_INDEX", raising=False)
        cands = self._cands()
        got = matcher._narrow_candidates(_ctx("Tampa Bay Rays vs Detroit Tigers"), cands)
        assert [e.id for _lg, e in got] == ["e1"]

    @pytest.mark.parametrize("value", ["1", "true", "yes", "on", " TRUE ", "On"])
    def test_enabled_by_the_flag(self, matcher, monkeypatch, value):
        monkeypatch.setenv("TEAMARR_TOKEN_INDEX", value)
        cands = self._cands()
        got = matcher._narrow_candidates(_ctx("Tampa Bay Rays vs Detroit Tigers"), cands)
        assert [e.id for _lg, e in got] == ["e1"]

    @pytest.mark.parametrize("value", ["0", "false", "no", "off", ""])
    def test_falsey_flag_values_stay_off(self, matcher, monkeypatch, value):
        monkeypatch.setenv("TEAMARR_TOKEN_INDEX", value)
        cands = self._cands()
        assert matcher._narrow_candidates(_ctx("Tampa Bay Rays vs Detroit Tigers"), cands) is cands

    def test_a_plain_list_is_never_narrowed(self, matcher, monkeypatch):
        """Per-stream single-league lists have no stable identity to index on."""
        monkeypatch.setenv("TEAMARR_TOKEN_INDEX", "1")
        cands = list(self._cands())
        assert matcher._narrow_candidates(_ctx("Tampa Bay Rays vs Detroit Tigers"), cands) is cands

    def test_index_is_built_once_per_candidate_tuple(self, matcher, monkeypatch):
        """Rebuilding per stream would cost more than the scan it replaces."""
        monkeypatch.setenv("TEAMARR_TOKEN_INDEX", "1")
        cands = self._cands()
        for _ in range(5):
            matcher._narrow_candidates(_ctx("Tampa Bay Rays vs Detroit Tigers"), cands)
        assert len(matcher._token_index_memo) == 1


class TestVerdictsUnchanged:
    """Narrowing must not change a match, only how fast it is reached."""

    @pytest.fixture
    def matcher(self):
        return make_team_matcher()

    def _run(self, matcher, name):
        white_sox = _team("Chicago White Sox", "White Sox", "CHW")
        royals = _team("Kansas City Royals", "Royals", "KC")
        padres = _team("San Diego Padres", "Padres", "SD")
        giants = _team("San Francisco Giants", "Giants", "SF")
        morocco = _team("Morocco", "Morocco", "MAR", "fifa.world", "soccer")
        scotland = _team("Scotland", "Scotland", "SCO", "fifa.world", "soccer")
        cands = (
            ("mlb", _event(RAYS, TIGERS, "e1")),
            ("mlb", _event(METS, YANKEES, "e2")),
            ("college-football", _event(ASU, MORGAN, "e3")),
            ("mlb", _event(royals, white_sox, "e4")),
            ("mlb", _event(royals, RAYS, "e5")),
            ("mlb", _event(giants, padres, "e6")),
            ("fifa.world", _event(scotland, morocco, "e7")),
        )
        return matcher._match_against_candidates(_ctx(name), cands)

    @pytest.mark.parametrize(
        "name",
        [
            "Tampa Bay Rays vs Detroit Tigers",
            "New York Mets vs New York Yankees",
            "CWS vs KC",
            "TBR vs KCR",
            "SDP vs SFG",
            "Marruecos vs Escocia",
            "Liverpool vs Everton",  # matches nothing either way
        ],
    )
    def test_same_verdict_with_flag_on_and_off(self, matcher, monkeypatch, name):
        monkeypatch.setenv("TEAMARR_TOKEN_INDEX", "0")
        off = self._run(matcher, name)
        monkeypatch.setenv("TEAMARR_TOKEN_INDEX", "1")
        on = self._run(matcher, name)

        assert off.category is on.category
        assert (off.event and off.event.id) == (on.event and on.event.id)
        assert off.failed_reason is on.failed_reason

    @pytest.mark.parametrize(
        ("name", "expected_id"),
        [
            ("CWS vs KC", "e4"),
            ("TBR vs KCR", "e5"),
            ("SDP vs SFG", "e6"),
            ("Marruecos vs Escocia", "e7"),
        ],
    )
    def test_alternate_codes_and_country_exonyms_match_with_index_on(
        self, matcher, monkeypatch, name, expected_id
    ):
        monkeypatch.setenv("TEAMARR_TOKEN_INDEX", "1")
        out = self._run(matcher, name)
        assert out.category is ResultCategory.MATCHED
        assert out.event.id == expected_id

    def test_a_match_is_still_found_through_the_index(self, matcher, monkeypatch):
        monkeypatch.setenv("TEAMARR_TOKEN_INDEX", "1")
        out = self._run(matcher, "Tampa Bay Rays vs Detroit Tigers")
        assert out.category is ResultCategory.MATCHED
        assert out.event.id == "e1"


class TestSimultaneousReversedFixtures:
    """Venue notation resolves split-squad fixtures only after a full tie."""

    @pytest.fixture
    def matcher(self):
        return make_team_matcher()

    @staticmethod
    def _candidates():
        leafs = _team("Toronto Maple Leafs", "Maple Leafs", "TOR", "nhl", "hockey")
        canadiens = _team("Montreal Canadiens", "Canadiens", "MTL", "nhl", "hockey")
        return (
            ("nhl", _event(leafs, canadiens, "tor-home")),
            ("nhl", _event(canadiens, leafs, "mtl-home")),
        )

    def test_at_prefers_the_away_home_candidate(self, matcher, monkeypatch):
        monkeypatch.delenv("TEAMARR_TOKEN_INDEX", raising=False)

        out = matcher._match_against_candidates(
            _ctx("Toronto Maple Leafs at Montreal Canadiens"), self._candidates()
        )

        assert out.category is ResultCategory.MATCHED
        assert out.event.id == "mtl-home"

    def test_vs_uses_auto_away_first_order_for_hockey(self, matcher, monkeypatch):
        monkeypatch.delenv("TEAMARR_TOKEN_INDEX", raising=False)

        out = matcher._match_against_candidates(
            _ctx("Toronto Maple Leafs vs Montreal Canadiens"), self._candidates()
        )

        assert out.category is ResultCategory.MATCHED
        assert out.event.id == "mtl-home"


class TestMissingSplitSquadCandidates:
    """Team schedules can contain a fixture absent from the league scoreboard."""

    @staticmethod
    def _fixtures(provider="mlbstats"):
        toronto = _team("Toronto Blue Jays", "Blue Jays", "TOR")
        baltimore = _team("Baltimore Orioles", "Orioles", "BAL")
        fixtures = (
            _event(baltimore, toronto, "401879650"),
            _event(toronto, baltimore, "401886441"),
        )
        for event in fixtures:
            event.provider = provider
        return fixtures

    @pytest.mark.parametrize("token_index", [False, True])
    @pytest.mark.parametrize(
        ("stream_name", "provider", "expected_id", "schedule_needed"),
        [
            ("Baltimore @ Toronto", "mlbstats", "401886441", True),
            ("Toronto @ Baltimore", "mlbstats", "401879650", False),
            ("Baltimore @ Toronto", "espn", "401879650", False),
        ],
    )
    def test_schedule_supplements_missing_reversed_fixture(
        self, monkeypatch, token_index, stream_name, provider, expected_id, schedule_needed
    ):
        wrong_orientation, correct_orientation = self._fixtures(provider)
        service = MagicMock()
        service.get_team_schedule.return_value = [wrong_orientation, correct_orientation]
        cache = MagicMock()
        cache.get.return_value = None
        matcher = make_team_matcher(service=service, cache=cache, include_leagues={"mlb"})

        if token_index:
            monkeypatch.setenv("TEAMARR_TOKEN_INDEX", "1")
        else:
            monkeypatch.setenv("TEAMARR_TOKEN_INDEX", "0")

        result = matcher.match_multi_league(
            classified=classify_stream(stream_name),
            enabled_leagues=["mlb"],
            target_date=TODAY,
            group_id=1,
            stream_id=1,
            generation=1,
            user_tz=ZoneInfo("UTC"),
            prefetched_events={"mlb": [wrong_orientation]},
        )

        assert result.category is ResultCategory.MATCHED
        assert result.event.id == expected_id
        if schedule_needed:
            service.get_team_schedule.assert_called_once_with(
                wrong_orientation.home_team.id, "mlb", days_ahead=3
            )
        else:
            service.get_team_schedule.assert_not_called()

    def test_time_still_disambiguates_same_orientation_doubleheaders(self, monkeypatch):
        blue_jays = _team("Toronto Blue Jays", "Blue Jays", "TOR")
        orioles = _team("Baltimore Orioles", "Orioles", "BAL")
        early = _event(orioles, blue_jays, "401923610")
        late = _event(orioles, blue_jays, "401817050")
        early.start_time = datetime.combine(TODAY, time(17, 35), tzinfo=UTC)
        late.start_time = datetime.combine(TODAY, time(22, 35), tzinfo=UTC)
        monkeypatch.delenv("TEAMARR_TOKEN_INDEX", raising=False)

        out = make_team_matcher()._match_against_candidates(
            _ctx("Toronto @ Baltimore @ 01:35 PM"),
            (("mlb", late), ("mlb", early)),
        )

        assert out.category is ResultCategory.MATCHED
        assert out.event.id == "401923610"

    def test_dateless_stream_with_time_prefers_today_over_past_closer_time(self, monkeypatch):
        """A stream with extracted_time but no extracted_date must rank today's
        game ahead of a game 20 days ago whose time-of-day was slightly closer (#1264)."""
        from datetime import timedelta

        blue_jays = _team("Toronto Blue Jays", "Blue Jays", "TOR")
        orioles = _team("Baltimore Orioles", "Orioles", "BAL")
        past = _event(orioles, blue_jays, "past-exact-time")
        today_game = _event(orioles, blue_jays, "today-5min-later")
        past.start_time = datetime.combine(TODAY - timedelta(days=20), time(19, 5), tzinfo=UTC)
        today_game.start_time = datetime.combine(TODAY, time(19, 10), tzinfo=UTC)
        monkeypatch.delenv("TEAMARR_TOKEN_INDEX", raising=False)

        out = make_team_matcher()._match_against_candidates(
            _ctx("Toronto @ Baltimore @ 07:05 PM"),
            (("mlb", past), ("mlb", today_game)),
        )

        assert out.category is ResultCategory.MATCHED
        assert out.event.id == "today-5min-later"

    @pytest.mark.parametrize("token_index", [False, True])
    def test_vs_uses_auto_matchup_order_for_missing_split_squad(self, monkeypatch, token_index):
        wrong_orientation, correct_orientation = self._fixtures()
        service = MagicMock()
        service.get_team_schedule.return_value = [wrong_orientation, correct_orientation]
        cache = MagicMock()
        cache.get.return_value = None
        matcher = make_team_matcher(service=service, cache=cache, include_leagues={"mlb"})
        set_matchup_orders("auto", {})

        if token_index:
            monkeypatch.setenv("TEAMARR_TOKEN_INDEX", "1")
        else:
            monkeypatch.setenv("TEAMARR_TOKEN_INDEX", "0")

        try:
            result = matcher.match_multi_league(
                classified=classify_stream("Baltimore Orioles vs Toronto Blue Jays"),
                enabled_leagues=["mlb"],
                target_date=TODAY,
                group_id=1,
                stream_id=1,
                generation=1,
                user_tz=ZoneInfo("UTC"),
                prefetched_events={"mlb": [wrong_orientation]},
            )
        finally:
            set_matchup_orders("auto", {})

        assert result.category is ResultCategory.MATCHED
        assert result.event.id == "401886441"

    def test_vs_respects_configured_home_first_order(self, monkeypatch):
        wrong_orientation, correct_orientation = self._fixtures()
        monkeypatch.delenv("TEAMARR_TOKEN_INDEX", raising=False)
        set_matchup_orders("home_first", {})

        try:
            out = make_team_matcher()._match_against_candidates(
                _ctx("Baltimore Orioles vs Toronto Blue Jays"),
                (("mlb", wrong_orientation), ("mlb", correct_orientation)),
            )
        finally:
            set_matchup_orders("auto", {})

        assert out.category is ResultCategory.MATCHED
        assert out.event.id == "401879650"
