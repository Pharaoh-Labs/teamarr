"""A school is one team to ESPN and several rows to team_cache (#1408).

Two "Ice Hockey (M)" streams in a multi-league source failed with
`fixture_not_in_league` although `mens-college-hockey` was subscribed and the
events were in the candidate pool:

    N. Michigan at Wisconsin   -> Northern Michigan Wildcats at Wisconsin Badgers
    UMASS at Arizona St.       -> Massachusetts at Arizona State

ESPN files a school under ONE team id in every sport and changes only the short
name between them: Northern Michigan is "N Michigan" in football and "Northern
Michigan" in hockey; Massachusetts is "UMass" in football and basketball and
"Massachusetts" in hockey. The identity index treated each row as a separate
team, so a stream using one sport's spelling resolved to the other sports only,
and that non-empty league set was read as exhaustive.

Two generic fixes, in the order the matcher meets them:

* The stream names its sport. A veto resting on partial readings (a short name,
  a bare school) cannot overrule that, exactly as a league hint already could
  not (#627). This alone rescues "N. Michigan", which still scores 88.9 against
  the hockey team.
* "UMass" scores 28.6 against "Massachusetts Minutemen", so the scorer also
  needs the school's hockey row under its football spelling. Rows that share a
  provider id share their surface forms, and the linked team's own name stands
  in as a canonical reading in its league, the way a user alias does (#1155).
"""

import sqlite3
from datetime import UTC, date, datetime, time
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import pytest

from teamarr.consumers.matching.classifier import classify_stream
from teamarr.consumers.matching.identity import TeamIdentityIndex
from teamarr.consumers.matching.result import FailedReason, ResultCategory
from teamarr.consumers.matching.team_matcher import MatchContext
from teamarr.core.types import Event, EventStatus, Team
from teamarr.database.team_cache import load_team_links, sibling_rows
from tests.fakes import make_team_matcher

TODAY = datetime.now(UTC).date()
HOCKEY = "mens-college-hockey"
FOOTBALL = "college-football"
BASKETBALL = "mens-college-basketball"
NMU_ID = "128"

# ESPN's rows on 2026-12-29: (name, short_name, abbrev, league, sport, id).
ESPN_ROWS = [
    ("Northern Michigan Wildcats", "N Michigan", "NMI", FOOTBALL, "football", "128"),
    ("Northern Michigan Wildcats", "Northern Michigan", "NMI", HOCKEY, "hockey", "128"),
    ("Massachusetts Minutemen", "UMass", "MASS", FOOTBALL, "football", "113"),
    ("Massachusetts Minutemen", "UMass", "MASS", BASKETBALL, "basketball", "113"),
    ("Massachusetts Minutemen", "Massachusetts", "MASS", HOCKEY, "hockey", "113"),
    ("Arizona State Sun Devils", "Arizona St", "ASU", FOOTBALL, "football", "9"),
    ("Arizona State Sun Devils", "Arizona State", "ASU", HOCKEY, "hockey", "9"),
    ("Wisconsin Badgers", "Wisconsin", "WIS", FOOTBALL, "football", "275"),
    ("Wisconsin Badgers", "Wisconsin", "WIS", HOCKEY, "hockey", "275"),
    # Another school sharing a word with the first: a link must never reach it.
    ("Michigan Wolverines", "Michigan", "MICH", FOOTBALL, "football", "130"),
    ("Michigan Wolverines", "Michigan", "MICH", HOCKEY, "hockey", "130"),
    # A cross-sport pair the gate exists to refuse, both spelled in full.
    ("Tampa Bay Lightning", "Lightning", "TB", "nhl", "hockey", "1"),
    ("Tampa Bay Rays", "Rays", "TB", "mlb", "baseball", "2"),
    ("Detroit Red Wings", "Red Wings", "DET", "nhl", "hockey", "3"),
]


def _without_hockey_nmu():
    return [r[:5] for r in ESPN_ROWS if not (r[3] == HOCKEY and r[5] == NMU_ID)]


