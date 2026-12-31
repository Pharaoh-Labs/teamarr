"""A pinned block limited to playoff games (#1412).

College football's postseason is every bowl game; the College Football
Playoff is 11 of them. ESPN marks those with a tournament id, which travels
from the event to the channel row, and a block whose season is "playoff"
takes only them.
"""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from teamarr.consumers.lifecycle.service import ChannelLifecycleService
from teamarr.database import channel_numbers as cn
from teamarr.database import numbering_exceptions as ne
from teamarr.database.channels import create_managed_channel, get_managed_channel
from teamarr.database.groups import create_group
from teamarr.providers.espn.provider import ESPNProvider
from teamarr.utilities.playoffs import PLAYOFF_SEASON, block_season, event_block_season
from tests.fakes import FakeManagedChannel, FakeTeam, make_event

DEFAULT = ne.Lane(id=None, start=1600)
FIXTURE = (
    Path(__file__).parents[1] / "providers/fixtures/espn_college_football_postseason_2026.json"
)
CFP = "98"


def _pin(conn, **kw):
    kw.setdefault("scope", "league")
    kw.setdefault("league_code", "college-football")
    kw.setdefault("sport", "football")
    block = ne.add_numbering_exception(conn, **kw)
    assert block is not None
    return block


def _resolver(conn):
    return ne.LaneResolver.load(conn, DEFAULT)


class TestWhichGamesArePlayoffGames:
    @pytest.mark.parametrize(
        ("season", "league", "tournament", "expected"),
        [
            ("postseason", "college-football", "98", PLAYOFF_SEASON),
            ("postseason", "college-football", None, "postseason"),  # an ordinary bowl
            ("postseason", "college-football", "7", "postseason"),  # another tournament
            ("postseason", "mens-college-basketball", "22", PLAYOFF_SEASON),
            ("postseason", "mens-college-basketball", "161", "postseason"),  # the Crown
            ("postseason", "nba", None, PLAYOFF_SEASON),  # no wider postseason
            ("regular", "college-football", "98", "regular"),
            ("regular", "mens-college-basketball", "27", "regular"),  # conference tournament
            (None, "college-football", "98", None),
        ],
    )
    def test_block_season(self, season, league, tournament, expected):
        assert block_season(season, league, tournament) == expected

    def test_espn_marks_playoff_games_and_not_other_bowls(self):
        """Live scoreboard shapes: the first round is typed as a standard game,
        so the tournament id is the only marker all rounds share."""
        events = json.loads(FIXTURE.read_text())["events"]
        provider = ESPNProvider(client=object())
        parsed = {k: provider._parse_event(v, "college-football") for k, v in events.items()}

        assert parsed["cfp_quarterfinal"].tournament_id == CFP
        assert parsed["cfp_first_round"].tournament_id == CFP
        assert parsed["bowl"].tournament_id is None
        assert {e.season_type for e in parsed.values()} == {"postseason"}
        assert event_block_season(parsed["cfp_first_round"]) == PLAYOFF_SEASON
        assert event_block_season(parsed["bowl"]) == "postseason"


