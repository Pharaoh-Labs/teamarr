"""Bell Media provider normalization and routing tests."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from types import SimpleNamespace

import httpx
import pytest

from teamarr.providers.bellmedia.client import BellMediaClient
from teamarr.providers.bellmedia.provider import BellMediaProvider

COMPETITORS = [
    {
        "competitorId": 93775,
        "name": "BC Lions",
        "club": "Lions",
        "shortName": "BC",
        "seoIdentifier": "bc-lions",
        "primaryColor": "F15623",
        "location": "BC",
    },
    {
        "competitorId": 112939,
        "name": "Calgary Stampeders",
        "club": "Stampeders",
        "shortName": "CGY",
        "primaryColor": "E51937",
    },
]


def _event(*, event_id=13419712, event_date="2026-08-13", status="Final", **extra):
    event = {
        "eventId": event_id,
        "season": 2026,
        "date": event_date,
        "seasonTypeId": 1,
        "event": {
            "status": status,
            "venue": "McMahon Stadium",
            "top": {
                "competitorId": 93775,
                "location": "BC",
                "name": "Lions",
                "shortName": "BC",
                "score": 30,
            },
            "bottom": {
                "competitorId": 112939,
                "location": "Calgary",
                "name": "Stampeders",
                "shortName": "CGY",
                "score": 26,
            },
            "dateGMT": "2026-08-14T01:00:00",
            "formattedTime": "Final",
            "broadcast": "TSN",
            "broadcastStations": [{"callLetters": "TSN"}, {"callLetters": "TSN1"}],
        },
    }
    event.update(extra)
    return event


class _Mapping:
    def supports_league(self, league, provider):
        return league == "cfl" and provider == "bellmedia"

    def get_leagues_for_provider(self, provider):
        return [SimpleNamespace(league_code="cfl")] if provider == "bellmedia" else []


class _Client:
    def __init__(self, events=()):
        self.events = list(events)

    def supports_league(self, league):
        return league in {"cfl", "ohl", "pwhl", "iihf_juniors"}

    def get_mapping(self, league):
        mappings = {
            "cfl": SimpleNamespace(sport="football", provider_league_id="cfl"),
            "ohl": SimpleNamespace(sport="hockey", provider_league_id="ohl"),
            "pwhl": SimpleNamespace(sport="hockey", provider_league_id="pwhl"),
            "iihf_juniors": SimpleNamespace(sport="hockey", provider_league_id="iihf_juniors"),
        }
        return mappings.get(league)

    def get_competitors(self, league):
        return COMPETITORS if league == "cfl" else []

    def get_events_between(self, league, start, end):
        return [event for event in self.events if start <= date.fromisoformat(event["date"]) <= end]

    def get_event(self, league, event_id):
        return next((event for event in self.events if str(event["eventId"]) == event_id), None)


def _provider(events=()):
    return BellMediaProvider(league_mapping_source=_Mapping(), client=_Client(events))


def test_team_parsing_and_league_discovery():
    provider = _provider()

    team = provider.get_team("93775", "cfl")

    assert team is not None
    assert team.name == "BC Lions"
    assert team.abbreviation == "BC"
    assert team.color == "F15623"
    assert team.location == "BC"
    assert provider.get_supported_leagues() == ["cfl"]


def test_hockey_team_parsing_uses_tsn_widget_logo_url():
    provider = _provider()

    team = provider._parse_team(
        {
            "competitorId": 14,
            "name": "London Knights",
            "club": "Knights",
            "shortName": "LDN",
            "seoIdentifier": "london-knights",
        },
        "ohl",
    )

    assert team is not None
    assert team.logo_url == "https://widgets.sports.bellmedia.ca/img/ohl/london-knights.webp"


def test_event_only_hockey_team_uses_tsn_widget_logo_url():
    provider = _provider()

    team = provider._parse_event_team(
        {
            "competitorId": 6,
            "location": "Toronto",
            "name": "Sceptres",
            "shortName": "TOR",
            "seoIdentifier": "toronto-sceptres",
        },
        {},
        "pwhl",
    )

    assert team is not None
    assert team.logo_url == "https://widgets.sports.bellmedia.ca/img/pwhl/toronto-sceptres.webp"
    assert team.location == "Toronto"


def test_cfl_team_parsing_uses_tsn_widget_logo_url():
    provider = _provider()

    assert (
        provider._parse_team(COMPETITORS[0], "cfl").logo_url
        == "https://widgets.sports.bellmedia.ca/img/cfl/bc-lions.webp"
    )


def test_missing_seo_identifier_has_no_widget_logo():
    provider = _provider()

    competitor = {key: value for key, value in COMPETITORS[0].items() if key != "seoIdentifier"}
    team = provider._parse_team(competitor, "ohl")

    assert team is not None
    assert team.logo_url is None


def _world_juniors_event():
    return _event(
        event_id=3038869,
        event_date="2026-12-26",
        seasonTypeId=8,
        event={
            "status": "Pre-Game",
            "dateGMT": "2026-12-26T23:00:00",
            "venue": "Rogers Place",
            "title": "Preliminary Round",
            "broadcast": "TSN",
            "top": {
                "competitorId": 28298,
                "location": "Switzerland",
                "name": "Switzerland",
                "shortName": "SUI",
                "seoIdentifier": "switzerland",
            },
            "bottom": {
                "competitorId": 28296,
                "location": "Canada",
                "name": "Canada",
                "shortName": "CAN",
                "seoIdentifier": "canada",
            },
        },
    )


def test_world_juniors_event_uses_competitor_data_and_country_flags():
    provider = _provider()
    row = _world_juniors_event()
    teams = {
        str(c["competitorId"]): provider._parse_team(c, "iihf_juniors")
        for c in (
            {
                "competitorId": 28298,
                "name": "Switzerland",
                "shortName": "SUI",
                "seoIdentifier": "switzerland",
            },
            {
                "competitorId": 28296,
                "name": "Canada",
                "shortName": "CAN",
                "seoIdentifier": "canada",
            },
        )
    }
    event = provider._parse_event(row, "iihf_juniors", teams)

    assert event.name == "Switzerland at Canada"
    assert event.start_time == datetime(2026, 12, 26, 23, tzinfo=UTC)
    assert event.status.state == "scheduled"
    assert event.broadcasts == ["TSN"]
    assert event.season_type is None
    assert event.home_team.logo_url == (
        "https://bellmedia-images.stats.bellmedia.ca/resize/images/sports/"
        "flags/country-flags/canada.webp?width=128&height=77"
    )


@pytest.mark.parametrize("side", ["top", "bottom"])
@pytest.mark.parametrize(
    "placeholder",
    [
        {"competitorId": -1, "name": "TBD", "location": "TBD"},
        {"competitorId": None, "name": "TBD"},
        {"competitorId": 123, "name": "TBD"},
        {},
    ],
)
def test_world_juniors_excludes_unresolved_teams(side, placeholder):
    row = _world_juniors_event()
    row["event"][side] = placeholder
    assert _provider([row]).get_event("3038869", "iihf_juniors") is None


def test_world_juniors_rounds_are_treated_equally():
    provider = _provider()
    for title in ("Preliminary Round", "Quarter-Final Round", "Gold Medal Game"):
        row = _world_juniors_event()
        row["event"]["title"] = title
        assert provider._parse_event(row, "iihf_juniors", {}).season_type is None


def test_world_juniors_event_fallback_does_not_duplicate_country_names():
    event = _provider([_world_juniors_event()]).get_event("3038869", "iihf_juniors")
    assert event.name == "Switzerland at Canada"
    assert event.home_team.location == "Canada"
    assert event.venue.city is None


def test_world_juniors_league_seed_is_applied_to_existing_database(tmp_path):
    from teamarr.database.connection import get_db, init_db

    db_path = tmp_path / "existing.db"
    init_db(db_path)
    with get_db(db_path) as conn:
        conn.execute("DELETE FROM leagues WHERE league_code = 'iihf_juniors'")
    init_db(db_path)
    with get_db(db_path) as conn:
        row = conn.execute(
            "SELECT provider, provider_league_id, sport FROM leagues WHERE league_code = ?",
            ("iihf_juniors",),
        ).fetchone()
    assert tuple(row) == ("bellmedia", "iihf_juniors", "hockey")


def test_event_parsing_uses_top_as_away_and_bottom_as_home():
    event = _provider([_event()]).get_event("13419712", "cfl")

    assert event is not None
    assert event.name == "BC Lions at Calgary Stampeders"
    assert event.short_name == "BC at CGY"
    assert event.start_time == datetime(2026, 8, 14, 1, tzinfo=UTC)
    assert event.status.state == "final"
    assert (event.away_score, event.home_score) == (30, 26)
    assert event.broadcasts == ["TSN", "TSN1"]
    assert event.venue and event.venue.name == "McMahon Stadium"
    assert event.season_type == "regular"


def test_event_parsing_canonicalizes_hockey_season_types():
    provider = _provider()

    assert provider._parse_event(_event(seasonTypeId=0), "ohl", {}).season_type == "preseason"
    assert provider._parse_event(_event(seasonTypeId=1), "ohl", {}).season_type == "regular"
    assert provider._parse_event(_event(seasonTypeId=2), "ohl", {}).season_type == "postseason"


def test_cfl_playoff_titles_override_regular_season_type_id():
    provider = _provider()

    for title in ("Eastern Semi Final", "Western Final", "112th Grey Cup"):
        event = _event(seasonTypeId=1, event={**_event()["event"], "title": title})

        assert provider._parse_event(event, "cfl", {}).season_type == "postseason"


def test_cfl_regular_season_title_keeps_regular_season_type_id():
    event = _event(seasonTypeId=1, event={**_event()["event"], "title": "Week 21"})

    assert _provider()._parse_event(event, "cfl", {}).season_type == "regular"


def test_scheduled_event_hides_scores():
    event = _provider([_event(status="Scheduled")]).get_event("13419712", "cfl")

    assert event is not None
    assert event.status.state == "scheduled"
    assert event.home_score is None
    assert event.away_score is None


def test_get_events_returns_superset_window():
    """±1-day superset (#590): exact membership is the service seam's job."""
    rows = [
        _event(event_date="2026-08-13"),
        _event(event_id=2, event_date="2026-08-14"),
        _event(event_id=3, event_date="2026-08-16"),
    ]
    events = _provider(rows).get_events("cfl", date(2026, 8, 13))

    assert [event.id for event in events] == ["13419712", "2"]


def test_team_schedule_filters_and_sorts(monkeypatch):
    today = date(2026, 8, 15)
    monkeypatch.setattr(
        "teamarr.providers.bellmedia.provider.date", SimpleNamespace(today=lambda: today)
    )
    events = [
        _event(event_id=2, event_date="2026-08-20"),
        _event(event_id=1, event_date="2026-08-13"),
        _event(event_id=3, event_date="2026-09-01"),
    ]
    events[0]["event"]["dateGMT"] = "2026-08-20T23:00:00"
    events[1]["event"]["dateGMT"] = "2026-08-13T23:00:00"

    schedule = _provider(events).get_team_schedule("93775", "cfl", days_ahead=14)

    assert [event.id for event in schedule] == ["1", "2"]


def test_unsupported_league_returns_no_data():
    provider = _provider([_event()])

    assert provider.get_events("nfl", date(2026, 8, 13)) == []
    assert provider.get_team("93775", "nfl") is None


def _standing(team_id, **stats):
    return {
        "competitor": {"competitorId": team_id},
        "_division": "East",
        "stats": {key: {"value": str(value)} for key, value in stats.items()},
    }


def test_ohl_team_stats_include_overtime_losses_and_streak():
    provider = _provider()
    provider._client.get_standings = lambda league: [
        _standing(
            4,
            gamesPlayed=34,
            wins=9,
            losses=19,
            overtimeLosses=5,
            shootoutLosses=1,
            nonRegLosses=6,
            homeRecord="5-9-1-1",
            roadRecord="4-10-4-0",
            streakWl="5L",
        )
    ]
    stats = provider.get_team_stats("4", "ohl")

    assert stats.record == "9-19-5-1"
    assert (stats.wins, stats.losses, stats.ties) == (9, 25, 0)
    assert (stats.home_record, stats.away_record) == ("5-9-1-1", "4-10-4-0")
    assert (stats.streak, stats.streak_count, stats.division) == ("L5", -5, "East")
    assert provider.get_team_stats("999", "ohl") is None


def test_cfl_team_stats_include_ties_and_home_road_records():
    provider = _provider()
    provider._client.get_standings = lambda league: [
        _standing(93775, gamesPlayed=18, wins=14, losses=4, ties=0, home="9-0-0", road="5-4-0")
    ]
    stats = provider.get_team_stats("93775", "cfl")
    assert stats.record == "14-4-0"
    assert (stats.home_record, stats.away_record) == ("9-0-0", "5-4-0")


def test_incomplete_or_inconsistent_standings_do_not_invent_records():
    provider = _provider()
    provider._client.get_standings = lambda league: [
        _standing(4, gamesPlayed=34, wins=9, losses=19)
    ]
    assert provider.get_team_stats("4", "ohl") is None
    provider._client.get_standings = lambda league: [_standing(4, gamesPlayed=0, losses=0)]
    assert provider.get_team_stats("4", "ohl") is None


def test_standings_cache_is_league_and_season_scoped_and_rejects_stale_season(monkeypatch):
    client = BellMediaClient()
    season = [2026]
    calls = []
    monkeypatch.setattr(
        client,
        "get_mapping",
        lambda league: SimpleNamespace(sport="hockey", provider_league_id=league),
    )
    monkeypatch.setattr(client, "get_calendar", lambda league: {"season": season[0]})

    def request(mapping, path, params=None, *, label):
        calls.append((mapping.provider_league_id, params["season"]))
        return {
            "season": 2026,
            "divisionStandings": [{"name": "East", "competitorStandings": [_standing(4)]}],
        }

    monkeypatch.setattr(client, "_request_for_mapping", request)
    assert client.get_standings("ohl")[0]["_division"] == "East"
    assert client.get_standings("ohl") == client.get_standings("ohl")
    assert len(calls) == 1
    assert client.get_standings("whl")
    season[0] = 2027
    assert client.get_standings("ohl") == []
    assert calls == [("ohl", 2026), ("whl", 2026), ("ohl", 2027)]
    client.close()


def test_standings_failures_are_not_cached(monkeypatch):
    client = BellMediaClient()
    monkeypatch.setattr(
        client,
        "get_mapping",
        lambda league: SimpleNamespace(sport="hockey", provider_league_id=league),
    )
    monkeypatch.setattr(client, "get_calendar", lambda league: {"season": 2026})
    responses = iter(
        [
            None,
            {
                "season": 2026,
                "divisionStandings": [{"name": "East", "competitorStandings": [_standing(4)]}],
            },
        ]
    )
    monkeypatch.setattr(client, "_request_for_mapping", lambda *args, **kwargs: next(responses))
    assert client.get_standings("ohl") == []
    assert client.get_standings("ohl")
    client.close()


def test_empty_current_season_standings_are_cached(monkeypatch):
    client = BellMediaClient()
    calls = []
    monkeypatch.setattr(
        client,
        "get_mapping",
        lambda league: SimpleNamespace(sport="hockey", provider_league_id=league),
    )
    monkeypatch.setattr(client, "get_calendar", lambda league: {"season": 2027})

    def request(*args, **kwargs):
        calls.append(1)
        return {"season": 2027, "divisionStandings": []}

    monkeypatch.setattr(client, "_request_for_mapping", request)
    assert client.get_standings("pwhl") == []
    assert client.get_standings("pwhl") == []
    assert len(calls) == 1
    client.close()


def test_parallel_standings_requests_share_one_fetch(monkeypatch):
    client = BellMediaClient()
    calls = []
    monkeypatch.setattr(
        client,
        "get_mapping",
        lambda league: SimpleNamespace(sport="hockey", provider_league_id=league),
    )
    monkeypatch.setattr(client, "get_calendar", lambda league: {"season": 2026})

    def request(*args, **kwargs):
        calls.append(1)
        return {
            "season": 2026,
            "divisionStandings": [{"name": "East", "competitorStandings": [_standing(4)]}],
        }

    monkeypatch.setattr(client, "_request_for_mapping", request)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(client.get_standings, ["ohl"] * 20))
    assert len(calls) == 1
    assert all(rows[0]["_division"] == "East" for rows in results)
    client.close()