def _factory(with_ids: bool, drop=lambda row: False):
    """A db_factory over an in-memory team_cache shaped like the real table.

    ``with_ids`` off gives the pre-#1408 test shape, with no id columns: an
    install whose rows carry no provider id must keep matching as before.
    """
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE team_cache (team_name, team_short_name, team_abbrev, league, sport"
        + (", provider, provider_team_id)" if with_ids else ")")
    )
    # The matcher also loads user aliases at construction; an empty table keeps
    # the log free of a misleading "no such table" warning.
    conn.execute("CREATE TABLE team_aliases (alias TEXT, team_name TEXT, league TEXT)")
    rows = [r for r in ESPN_ROWS if not drop(r)]
    if with_ids:
        conn.executemany(
            "INSERT INTO team_cache VALUES (?,?,?,?,?,?,?)",
            [(*r[:5], "espn", r[5]) for r in rows],
        )
    else:
        conn.executemany("INSERT INTO team_cache VALUES (?,?,?,?,?)", [r[:5] for r in rows])
    conn.commit()

    class _Factory:
        def __call__(self):
            return self

        def __enter__(self):
            return conn

        def __exit__(self, *exc):
            return False

    return _Factory()


def _links():
    """Every cached row's id. A link to a row the index never registered is
    dropped by the index itself, so this is safe to hand to any subset."""
    return [("espn", r[5], r[0], r[3], r[4]) for r in ESPN_ROWS]


def _index_without_hockey_nmu():
    """The cache before hockey had a row for Northern Michigan, built as
    ``from_db`` builds it: bare rows plus their id links."""
    return TeamIdentityIndex(_without_hockey_nmu(), (), _links())


def _linked_index():
    return TeamIdentityIndex([r[:5] for r in ESPN_ROWS], (), _links())


def _row(league, prefix):
    return next(r for r in ESPN_ROWS if r[3] == league and r[0].startswith(prefix))


def _team(row) -> Team:
    name, short, abbr, league, sport, team_id = row
    return Team(
        id=team_id,
        provider="espn",
        name=name,
        short_name=short,
        abbreviation=abbr,
        league=league,
        sport=sport,
    )


def _event(home: Team, away: Team, eid: str, start: datetime | None = None) -> Event:
    return Event(
        id=eid,
        provider="espn",
        name=f"{away.short_name} at {home.short_name}",
        short_name=f"{away.short_name} at {home.short_name}",
        start_time=start or datetime.combine(TODAY, time.min, tzinfo=UTC).replace(hour=23),
        home_team=home,
        away_team=away,
        status=EventStatus(state="scheduled"),
        league=home.league,
        sport=home.sport,
    )


NMU_HOCKEY = _team(_row(HOCKEY, "Northern Michigan"))
WIS_HOCKEY = _team(_row(HOCKEY, "Wisconsin"))
UMASS_HOCKEY = _team(_row(HOCKEY, "Massachusetts"))
ASU_HOCKEY = _team(_row(HOCKEY, "Arizona State"))
RAYS = _team(_row("mlb", "Tampa Bay Rays"))
RED_WINGS = _team(_row("nhl", "Detroit Red Wings"))

NMU_AT_WIS = _event(WIS_HOCKEY, NMU_HOCKEY, "401915717")
UMASS_AT_ASU = _event(ASU_HOCKEY, UMASS_HOCKEY, "401915718")
RAYS_WINGS = _event(RED_WINGS, RAYS, "cross-sport")

# With the sport the source wrote, and once more with the label removed: the
# second form has no sport hint to lean on and needs the link on its own.
HINTED = [
    ("Ice Hockey (M) N. Michigan at Wisconsin", NMU_AT_WIS),
    ("Ice Hockey (M) UMASS at Arizona St.", UMASS_AT_ASU),
]
UNHINTED = [
    ("N. Michigan at Wisconsin", NMU_AT_WIS),
    ("UMASS at Arizona St.", UMASS_AT_ASU),
]


