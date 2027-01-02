"""Youth games stay off senior fixtures, and a dotted date is a date (#1313).

Two faults, found together on one stream. ``flohockey: Oak. Rangers U12 vs
Canadiens U12 (Home) (11.28 10:30 AM ET)`` matched Canadiens at Rangers from
eleven days earlier: "11.28" was not read as a date, so nothing compared it
with the game's day, and "U12" was stripped from each side as a digit token,
so the youth sides scored as the NHL clubs.

Measured on a week of one install's matches: 763 stream/event pairs carried
the dotted date, 741 on the stated day and 20 two or more days off, all wrong;
102 pairs named an age group their event did not, most of them UEFA Youth
League U19 games on the same day's Champions League ties.
"""

from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from teamarr.consumers.matching.classifier import classify_stream
from teamarr.consumers.matching.normalizer import extract_and_mask_datetime
from teamarr.consumers.matching.result import FailedReason
from teamarr.consumers.matching.team_matcher import _age_groups, _event_age_groups
from teamarr.core.types import Event, EventStatus, Team
from tests.fakes import make_team_matcher

TODAY = datetime.now(UTC).date()
ET = ZoneInfo("America/New_York")


def _team(name, short, abbr, league="nhl", sport="hockey"):
    return Team(
        id=abbr.lower(),
        provider="espn",
        name=name,
        short_name=short,
        abbreviation=abbr,
        league=league,
        sport=sport,
    )


def _event(eid, home, away, start, league="nhl", sport="hockey", name=None):
    return Event(
        id=eid,
        provider="espn",
        name=name or f"{away.name} at {home.name}",
        short_name=f"{away.abbreviation} @ {home.abbreviation}",
        start_time=start,
        home_team=home,
        away_team=away,
        status=EventStatus(state="scheduled"),
        league=league,
        sport=sport,
    )


def _match(stream_name, events, league="nhl", day_first_dates=False):
    cache = MagicMock()
    cache.get.return_value = None
    cache.is_failed_cached.return_value = None
    service = MagicMock()
    service.get_team_schedule.return_value = []
    matcher = make_team_matcher(service=service, cache=cache, include_leagues={league})
    return matcher.match_multi_league(
        classified=classify_stream(stream_name, day_first_dates=day_first_dates),
        enabled_leagues=[league],
        target_date=TODAY,
        group_id=1,
        stream_id=1,
        generation=1,
        user_tz=ZoneInfo("UTC"),
        prefetched_events={league: events},
        stream_tz=None,
    )


def _at(day, hour=23):
    return datetime.combine(day, time(hour), tzinfo=UTC)


CANADIENS = _team("Montreal Canadiens", "Canadiens", "MTL")
KNIGHTS = _team("Vegas Golden Knights", "Golden Knights", "VGK")
RANGERS = _team("New York Rangers", "Rangers", "NYR")
STAMP = f"{TODAY:%m.%d}"


# ---------------------------------------------------------------------------
# The dotted date
# ---------------------------------------------------------------------------


class TestDottedDate:
    @pytest.mark.parametrize(
        "name,expected_time,expected_tz",
        [
            ("FLO HOOPS 007: flohoops: Vermont vs Colgate (11.28 01:00 PM ET)", time(13, 0), ET),
            (
                "NCAAF 008: LOUISIANA TECH AT GEORGIA SOUTHERN | 11.28 12:00PM | ESPNU",
                time(12),
                None,
            ),
            ("NCAAB 110: STANFORD @ COLORADO (M) | 11.28 11:59 PM | CBSSN", time(23, 59), None),
            ("PEACOCK SPORTS 005: Performance View: MU v. BRE (11.28 9:50 AM ET)", time(9, 50), ET),
            ("Team A vs Team B (11.28 /4PM PT)", time(16), ZoneInfo("America/Los_Angeles")),
            ("Team A vs Team B 11.28 19:30", time(19, 30), None),
        ],
    )
    def test_a_dotted_pair_before_a_time_is_the_date(self, name, expected_time, expected_tz):
        _, found_date, found_time, found_tz = extract_and_mask_datetime(name)
        assert found_date is not None and (found_date.month, found_date.day) == (11, 28)
        assert found_time == expected_time
        assert found_tz == (expected_tz.key if expected_tz else None)

    @pytest.mark.parametrize(
        "name",
        [
            "TNT Sports 1 FHD 5.1 8:00 PM Arsenal v Chelsea",  # audio layout
            "2.1 7:00 PM WJBK Lions vs Bears",  # over-the-air channel
            "TOLEDO vs AKRON | 9.12 | ESPN+",  # no time after it
            "Sky 13.45 2:00 PM Leeds v Hull",  # not a month
            "Team A vs Team B 11.45 2:00 PM",  # not a day
            "Radio 104.3 7:00 PM Bears vs Lions",  # part of a longer number
        ],
    )
    def test_other_dotted_numbers_are_not_dates(self, name):
        assert extract_and_mask_datetime(name)[1] is None

    def test_the_date_is_masked_out_of_the_team_names(self):
        classified = classify_stream(
            "FLO HOOPS 007: flohoops: Vermont vs Colgate (11.28 01:00 PM ET)"
        )
        assert classified.normalized.extracted_date == date(
            classified.normalized.extracted_date.year, 11, 28
        )
        assert "11.28" not in (classified.team2 or "")

    def test_a_slash_date_elsewhere_in_the_name_does_not_win(self):
        _, found_date, _, _ = extract_and_mask_datetime(
            "Game 1/2: Team A vs Team B (11.28 7:00 PM ET)"
        )
        assert (found_date.month, found_date.day) == (11, 28)

    def test_a_game_days_from_the_stated_date_is_refused(self):
        """The reported case without the age marker: only the old game is listed."""
        old = _event("old", RANGERS, CANADIENS, _at(TODAY - timedelta(days=11)))
        result = _match(f"NHL 04: Canadiens vs Rangers ({STAMP} 07:00 PM ET)", [old])
        assert not result.is_matched
        assert result.failed_reason is FailedReason.DATE_MISMATCH

    def test_the_game_on_the_stated_date_matches(self):
        old = _event("old", RANGERS, CANADIENS, _at(TODAY - timedelta(days=11)))
        tonight = _event("tonight", RANGERS, CANADIENS, _at(TODAY))
        result = _match(f"NHL 04: Canadiens vs Rangers ({STAMP} 07:00 PM ET)", [old, tonight])
        assert result.is_matched and result.event.id == "tonight"