def test_client_preserves_bellmedia_endpoint_paths():
    requests = []
    client = BellMediaClient()
    client._client = httpx.Client(
        headers=client._headers,
        transport=httpx.MockTransport(
            lambda request: (requests.append(request), httpx.Response(200, json={}))[1]
        ),
    )
    mapping = SimpleNamespace(sport="football", provider_league_id="cfl")

    for path in (
        "competitor/{sport}/{league}",
        "leagueCalendar/sports/{sport}/leagues/{league}",
        "schedule/sports/{sport}/leagues/{league}",
        "event/{sport}/{league}/13419712",
    ):
        client._request_for_mapping(mapping, path, label="test")

    assert [request.url.path for request in requests] == [
        "/v2/competitor/football/cfl",
        "/v2/leagueCalendar/sports/football/leagues/cfl",
        "/v2/schedule/sports/football/leagues/cfl",
        "/v2/event/football/cfl/13419712",
    ]
    assert all(request.url.params["brand"] == "tsn" for request in requests)
    assert all(request.url.params["lang"] == "en" for request in requests)
    client.close()


def test_client_uses_bellmedia_origin():
    requests = []
    client = BellMediaClient()
    client._client = httpx.Client(
        headers=client._headers,
        transport=httpx.MockTransport(
            lambda request: (requests.append(request), httpx.Response(200, json={}))[1]
        ),
    )

    client._request_for_mapping(
        SimpleNamespace(sport="football", provider_league_id="cfl"),
        "competitor/{sport}/{league}",
        label="test",
    )

    assert str(requests[0].url).startswith(
        "https://next-gen.sports.bellmedia.ca/v2/competitor/football/cfl"
    )
    client.close()