def _ctx(stream_name: str, target_date=TODAY) -> MatchContext:
    classified = classify_stream(stream_name)
    return MatchContext(
        stream_name=stream_name,
        stream_id=1,
        group_id=1,
        target_date=target_date,
        generation=1,
        user_tz=ZoneInfo("UTC"),
        classified=classified,
        team1=classified.team1,
        team2=classified.team2,
    )


def _match(stream_name: str, events: list[Event], db_factory, target_date=TODAY):
    matcher = make_team_matcher(db_factory=db_factory)
    candidates = [(event.league, event) for event in events]
    return matcher._match_against_multi_league_events(_ctx(stream_name, target_date), candidates)


def _assert_the_streams_split_before_the_fix():
    """The premise of #1408, so no test here can pass by the premise moving."""
    index = TeamIdentityIndex([r[:5] for r in ESPN_ROWS])
    assert index.fixture_leagues("N. Michigan", "Wisconsin") == {FOOTBALL}
    assert HOCKEY not in index.fixture_leagues("UMASS", "Arizona St.")


class TestTheIndexLinksRowsByProviderId:
    def test_a_short_name_reaches_the_schools_team_in_every_sport(self):
        index = _linked_index()
        assert HOCKEY in index.fixture_leagues("N. Michigan", "Wisconsin")
        assert HOCKEY in index.fixture_leagues("UMASS", "Arizona St.")

    def test_without_links_the_hockey_league_is_left_out(self):
        _assert_the_streams_split_before_the_fix()

    def test_shared_readings_are_partial_never_exact(self):
        index = _linked_index()
        assert index.resolve("N. Michigan").exact is False
        assert index.resolved_exactly("N. Michigan", "Wisconsin") is False
        assert index.resolved_exactly("Tampa Bay Lightning", "Tampa Bay Rays") is True

    def test_the_linked_name_is_the_schools_own_name_in_that_league(self):
        index = _linked_index()
        assert index.linked_name("umass", HOCKEY) == "Massachusetts Minutemen"
        assert index.linked_name("n michigan", HOCKEY) == "Northern Michigan Wildcats"

    def test_a_link_never_reaches_another_school_or_league(self):
        index = _linked_index()
        assert index.linked_name("umass", "nhl") is None
        assert index.linked_name("umass", FOOTBALL) == "Massachusetts Minutemen"
        umass = {identity.name for identity in index.resolve("UMass").identities}
        assert "Michigan Wolverines" not in umass

    def test_an_exact_cross_sport_pair_is_still_contradicted(self):
        assert _linked_index().fixture_leagues("Tampa Bay Lightning", "Tampa Bay Rays") == set()


class TestASportHintOutranksAPartialVeto:
    """The hatch needs no id at all: a table without id columns still keeps
    "N. Michigan", which scores 88.9 against its hockey team."""

    def test_the_stream_names_its_sport_and_is_not_vetoed(self):
        stream_name, event = HINTED[0]
        result = _match(stream_name, [event], _factory(with_ids=False))
        assert result.category is ResultCategory.MATCHED
        assert result.event.id == event.id

    def test_umass_still_fails_without_the_link_but_no_longer_at_the_gate(self):
        stream_name, event = HINTED[1]
        result = _match(stream_name, [event], _factory(with_ids=False))
        assert result.category is not ResultCategory.MATCHED
        assert result.failed_reason is not FailedReason.FIXTURE_NOT_IN_LEAGUE

    @pytest.mark.parametrize("stream_name", [name for name, _ in UNHINTED])
    def test_only_a_declared_sport_opens_the_gate(self, stream_name):
        matcher = make_team_matcher(db_factory=_factory(with_ids=False))
        events = [(NMU_AT_WIS.league, NMU_AT_WIS)]
        gate = matcher._fixture_leagues(_ctx(stream_name))
        assert gate is not None
        assert matcher._sport_opened_leagues(_ctx(stream_name), gate, events) == set()
        hinted = _ctx(f"Ice Hockey: {stream_name}")
        assert matcher._sport_opened_leagues(hinted, gate, events) == {HOCKEY}

    def test_full_names_keep_their_veto_whatever_the_sport_label(self):
        """The hatch rests on the readings being partial. "Tampa Bay Rays" and
        "Detroit Red Wings" are full names, and no label makes them a fixture."""
        matcher = make_team_matcher(db_factory=_factory(True))
        ctx = _ctx("Ice Hockey: Tampa Bay Rays at Detroit Red Wings")
        gate = matcher._fixture_leagues(ctx)
        assert gate == set()
        events = [(RAYS_WINGS.league, RAYS_WINGS)]
        assert matcher._sport_opened_leagues(ctx, gate, events) == set()

    def test_nothing_is_opened_when_the_gate_had_nothing_to_say(self):
        matcher = make_team_matcher(db_factory=_factory(True))
        ctx = _ctx("Ice Hockey: N. Michigan at Wisconsin")
        events = [(NMU_AT_WIS.league, NMU_AT_WIS)]
        assert matcher._sport_opened_leagues(ctx, None, events) == set()

    def test_the_gate_is_closed_again_when_no_sport_is_declared(self):
        stream_name, event = UNHINTED[1]
        result = _match(stream_name, [event], _factory(with_ids=False))
        assert result.failed_reason is FailedReason.FIXTURE_NOT_IN_LEAGUE