class TestCondition:
    def test_playoff_block_takes_playoff_games_only(self, db_conn):
        _pin(db_conn, start=900, season_type="playoff")
        r = _resolver(db_conn)
        assert r.resolve("football", "college-football", season_type="playoff").start == 900
        assert r.resolve("football", "college-football", season_type="postseason") is DEFAULT
        assert r.resolve("football", "college-football", season_type="regular") is DEFAULT
        assert r.resolve("football", "college-football", season_type=None) is DEFAULT

    def test_postseason_block_still_takes_playoff_games(self, db_conn):
        _pin(db_conn, start=900, season_type="postseason")
        r = _resolver(db_conn)
        assert r.resolve("football", "college-football", season_type="playoff").start == 900
        assert r.resolve("football", "college-football", season_type="postseason").start == 900

    def test_playoff_block_outranks_a_postseason_block(self, db_conn):
        _pin(db_conn, start=950, season_type="postseason")
        _pin(db_conn, start=900, season_type="playoff")
        _pin(db_conn, start=1700)
        r = _resolver(db_conn)
        assert r.resolve("football", "college-football", season_type="playoff").start == 900
        assert r.resolve("football", "college-football", season_type="postseason").start == 950
        assert r.resolve("football", "college-football", season_type="regular").start == 1700

    def test_storage_round_trip_and_label(self, db_conn):
        from teamarr.api.routes.numbering_exceptions import _member_label

        block = _pin(db_conn, start=900, label="Priority", season_type="Playoff")
        assert block.season_type == "playoff"
        assert _member_label(db_conn, block).endswith("(postseason, CFP only)")
        nba = _pin(db_conn, start=950, league_code="nba", sport="basketball", season_type="playoff")
        assert _member_label(db_conn, nba).endswith("(postseason, Playoffs only)")

    def test_the_form_is_told_where_postseason_has_two_choices(self):
        from teamarr.api.routes.numbering_exceptions import postseason_choice_names
        from teamarr.utilities.playoffs import PLAYOFF_TOURNAMENTS

        choices = postseason_choice_names()
        assert choices["leagues"]["college-football"] == {
            "all": "All bowl games",
            "playoff": "CFP only",
        }
        assert choices["leagues"]["mens-college-basketball"]["playoff"] == "March Madness only"
        # Offered exactly where the rule tells the two apart.
        assert set(choices["leagues"]) == set(PLAYOFF_TOURNAMENTS)
        assert set(choices["sports"]) == {"football", "basketball"}


class TestNumbering:
    def _channel(self, conn, group_id, event_id, tournament_id):
        return create_managed_channel(
            conn=conn,
            event_epg_group_id=group_id,
            event_id=event_id,
            event_provider="espn",
            tvg_id=f"tvg-{event_id}",
            channel_name=f"Bowl {event_id}",
            sport="football",
            league="college-football",
            home_team="A",
            away_team="B",
            event_date="2026-12-31T00:30:00+00:00",
            season_type="postseason",
            tournament_id=tournament_id,
        )

    def test_relayout_reads_the_stored_tournament(self, db_conn):
        _pin(db_conn, start=900, season_type="playoff")
        group = create_group(db_conn, name="NCAAF", leagues=["college-football"])
        playoff = self._channel(db_conn, group, "1", CFP)
        bowl = self._channel(db_conn, group, "2", None)
        db_conn.commit()

        cn.reassign_all_channels(db_conn)
        db_conn.commit()

        assert int(float(get_managed_channel(db_conn, playoff).channel_number)) == 900
        assert not 900 <= int(float(get_managed_channel(db_conn, bowl).channel_number)) <= 999
        assert get_managed_channel(db_conn, playoff).tournament_id == CFP

    def test_block_counts_follow_the_same_rule(self, db_conn):
        from teamarr.api.routes.numbering_exceptions import _with_counts

        block = _pin(db_conn, start=900, season_type="playoff")
        group = create_group(db_conn, name="NCAAF", leagues=["college-football"])
        self._channel(db_conn, group, "1", CFP)
        self._channel(db_conn, group, "2", None)
        db_conn.commit()

        assert [m.channel_count for m in _with_counts(db_conn, [block])] == [1]


@pytest.fixture
def lifecycle(db_factory):
    return ChannelLifecycleService(
        db_factory=db_factory,
        sports_service=MagicMock(),
        channel_manager=MagicMock(),
        logo_manager=MagicMock(),
        epg_manager=MagicMock(),
    )


def _bowl_event(tournament_id):
    return make_event(
        sport="football",
        league="college-football",
        season_type="postseason",
        tournament_id=tournament_id,
        home_team=FakeTeam(name="Utah Utes"),
        away_team=FakeTeam(id="2", name="Miami Hurricanes"),
    )