def test_client_prefers_weekly_groups_over_monthly_display_dates(monkeypatch):
    client = BellMediaClient()
    groups = []
    monkeypatch.setattr(
        client,
        "get_calendar",
        lambda league: {
            "season": 2026,
            "weeklyCalendar": {"25": {"startDate": "2026-10-31", "endDate": "2026-10-31"}},
            "monthlyCalendar": {"2026-10": {"calendarDates": ["2026-10-31"]}},
        },
    )
    monkeypatch.setattr(
        client,
        "get_schedule_group",
        lambda league, grouping, season: groups.append(grouping) or [{"eventId": grouping}],
    )

    events = client.get_events_between("cfl", date(2026, 10, 31), date(2026, 10, 31))

    assert groups == [25]
    assert events == [{"eventId": 25}]
    client.close()


def test_client_reads_hockey_daily_calendar_groups(monkeypatch):
    client = BellMediaClient()
    groups = []
    monkeypatch.setattr(
        client,
        "get_calendar",
        lambda league: {
            "season": 2026,
            "monthlyCalendar": {
                "2026-09": {"calendarDates": ["2026-09-12", "2026-09-13", "2026-09-14"]}
            },
        },
    )
    monkeypatch.setattr(
        client,
        "get_schedule_group",
        lambda league, grouping, season: (
            groups.append(grouping) or [{"eventId": grouping}, {"eventId": grouping}]
        ),
    )

    events = client.get_events_between("ohl", date(2026, 9, 13), date(2026, 9, 14))

    assert groups == ["2026-09-13", "2026-09-14"]
    assert [event["eventId"] for event in events] == ["2026-09-13", "2026-09-14"]
    client.close()