class TestTheLinkedNameCarriesTheScorer:
    @pytest.mark.parametrize("stream_name, event", HINTED + UNHINTED)
    def test_both_reported_streams_match_their_hockey_event(self, stream_name, event):
        result = _match(stream_name, [event], _factory(True))
        assert result.category is ResultCategory.MATCHED
        assert result.event.id == event.id

    @pytest.mark.parametrize(
        "stream_name, event, start",
        [
            (
                "BIG10+ 11: Ice Hockey (M) N. Michigan at Wisconsin Tue @ Dec 29 08:30PM ET",
                NMU_AT_WIS,
                datetime(2026, 12, 30, 1, 30, tzinfo=UTC),
            ),
            (
                "BIG10+ 03: Ice Hockey (M) UMASS at Arizona St. Tue @ Dec 29 05:00PM ET",
                UMASS_AT_ASU,
                datetime(2026, 12, 29, 22, 0, tzinfo=UTC),
            ),
        ],
    )
    def test_the_dated_stream_names_from_the_report(self, stream_name, event, start):
        event.start_time = start
        result = _match(stream_name, [event], _factory(True), target_date=date(2026, 12, 29))
        assert result.category is ResultCategory.MATCHED
        assert result.event.id == event.id

    def test_a_link_does_not_open_another_schools_game(self):
        asu_at_wis = _event(WIS_HOCKEY, ASU_HOCKEY, "asu-at-wis")
        result = _match("UMASS at Wisconsin", [asu_at_wis], _factory(True))
        assert result.category is not ResultCategory.MATCHED