# ---------------------------------------------------------------------------
# Age groups
# ---------------------------------------------------------------------------


class TestAgeGroups:
    @pytest.mark.parametrize(
        "text,expected",
        [
            ("Canadiens U10 vs Knights U10", {10}),
            ("Arsenal U19 vs. Dortmund U19", {19}),
            ("England U-21 v Germany U21", {21}),
            ("FIFA Under-20 World Cup", {20}),
            ("Under 17 final", {17}),
            ("u16 showcase", {16}),
            ("U2 live at the Sphere", set()),
            ("ESPNU 12: Duke vs UNC", set()),
            ("ESPN U 12: Duke vs UNC", set()),
            ("Montreal Canadiens at Vegas Golden Knights", set()),
            ("Group U30 masters", set()),
            (None, set()),
        ],
    )
    def test_reading_an_age_group(self, text, expected):
        assert _age_groups(text) == expected

    def test_an_event_carries_one_in_its_teams_its_name_or_its_league(self):
        u21 = _team("England U21", "England", "ENG", league="uefa.euro_u21", sport="soccer")
        ger = _team("Germany U21", "Germany", "GER", league="uefa.euro_u21", sport="soccer")
        assert _event_age_groups("uefa.euro_u21", _event("e", u21, ger, _at(TODAY))) == {21}
        usa = _team("United States", "USA", "USA", league="fifa.world.u20", sport="soccer")
        ita = _team("Italy", "Italy", "ITA", league="fifa.world.u20", sport="soccer")
        plain = _event("e", usa, ita, _at(TODAY), league="fifa.world.u20", sport="soccer")
        assert _event_age_groups("fifa.world.u20", plain) == {20}
        assert _event_age_groups("nhl", _event("e", KNIGHTS, CANADIENS, _at(TODAY))) == set()

    def test_a_league_that_is_one_age_group_without_saying_so(self):
        """World Juniors (#1397): TSN's teams are "Sweden" and "Finland", the code has no age."""
        sweden = _team("Sweden", "Sweden", "SWE", league="iihf_juniors")
        finland = _team("Finland", "Finland", "FIN", league="iihf_juniors")
        game = _event("wj", sweden, finland, _at(TODAY), league="iihf_juniors")
        assert _event_age_groups("iihf_juniors", game) == {20}
        # A senior league with the same bare country names gains nothing.
        senior = _event("e", sweden, finland, _at(TODAY))
        assert _event_age_groups("nhl", senior) == set()

    def test_a_junior_league_with_an_age_range_is_not_one_age_group(self):
        london = _team("London Knights", "Knights", "LDN", league="ohl")
        game = _event("ohl", london, london, _at(TODAY), league="ohl")
        assert _event_age_groups("ohl", game) == set()


