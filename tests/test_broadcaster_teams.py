"""Broadcaster teams: tell feed identification which team a channel belongs to (#1172).

The case that prompted it: 'SPACE CITY HOME NETWORK', matched through the guide
to Rockets at Bucks. The stream name carries no team and the provider's
broadcast list had only the Bucks' side, so the stream had no feed team.
"""

from dataclasses import dataclass, field

import pytest
from fastapi.testclient import TestClient

from teamarr.api.app import app
from teamarr.consumers.event_group_processor.matching import StreamMatching
from teamarr.database import init_db
from teamarr.database.broadcaster_teams import (
    BroadcasterRule,
    InvalidBroadcasterTeam,
    create_broadcaster_team,
    delete_broadcaster_team,
    list_broadcaster_teams,
    load_broadcaster_rules,
    normalize_match_text,
    update_broadcaster_team,
)

ROCKETS = "espn:nba:10"
BUCKS = "espn:nba:15"
PISTONS = "espn:nba:8"
RED_WINGS = "espn:nhl:5"


@dataclass
class Team:
    id: str
    name: str
    short_name: str = ""
    abbreviation: str = ""
    location: str = ""


@dataclass
class Event:
    home_team: Team
    away_team: Team
    sport: str = "basketball"
    provider: str = "espn"
    league: str = "nba"
    broadcast_markets: dict = field(default_factory=dict)


def _rule(text: str, *teams: tuple[str, str | None, str]) -> BroadcasterRule:
    return BroadcasterRule(text, normalize_match_text(text), frozenset(teams))


SPACE_CITY = _rule("Space City Home Network", ("espn", "basketball", "10"))
ROCKETS_AT_BUCKS = Event(
    home_team=Team("15", "Milwaukee Bucks", "Bucks", "MIL", "Milwaukee"),
    away_team=Team("10", "Houston Rockets", "Rockets", "HOU", "Houston"),
    broadcast_markets={"MyMi": "home", "Bucks App": "home", "NBA League Pass": "national"},
)
CELTICS_AT_ROCKETS = Event(
    home_team=Team("10", "Houston Rockets", "Rockets", "HOU", "Houston"),
    away_team=Team("2", "Boston Celtics", "Celtics", "BOS", "Boston"),
)


def _resolve(stream, event, rules, *, detect_team_names=True, separation=False):
    entry = {"stream": stream, "event": event, "feed_hint": None}
    StreamMatching._resolve_feed_teams(
        StreamMatching(), [entry], detect_team_names, separation, broadcaster_rules=rules
    )
    return entry


def _stream(name, tvg_id=None, tvg_name=None):
    return {"name": name, "tvg_id": tvg_id, "tvg_name": tvg_name}


class TestTheReportedCase:
    def test_without_a_row_the_stream_has_no_team(self):
        entry = _resolve(_stream("SPACE CITY HOME NETWORK"), ROCKETS_AT_BUCKS, [])
        assert entry["stream_feed_team"] is None

    def test_the_network_follows_its_team_on_the_road(self):
        entry = _resolve(_stream("SPACE CITY HOME NETWORK"), ROCKETS_AT_BUCKS, [SPACE_CITY])
        assert entry["stream_feed_team"] is ROCKETS_AT_BUCKS.away_team

    def test_and_at_home(self):
        entry = _resolve(_stream("SPACE CITY HOME NETWORK"), CELTICS_AT_ROCKETS, [SPACE_CITY])
        assert entry["stream_feed_team"] is CELTICS_AT_ROCKETS.home_team

    def test_the_tvg_id_alone_is_enough(self):
        rule = _rule("SpaceCityHomeNetwork(SCHN).us", ("espn", "basketball", "10"))
        stream = _stream("Channel 412", tvg_id="SpaceCityHomeNetwork(SCHN).us")
        assert _resolve(stream, ROCKETS_AT_BUCKS, [rule])["stream_feed_team"] is (
            ROCKETS_AT_BUCKS.away_team
        )

    @pytest.mark.parametrize(
        "name",
        [
            "USA: SPACE CITY HOME NETWORK [1080p]",
            "US Space City Home Network",
            "space city home network (backup)",
            "SpaceCityHomeNetwork FHD",
        ],
    )
    def test_one_row_covers_the_ways_providers_write_it(self, name):
        entry = _resolve(_stream(name), ROCKETS_AT_BUCKS, [SPACE_CITY])
        assert entry["stream_feed_team"] is ROCKETS_AT_BUCKS.away_team