class TestTheScheduleCanSupplyTheLink:
    """A hockey program with a game and no team_cache row yet (#912)."""

    @pytest.fixture(autouse=True)
    def _no_team_is_news_left_over_from_an_earlier_test(self):
        from teamarr.consumers.matching import team_matcher as team_matcher_module

        team_matcher_module._taught_teams.clear()
        yield
        team_matcher_module._taught_teams.clear()

    TAUGHT_NMU = (
        "Northern Michigan Wildcats",
        "Northern Michigan",
        "NMI",
        "Northern Michigan",
        HOCKEY,
        "hockey",
        "espn",
        NMU_ID,
    )

    def test_a_taught_team_answers_to_its_siblings_spelling(self):
        index = _index_without_hockey_nmu()
        assert HOCKEY not in index.fixture_leagues("N. Michigan", "Wisconsin")
        assert index.learn([self.TAUGHT_NMU]) == [self.TAUGHT_NMU]
        assert HOCKEY in index.fixture_leagues("N. Michigan", "Wisconsin")
        assert index.linked_name("n michigan", HOCKEY) == "Northern Michigan Wildcats"

    def test_teaching_the_same_team_again_changes_nothing(self):
        index = _index_without_hockey_nmu()
        index.learn([self.TAUGHT_NMU])
        assert index.learn([self.TAUGHT_NMU]) == []

    def test_a_taught_team_without_a_provider_id_is_taught_as_before(self):
        index = _index_without_hockey_nmu()
        taught = self.TAUGHT_NMU[:6]
        assert index.learn([taught]) == [taught]
        assert index.linked_name("n michigan", HOCKEY) is None

    def test_sibling_surfaces_are_what_a_stream_writes_in_the_other_sport(self):
        surfaces = _linked_index().sibling_surfaces("Massachusetts Minutemen", HOCKEY, "hockey")
        assert "umass" in surfaces

    def test_a_team_that_completes_a_link_is_news(self):
        """Both rows cached, but only football's id was known. Teaching the
        hockey row's id joins them, and that is what flips verdicts."""
        football_only = [("espn", r[5], r[0], r[3], r[4]) for r in ESPN_ROWS if r[4] != "hockey"]
        index = TeamIdentityIndex([r[:5] for r in ESPN_ROWS], (), football_only)
        assert HOCKEY not in index.fixture_leagues("N. Michigan", "Wisconsin")
        assert index.learn([self.TAUGHT_NMU]) == [self.TAUGHT_NMU]
        assert HOCKEY in index.fixture_leagues("N. Michigan", "Wisconsin")

    def test_an_id_nobody_else_shares_is_not_news(self):
        """A key with no sibling under it changes no reading, so it must not be
        reported as a lesson: a lesson clears cached verdicts (#1153)."""
        index = TeamIdentityIndex([r[:5] for r in ESPN_ROWS])
        rays = ("Tampa Bay Rays", "Rays", "TB", None, "mlb", "baseball", "espn", "2")
        assert index.learn([rays]) == []

    def test_a_taught_team_with_no_sibling_clears_no_cached_failure(self):
        cache = MagicMock()
        db_factory = _factory(with_ids=False)  # cached rows carry no ids
        matcher = make_team_matcher(cache=cache, db_factory=db_factory)
        matcher.learn_events([NMU_AT_WIS])
        cache.clear_failed_naming.assert_not_called()

    def test_a_new_link_clears_the_failures_naming_the_other_sport(self):
        db_factory = _factory(True, drop=lambda row: row[3] == HOCKEY and row[5] == NMU_ID)
        cache = MagicMock()
        matcher = make_team_matcher(cache=cache, db_factory=db_factory)
        matcher.learn_events([NMU_AT_WIS])
        cache.clear_failed_naming.assert_called_once()
        phrases, _codes = cache.clear_failed_naming.call_args.args
        assert "n michigan" in phrases


class TestTheCacheReaders:
    def test_links_load_from_the_real_table_shape(self):
        with _factory(True)() as conn:
            links = load_team_links(conn)
        assert ("espn", "113", "Massachusetts Minutemen", HOCKEY, "hockey") in links
        assert len(links) == len(ESPN_ROWS)

    def test_a_table_without_id_columns_contributes_no_links(self):
        with _factory(False)() as conn:
            assert load_team_links(conn) == []

    def test_the_index_built_from_db_carries_the_links(self):
        with _factory(True)() as conn:
            index = TeamIdentityIndex.from_db(conn)
        assert HOCKEY in index.fixture_leagues("UMASS", "Arizona St.")

    def test_siblings_of_an_added_row_exclude_the_row_itself(self):
        added = [("Northern Michigan Wildcats", "Northern Michigan", "NMI", HOCKEY, "hockey")]
        assert sibling_rows(_factory(True), added) == {
            ("Northern Michigan Wildcats", "N Michigan", "NMI", FOOTBALL, "football")
        }

    def test_an_added_row_with_no_sibling_adds_nothing(self):
        added = [("Tampa Bay Rays", "Rays", "TB", "mlb", "baseball")]
        assert sibling_rows(_factory(True), added) == set()