class TestWorldJuniorsStreams:
    """The U20 gate refused every game of a tournament that is entirely U20 (#1397)."""

    SWEDEN = _team("Sweden", "Sweden", "SWE", league="iihf_juniors")
    FINLAND = _team("Finland", "Finland", "FIN", league="iihf_juniors")

    def _game(self, eid, home, away):
        return _event(eid, home, away, _at(TODAY, 19), league="iihf_juniors")

    def test_a_u20_stream_reaches_its_game(self):
        """The reporter's stream, written with a separator the classifier knows.

        The source writes day/month, so it is read with that source setting (#1429).
        Read month-first, the date is another day on every day up to the 12th
        that differs from the month number, and the date gate refuses the game.
        """
        game = self._game("se-fi", self.SWEDEN, self.FINLAND)
        result = _match(
            f"FI|MAX 4 - Sweden vs Finland U20 Men | Group Stage · 09:00 PM CET {TODAY:%d/%m}",
            [game],
            league="iihf_juniors",
            day_first_dates=True,
        )
        assert result.is_matched and result.event.id == "se-fi"

    def test_a_u20_stream_with_both_sides_marked(self):
        game = self._game("se-fi", self.SWEDEN, self.FINLAND)
        result = _match("World Juniors: Sweden U20 v Finland U20", [game], league="iihf_juniors")
        assert result.is_matched and result.event.id == "se-fi"

    def test_another_game_that_day_is_not_taken(self):
        """The gate only opens the age; the teams still pick the game."""
        result = _match(
            "Czech Republic vs Norway U20 Men (World Juniors)",
            [self._game("se-fi", self.SWEDEN, self.FINLAND)],
            league="iihf_juniors",
        )
        assert not result.is_matched

    def test_another_age_group_is_still_refused(self):
        game = self._game("se-fi", self.SWEDEN, self.FINLAND)
        assert not _match("Sweden U18 v Finland U18", [game], league="iihf_juniors").is_matched

    def test_a_stream_without_an_age_group_is_unchanged(self):
        canada = _team("Canada", "Canada", "CAN", league="iihf_juniors")
        game = self._game("ca-ch", canada, self.SWEDEN)
        assert _match("Canada vs Sweden", [game], league="iihf_juniors").is_matched


class TestYouthStreamsStayOffSeniorGames:
    def test_the_same_day_nhl_game_is_refused(self):
        """Canadiens U10 vs Knights U10 was on the NHL channel: same day, same nicknames."""
        nhl = _event("nhl", KNIGHTS, CANADIENS, _at(TODAY))
        result = _match(
            f"FLO HOCKEY 048: flohockey: Canadiens U10 vs Knights U10 (Home) ({STAMP} 12:35 PM ET)",
            [nhl],
        )
        assert not result.is_matched

    def test_the_senior_stream_still_matches_it(self):
        nhl = _event("nhl", KNIGHTS, CANADIENS, _at(TODAY))
        result = _match(f"NHL 03: Canadiens vs Golden Knights ({STAMP} 04:00 PM ET)", [nhl])
        assert result.is_matched and result.event.id == "nhl"

    def test_a_youth_league_game_is_not_the_champions_league_tie(self):
        arsenal = _team("Arsenal", "Arsenal", "ARS", league="uefa.champions", sport="soccer")
        dortmund = _team("Borussia Dortmund", "Dortmund", "DOR", "uefa.champions", "soccer")
        tie = _event("ucl", arsenal, dortmund, _at(TODAY, 20), "uefa.champions", "soccer")
        # Same clubs, same day: the names alone match, so the gate is what refuses.
        assert _match("Arsenal vs Dortmund", [tie], league="uefa.champions").is_matched
        assert not _match("Arsenal U19 vs Dortmund U19", [tie], league="uefa.champions").is_matched

    def test_a_youth_stream_reaches_its_own_youth_event(self):
        england = _team("England U21", "England", "ENG", "uefa.euro_u21", "soccer")
        germany = _team("Germany U21", "Germany", "GER", "uefa.euro_u21", "soccer")
        game = _event("u21", england, germany, _at(TODAY, 19), "uefa.euro_u21", "soccer")
        result = _match("Euro U21: Germany U21 v England U21", [game], league="uefa.euro_u21")
        assert result.is_matched and result.event.id == "u21"

    def test_a_youth_competition_whose_teams_carry_no_marker_still_matches(self):
        spain = _team("Spain", "Spain", "ESP", "fifa.world.u20", "soccer")
        italy = _team("Italy", "Italy", "ITA", "fifa.world.u20", "soccer")
        game = _event("u20", spain, italy, _at(TODAY, 19), "fifa.world.u20", "soccer")
        result = _match("Italy U20 v Spain U20", [game], league="fifa.world.u20")
        assert result.is_matched and result.event.id == "u20"

    def test_a_different_age_group_is_a_different_team(self):
        england = _team("England U21", "England", "ENG", "uefa.euro_u21", "soccer")
        germany = _team("Germany U21", "Germany", "GER", "uefa.euro_u21", "soccer")
        game = _event("u21", england, germany, _at(TODAY, 19), "uefa.euro_u21", "soccer")
        result = _match("Germany U19 v England U19", [game], league="uefa.euro_u21")
        assert not result.is_matched

    def test_a_stream_that_drops_the_marker_is_never_gated(self):
        """Veto-only: only a stream that names an age group can be refused for it."""
        england = _team("England U21", "England", "ENG", "uefa.euro_u21", "soccer")
        germany = _team("Germany U21", "Germany", "GER", "uefa.euro_u21", "soccer")
        game = _event("u21", england, germany, _at(TODAY, 19), "uefa.euro_u21", "soccer")
        result = _match("Germany v England", [game], league="uefa.euro_u21")
        assert result.is_matched