class TestBlockGroupAndSync:
    def test_block_group_applies_to_playoff_games_only(self, db_conn, lifecycle):
        _pin(db_conn, start=900, season_type="playoff", channel_group_mode="09 TEAMARR {league}")
        db_conn.commit()
        lifecycle._lane_resolver = _resolver(db_conn)

        assert lifecycle._pinned_block_group(_bowl_event(CFP)) == (None, "09 TEAMARR {league}")
        assert lifecycle._pinned_block_group(_bowl_event(None)) is None

    def test_stored_tournament_stands_in_when_the_event_carries_none(self, db_conn, lifecycle):
        """An event rebuilt from an older cache has no id; the number comes
        from the row, so the group must too."""
        _pin(db_conn, start=900, season_type="playoff", channel_group_mode="09 TEAMARR {league}")
        db_conn.commit()
        lifecycle._lane_resolver = _resolver(db_conn)

        group = lifecycle._pinned_block_group(_bowl_event(None), stored_tournament_id=CFP)
        assert group == (None, "09 TEAMARR {league}")

    def test_sync_writes_the_tournament_and_never_blanks_it(self, db_conn, lifecycle):
        lifecycle._lane_resolver = _resolver(db_conn)
        lifecycle._dynamic_resolver = MagicMock()

        def written_by(event, existing):
            with (
                patch.object(lifecycle, "_generate_channel_name", return_value="n"),
                patch.object(lifecycle, "_sync_channel_profiles"),
                patch.object(lifecycle, "_sync_channel_logo"),
                patch.object(lifecycle, "_sync_stream_profile"),
                patch("teamarr.database.channels.update_managed_channel") as update,
            ):
                lifecycle._sync_channel_settings(
                    conn=db_conn,
                    existing=existing,
                    stream={"id": 1},
                    event=event,
                    group_config={},
                    template=None,
                )
            written = {}
            for c in update.call_args_list:
                written.update(c.args[2])
            return written

        assert written_by(_bowl_event(CFP), FakeManagedChannel())["tournament_id"] == CFP
        stored = FakeManagedChannel()
        stored.tournament_id = CFP
        assert "tournament_id" not in written_by(_bowl_event(None), stored)
        assert "tournament_id" not in written_by(_bowl_event(CFP), stored)


class TestCachedEventsLearnTheTournament:
    def test_status_refresh_fills_a_missing_tournament_and_never_blanks_one(self):
        """A match cached before the id was read rebuilds its event without it,
        for as long as the stream keeps matching. The summary carries the id,
        so the status refresh fills it in."""
        from datetime import UTC, datetime

        from teamarr.core import Event, EventStatus, Team
        from teamarr.services.sports_data import SportsDataService
        from tests.fakes import FakeCache

        def event(event_id, tournament_id):
            def team(team_id, name):
                return Team(
                    id=team_id,
                    provider="espn",
                    name=name,
                    short_name=name,
                    abbreviation=name[:3].upper(),
                    league="college-football",
                    sport="football",
                )

            return Event(
                id=event_id,
                provider="espn",
                name="Miami Hurricanes at Utah Utes",
                short_name="MIA VS UTAH",
                league="college-football",
                sport="football",
                start_time=datetime(2026, 12, 31, 0, 30, tzinfo=UTC),
                home_team=team("254", "Utah"),
                away_team=team("2390", "Miami"),
                status=EventStatus(state="in"),
                season_type="postseason",
                tournament_id=tournament_id,
            )

        def refreshed(cached_id, fresh_id, event_id):
            provider = MagicMock()
            provider.supports_league.return_value = True
            provider.get_event.return_value = event(event_id, fresh_id)
            service = SportsDataService(providers=[provider])
            service._cache = FakeCache()
            return service.refresh_event_status(event(event_id, cached_id)).tournament_id

        assert refreshed(None, CFP, "1") == CFP
        assert refreshed(CFP, None, "2") == CFP
