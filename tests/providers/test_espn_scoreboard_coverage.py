"""Only confirmed ESPN provider days can populate the two scoreboard caches."""

from datetime import date
from unittest.mock import Mock

import pytest

from teamarr.core import IncompleteEvents
from teamarr.providers.espn.client import ESPNClient
from teamarr.providers.espn.provider import ESPNProvider
from teamarr.services.sports_data import SportsDataService
from tests.fakes import FakeCache


@pytest.mark.parametrize(
    ("league", "sport", "slug", "endpoint", "empty"),
    [
        ("nba", "basketball", "nba", "get_scoreboard", {"events": []}),
        ("ufc", "mma", "ufc", "get_mma_scoreboard", {"events": []}),
        ("atp", "tennis", "atp", "get_scoreboard", {"events": []}),
        ("odi", "cricket", "panel:odi", "get_cricket_panel", {"scores": []}),
        ("mlc", "cricket", "21266", "get_cricket_season", {"events": []}),
    ],
)
def test_denied_day_is_retried_and_confirmed_empty_day_is_cached(
    monkeypatch, league, sport, slug, endpoint, empty
):
    client = ESPNClient()
    fetch = Mock(return_value=None)
    monkeypatch.setattr(client, endpoint, fetch)
    provider = ESPNProvider(client=client)
    monkeypatch.setattr(provider, "_get_sport", lambda _: sport)
    monkeypatch.setattr(provider, "_get_sport_league_from_db", lambda _: (sport, slug))
    monkeypatch.setattr(provider, "supports_league", lambda _: True)
    service = SportsDataService(providers=[provider])
    service._cache = FakeCache()
    day = date(2026, 10, 15)
    assert isinstance(service.get_events(league, day), IncompleteEvents)
    assert not service._cache.data

    fetch.return_value = empty
    result = service.get_events(league, day)
    assert result == [] and not isinstance(result, IncompleteEvents)
    assert len(service._cache.data) == 4  # three provider days + one user day
    fetch.reset_mock()
    assert service.get_events(league, day) == []
    fetch.assert_not_called()


def test_division_denial_does_not_cache_partial_day(monkeypatch):
    client = ESPNClient()
    denied = True

    def fetch(url, params):
        if denied and params["groups"] == "35":
            return None
        return {"events": []}

    monkeypatch.setattr(client, "_request", fetch)
    provider = ESPNProvider(client=client)
    monkeypatch.setattr(provider, "_get_sport", lambda _: "football")
    monkeypatch.setattr(provider, "_get_sport_league_from_db", lambda _: ("football", "college"))
    monkeypatch.setattr(provider, "supports_league", lambda _: True)
    service = SportsDataService(providers=[provider])
    service._cache = FakeCache()
    day = date(2026, 10, 15)
    assert isinstance(service.get_events("college-football", day), IncompleteEvents)
    assert not service._cache.data
    denied = False
    assert service.get_events("college-football", day) == []
    assert len(service._cache.data) == 4


@pytest.mark.parametrize("failed_endpoint", ["get_team_schedule", "get_scoreboard"])
def test_team_schedule_retries_incomplete_reads(monkeypatch, failed_endpoint):
    client = ESPNClient()
    provider = ESPNProvider(client=client)
    monkeypatch.setattr(provider, "_get_sport_league_from_db", lambda _: ("hockey", "nhl"))
    monkeypatch.setattr(provider, "supports_league", lambda _: True)
    monkeypatch.setattr(provider, "_get_sport", lambda _: "hockey")
    for endpoint in ("get_team_schedule", "get_scoreboard"):
        monkeypatch.setattr(client, endpoint, Mock(return_value={"events": []}))
    failed = getattr(client, failed_endpoint)
    failed.return_value = None
    service = SportsDataService(providers=[provider])
    service._cache = FakeCache()
    assert isinstance(service.get_team_schedule("1", "nhl", 1), IncompleteEvents)
    assert not any(key.startswith("schedule:") for key in service._cache.data)
    failed.return_value = {"events": []}
    result = service.get_team_schedule("1", "nhl", 1)
    assert result == [] and not isinstance(result, IncompleteEvents)
    assert any(key.startswith("schedule:") for key in service._cache.data)