class TestTheTableNeverPicksTheGame:
    def test_a_game_the_team_is_not_in_gets_no_team(self):
        other = Event(
            home_team=Team("15", "Milwaukee Bucks"), away_team=Team("2", "Boston Celtics")
        )
        entry = _resolve(_stream("SPACE CITY HOME NETWORK"), other, [SPACE_CITY])
        assert entry["stream_feed_team"] is None

    def test_an_unrelated_stream_on_the_teams_game_gets_no_team(self):
        entry = _resolve(_stream("ESPN"), ROCKETS_AT_BUCKS, [SPACE_CITY])
        assert entry["stream_feed_team"] is None

    def test_the_same_team_id_in_another_sport_is_another_team(self):
        """ESPN ids repeat across sports (#687): NBA 10 is not NHL 10."""
        hockey = Event(
            home_team=Team("10", "New Jersey Devils"),
            away_team=Team("5", "Detroit Red Wings"),
            sport="hockey",
            league="nhl",
        )
        entry = _resolve(_stream("SPACE CITY HOME NETWORK"), hockey, [SPACE_CITY])
        assert entry["stream_feed_team"] is None

    def test_another_providers_team_id_is_another_team(self):
        other = Event(
            home_team=Team("15", "Milwaukee Bucks"),
            away_team=Team("10", "Somebody Else"),
            provider="tsdb",
        )
        entry = _resolve(_stream("SPACE CITY HOME NETWORK"), other, [SPACE_CITY])
        assert entry["stream_feed_team"] is None


class TestSeveralTeamsOnOneNetwork:
    DETROIT = _rule(
        "Detroit SportsNet",
        ("espn", "basketball", "8"),
        ("espn", "hockey", "5"),
        ("espn", "baseball", "6"),
    )

    def test_the_team_that_is_playing_is_picked(self):
        pistons = Event(home_team=Team("8", "Detroit Pistons"), away_team=Team("2", "Boston"))
        wings = Event(
            home_team=Team("10", "New Jersey Devils"),
            away_team=Team("5", "Detroit Red Wings"),
            sport="hockey",
        )
        for name in ("US Detroit Sportsnet", "USA: DETROIT SPORTSNET [1080p]"):
            assert _resolve(_stream(name), pistons, [self.DETROIT])["stream_feed_team"] is (
                pistons.home_team
            )
            assert _resolve(_stream(name), wings, [self.DETROIT])["stream_feed_team"] is (
                wings.away_team
            )

    def test_a_network_mapped_to_both_sides_is_ambiguous(self):
        rule = _rule("Sportsnet", ("espn", "hockey", "21"), ("espn", "hockey", "22"))
        game = Event(
            home_team=Team("21", "Toronto Maple Leafs"),
            away_team=Team("22", "Vancouver Canucks"),
            sport="hockey",
        )
        assert _resolve(_stream("Sportsnet 4K"), game, [rule])["stream_feed_team"] is None

    def test_two_rows_pointing_opposite_ways_are_ambiguous(self):
        rules = [
            _rule("Sportsnet", ("espn", "hockey", "21")),
            _rule("Sportsnet 4K", ("espn", "hockey", "22")),
        ]
        game = Event(
            home_team=Team("21", "Toronto Maple Leafs"),
            away_team=Team("22", "Vancouver Canucks"),
            sport="hockey",
        )
        assert _resolve(_stream("Sportsnet 4K"), game, rules)["stream_feed_team"] is None


class TestOrderInTheCascade:
    def test_a_row_is_asked_before_the_providers_list(self):
        """Found replaying a real install: 'Sportsnet', Toronto's home
        broadcaster in the provider's list, is found inside 'Detroit
        SportsNet', so the Tigers' network was marked as the Blue Jays' home
        feed on every Tigers visit (12 stored rows, Sept 14-16)."""
        tigers_at_jays = Event(
            home_team=Team("14", "Toronto Blue Jays", "Blue Jays", "TOR", "Toronto"),
            away_team=Team("6", "Detroit Tigers", "Tigers", "DET", "Detroit"),
            sport="baseball",
            league="mlb",
            broadcast_markets={"Sportsnet": "home"},
        )
        stream = _stream("US Detroit Sportsnet")
        assert _resolve(stream, tigers_at_jays, [])["stream_feed_team"] is (
            tigers_at_jays.home_team
        )
        row = _rule("Detroit SportsNet", ("espn", "baseball", "6"))
        assert _resolve(stream, tigers_at_jays, [row])["stream_feed_team"] is (
            tigers_at_jays.away_team
        )

    def test_the_providers_list_still_answers_for_an_unmapped_stream(self):
        event = Event(
            home_team=Team("15", "Milwaukee Bucks", "Bucks"),
            away_team=Team("10", "Houston Rockets", "Rockets"),
            broadcast_markets={"FanDuel Sports Wisconsin": "home"},
        )
        entry = _resolve(_stream("FanDuel Sports Wisconsin HD"), event, [SPACE_CITY])
        assert entry["stream_feed_team"] is event.home_team

    def test_a_row_for_a_team_not_playing_leaves_the_list_in_charge(self):
        event = Event(
            home_team=Team("15", "Milwaukee Bucks", "Bucks"),
            away_team=Team("2", "Boston Celtics", "Celtics"),
            broadcast_markets={"Space City Home Network": "home"},
        )
        entry = _resolve(_stream("SPACE CITY HOME NETWORK"), event, [SPACE_CITY])
        assert entry["stream_feed_team"] is event.home_team

    def test_a_home_or_away_word_in_the_name_wins(self):
        entry = {
            "stream": _stream("SPACE CITY HOME NETWORK"),
            "event": ROCKETS_AT_BUCKS,
            "feed_hint": "home",
        }
        StreamMatching._resolve_feed_teams(
            StreamMatching(), [entry], True, False, broadcaster_rules=[SPACE_CITY]
        )
        assert entry["stream_feed_team"] is ROCKETS_AT_BUCKS.home_team

    def test_it_works_with_team_name_detection_off(self):
        entry = _resolve(
            _stream("SPACE CITY HOME NETWORK"),
            ROCKETS_AT_BUCKS,
            [SPACE_CITY],
            detect_team_names=False,
        )
        assert entry["stream_feed_team"] is ROCKETS_AT_BUCKS.away_team

    def test_separation_off_names_the_feed_without_splitting(self):
        entry = _resolve(_stream("SPACE CITY HOME NETWORK"), ROCKETS_AT_BUCKS, [SPACE_CITY])
        assert entry["stream_feed_team"] is ROCKETS_AT_BUCKS.away_team
        assert entry["feed_team"] is None

    def test_separation_on_splits_the_channel(self):
        entry = _resolve(
            _stream("SPACE CITY HOME NETWORK"), ROCKETS_AT_BUCKS, [SPACE_CITY], separation=True
        )
        assert entry["feed_team"] is ROCKETS_AT_BUCKS.away_team


