"""Cache refresh lifecycle and progress tests."""

import time
from threading import Event
from types import SimpleNamespace

import httpx

from teamarr.api import cache_refresh_status
from teamarr.api.cache_refresh import start_cache_refresh
from teamarr.consumers.cache.refresh import CacheRefresher
from teamarr.providers.espn.client import ESPNClient
from teamarr.services.cache_service import RefreshResult
from teamarr.utilities import call_metrics


def test_background_refresh_records_actual_work_progress(monkeypatch):
    """The progress denominator is the discovered league work, not a guess."""
    providers = [
        SimpleNamespace(name="alpha", get_supported_leagues=lambda: ["a", "b"]),
        SimpleNamespace(name="beta", get_supported_leagues=lambda: ["c"]),
    ]
    monkeypatch.setattr(
        "teamarr.consumers.cache.refresh.ProviderRegistry.get_all", lambda: providers
    )
    monkeypatch.setattr(CacheRefresher, "_set_refresh_in_progress", lambda *_: None)
    monkeypatch.setattr(
        CacheRefresher, "_merge_with_seed", lambda _, teams, leagues: (teams, leagues)
    )
    monkeypatch.setattr(CacheRefresher, "_save_cache", lambda *_: None)
    monkeypatch.setattr(CacheRefresher, "_refresh_soccer_team_leagues", lambda *_: 0)
    monkeypatch.setattr(CacheRefresher, "refresh_conferences", lambda *_: 0)
    monkeypatch.setattr(CacheRefresher, "_update_meta", lambda *_: None)

    def discover(_, provider, callback, leagues):
        callback("ignored", 100)
        return [], []

    monkeypatch.setattr(CacheRefresher, "_discover_from_provider", discover)
    updates: list[tuple[str, int]] = []

    CacheRefresher().refresh(lambda message, percent: updates.append((message, percent)))

    assert ("Fetching alpha: 0/3 leagues", 5) in updates
    assert ("Fetching alpha: 2/3 leagues", 65) in updates
    assert ("Fetching beta: 3/3 leagues", 95) in updates


def test_background_refresh_updates_shared_status_and_reloads_mappings(monkeypatch):
    """Startup and manual callers share one terminal refresh status."""
    cache_refresh_status._status.reset()
    reloaded = False
    refresh_started = Event()
    allow_completion = Event()

    class Service:
        def refresh(self, progress_callback):
            progress_callback("Fetching espn: 2/4 leagues", 50)
            refresh_started.set()
            assert allow_completion.wait(timeout=1)
            return RefreshResult(leagues_added=4, teams_added=12, duration_seconds=0.1)

    class MappingService:
        def reload(self):
            nonlocal reloaded
            reloaded = True

    monkeypatch.setattr("teamarr.api.cache_refresh.create_cache_service", lambda _: Service())
    monkeypatch.setattr(
        "teamarr.api.cache_refresh.get_league_mapping_service", lambda: MappingService()
    )

    assert start_cache_refresh(lambda: None)
    assert refresh_started.wait(timeout=1)
    assert not start_cache_refresh(lambda: None)
    allow_completion.set()

    for _ in range(20):
        status = cache_refresh_status.get_refresh_status()
        if status["status"] == "complete":
            break
        time.sleep(0.01)

    assert status["status"] == "complete"
    assert status["result"] == {
        "success": True,
        "leagues_count": 4,
        "teams_count": 12,
        "duration_seconds": 0.1,
    }
    assert reloaded


def test_denied_soccer_discovery_keeps_catalog_and_last_success(db_factory, monkeypatch):
    call_metrics.reset()
    refresher = CacheRefresher(db_factory=db_factory)
    refresher._update_meta(23, 420, 1, None)
    with db_factory() as conn:
        conn.execute("DELETE FROM league_cache WHERE provider='espn'")
        before = tuple(
            conn.execute(
                "SELECT last_full_refresh, leagues_count, teams_count FROM cache_meta WHERE id=1"
            ).fetchone()
        )
    provider = SimpleNamespace(name="espn", get_supported_leagues=lambda: [])
    monkeypatch.setattr(
        "teamarr.consumers.cache.refresh.ProviderRegistry.get_all", lambda: [provider]
    )
    saved = []
    monkeypatch.setattr(refresher, "_save_cache", lambda *args: saved.append(args))
    monkeypatch.setattr(refresher, "refresh_conferences", lambda: 0)
    monkeypatch.setattr(refresher, "refresh_race_feeds", lambda: {})
    monkeypatch.setattr(refresher, "_refresh_soccer_team_leagues", lambda: 0)
    espn = ESPNClient()
    requests = []

    def deny(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"$ref": "http://sports.core.api.espn.com/v2/sports/soccer/leagues/1"}
                    ]
                },
            )
        return httpx.Response(403)

    with httpx.Client(transport=httpx.MockTransport(deny)) as http:
        espn._client = http
        monkeypatch.setattr("teamarr.consumers.cache.refresh.ESPNClient", lambda **kw: espn)
        assert not refresher.refresh()["success"]  # actual denial
    assert len(requests) == 2
    assert call_metrics.snapshot() == {}
    assert call_metrics.failures_snapshot() == {}
    assert call_metrics.suppressed_snapshot() == {}
    assert len(saved) == 1
    with db_factory() as conn:
        after = conn.execute(
            "SELECT last_full_refresh, leagues_count, teams_count, last_error FROM cache_meta "
            "WHERE id=1"
        ).fetchone()
        assert tuple(after[:3]) == before
        assert "ESPN denied" in after[3]