@pytest.fixture
def conn(tmp_path, monkeypatch):
    from teamarr.database.connection import get_connection

    path = tmp_path / "test.db"
    monkeypatch.setenv("DATABASE_PATH", str(path))
    init_db()
    connection = get_connection(str(path))
    yield connection
    connection.close()


class TestStorage:
    def test_create_list_update_delete(self, conn):
        row = create_broadcaster_team(conn, "  Detroit SportsNet ", [PISTONS, RED_WINGS, PISTONS])
        assert row["match_text"] == "Detroit SportsNet"
        assert row["team_keys"] == [PISTONS, RED_WINGS]
        assert [r["id"] for r in list_broadcaster_teams(conn)] == [row["id"]]

        updated = update_broadcaster_team(conn, row["id"], "Detroit SportsNet", [RED_WINGS])
        assert updated["team_keys"] == [RED_WINGS]
        assert update_broadcaster_team(conn, 9999, "Detroit SportsNet", [RED_WINGS]) is None

        assert delete_broadcaster_team(conn, row["id"]) is True
        assert delete_broadcaster_team(conn, row["id"]) is False
        assert list_broadcaster_teams(conn) == []

    @pytest.mark.parametrize(
        "text,keys",
        [
            ("", [ROCKETS]),
            ("TV", [ROCKETS]),
            ("!!--", [ROCKETS]),
            ("Space City", []),
            ("Space City", ["espn:10"]),
            ("Space City", ["not a team"]),
        ],
    )
    def test_a_row_that_could_not_work_is_refused(self, conn, text, keys):
        with pytest.raises(InvalidBroadcasterTeam):
            create_broadcaster_team(conn, text, keys)

    def test_rules_carry_the_sport_of_each_teams_league(self, conn):
        create_broadcaster_team(conn, "Detroit SportsNet", [PISTONS, RED_WINGS])
        (rule,) = load_broadcaster_rules(conn)
        assert rule.teams == {("espn", "basketball", "8"), ("espn", "hockey", "5")}
        assert rule.selects("espn", "hockey", "5")
        assert not rule.selects("espn", "basketball", "5")

    def test_a_database_without_the_table_has_no_rules(self):
        import sqlite3

        bare = sqlite3.connect(":memory:")
        assert load_broadcaster_rules(bare) == []
        bare.close()


client = TestClient(app)


class TestApi:
    URL = "/api/v1/broadcaster-teams"

    def test_round_trip(self, conn):
        assert client.get(self.URL).json() == {"broadcaster_teams": [], "total": 0}

        created = client.post(
            self.URL, json={"match_text": "Space City Home Network", "team_keys": [ROCKETS]}
        )
        assert created.status_code == 201, created.text
        row = created.json()
        assert row["team_keys"] == [ROCKETS]
        assert row["teams"][0]["key"] == ROCKETS

        changed = client.put(
            f"{self.URL}/{row['id']}", json={"match_text": "SCHN", "team_keys": [ROCKETS, BUCKS]}
        )
        assert changed.json()["match_text"] == "SCHN"
        assert changed.json()["team_keys"] == [ROCKETS, BUCKS]
        assert client.get(self.URL).json()["total"] == 1

        assert client.delete(f"{self.URL}/{row['id']}").status_code == 204
        assert client.delete(f"{self.URL}/{row['id']}").status_code == 404
        assert (
            client.put(
                f"{self.URL}/{row['id']}", json={"match_text": "SCHN", "team_keys": [ROCKETS]}
            ).status_code
            == 404
        )

    def test_a_bad_row_is_a_400_with_the_reason(self, conn):
        resp = client.post(self.URL, json={"match_text": "TV", "team_keys": [ROCKETS]})
        assert resp.status_code == 400
        assert "at least 3" in resp.json()["detail"]
        resp = client.post(self.URL, json={"match_text": "Space City", "team_keys": []})
        assert resp.status_code == 400
