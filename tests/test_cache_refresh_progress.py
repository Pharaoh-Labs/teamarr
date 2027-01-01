"""Cache refresh lifecycle and progress tests."""

import time
from datetime import UTC, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import httpx

from teamarr.api import cache_refresh_status
from teamarr.api.cache_refresh import start_cache_refresh
from teamarr.consumers.cache.refresh import CacheRefresher
from teamarr.providers.espn.client import ESPNClient
from teamarr.providers.espn.provider import ESPNProvider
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
    monkeypatch.setattr(CacheRefresher, "refresh_race_feeds", lambda *_: {})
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
        def refresh(self, progress_callback, *, automatic):
            assert not automatic
            progress_callback("Fetching espn: 2/4 leagues", 50)
            refresh_started.set()
            assert allow_completion.wait(timeout=1)
            return RefreshResult(
                leagues_added=4,
                teams_added=12,
                duration_seconds=0.1,
                espn_http_attempts={"explicit_setup_refresh_preview:roster_discovery:nfl:teams": 1},
                espn_http_attempts_total=1,
            )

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
        "espn_http_attempts": {"explicit_setup_refresh_preview:roster_discovery:nfl:teams": 1},
        "espn_http_attempts_total": 1,
    }
    assert reloaded


def test_startup_skips_fresh_populated_cache_but_not_stale_or_empty(db_factory, monkeypatch):
    refresher = CacheRefresher(db_factory)
    refresher._update_meta(1, 1, 1, None)
    with db_factory() as conn:
        conn.execute(
            "INSERT INTO team_cache(team_name, provider, provider_team_id, league, sport) "
            "VALUES ('Test','espn','1','eng.1','soccer')"
        )
        conn.commit()
    # Deny worker admission so we can observe requests without starting any refresh.
    admit = Mock(return_value=False)
    monkeypatch.setattr("teamarr.api.cache_refresh.start_refresh", admit)
    start_cache_refresh(db_factory, if_needed=True)
    admit.assert_not_called()
    start_cache_refresh(db_factory)  # manual
    admit.assert_called_once()
    with db_factory() as conn:
        conn.execute("UPDATE cache_meta SET last_full_refresh=datetime('now','-2 days')")
        conn.commit()
    assert not refresher.needs_refresh(7)
    start_cache_refresh(db_factory, if_needed=True)
    assert admit.call_count == 2
    refresher._update_meta(1, 1, 1, None)
    with db_factory() as conn:
        conn.execute("DELETE FROM team_cache")
        conn.commit()
    start_cache_refresh(db_factory, if_needed=True)
    assert admit.call_count == 3


def test_discovery_reuses_slugs_and_labels_across_refreshers(db_factory):
    client = Mock(spec=ESPNClient)
    client.get_soccer_leagues.return_value = {"items": [{"$ref": "ref"}]}
    client.get_soccer_league_slug.return_value = "test.1"
    provider = ESPNProvider(client=client)
    provider.get_league_teams = Mock(return_value=[])
    first = CacheRefresher(db_factory)
    assert first._fetch_espn_soccer_league_slugs(client) == ["test.1"]
    with db_factory() as conn:
        conn.execute(
            "INSERT INTO league_cache(league_slug,provider,sport,league_name,logo_url) "
            "VALUES ('test.1','espn','soccer','League','logo')"
        )
        conn.commit()
    second = CacheRefresher(db_factory)
    assert second._fetch_espn_soccer_league_slugs(client) == ["test.1"]
    client.get_soccer_leagues.assert_called_once()
    leagues, _ = second._discover_from_provider(provider, supported_leagues=["test.1"])
    assert (leagues[0]["league_name"], leagues[0]["logo_url"]) == ("League", "logo")
    client.get_league_info.assert_not_called()
    with db_factory() as conn:
        conn.execute("UPDATE service_cache SET expires_at=datetime('now','-2 days')")
        conn.execute("UPDATE league_cache SET logo_url=NULL WHERE league_slug='test.1'")
        conn.commit()
    second._fetch_espn_soccer_league_slugs(client)
    client.get_league_info.return_value = {"name": "New name", "logo_url": "new logo"}
    leagues, _ = second._discover_from_provider(provider, supported_leagues=["test.1"])
    assert (leagues[0]["league_name"], leagues[0]["logo_url"]) == ("League", "new logo")
    assert client.get_soccer_leagues.call_count == 2
    client.get_league_info.assert_called_once()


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
    espn = ESPNClient()
    provider = ESPNProvider(client=espn)
    monkeypatch.setattr(provider, "get_supported_leagues", lambda: [])
    monkeypatch.setattr(
        "teamarr.consumers.cache.refresh.ProviderRegistry.get_all", lambda: [provider]
    )
    saved = []
    monkeypatch.setattr(refresher, "_save_cache", lambda *args: saved.append(args))
    monkeypatch.setattr(refresher, "refresh_conferences", lambda: 0)
    monkeypatch.setattr(refresher, "refresh_race_feeds", lambda: {})
    monkeypatch.setattr(refresher, "_refresh_soccer_team_leagues", lambda: 0)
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
        first = refresher.refresh()
        assert not first["success"]
        assert first["provider_calls"] == {"espn:success": 1, "espn:failure:403": 1}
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
        assert "saved complete leagues" in after[3]


def test_conferences_skip_recent_trees_and_retry_old_ones(db_factory, monkeypatch):
    client = Mock(spec=ESPNClient)
    provider = ESPNProvider(client=client)
    monkeypatch.setattr("teamarr.consumers.cache.refresh.ProviderRegistry.get", lambda _: provider)
    refresher = CacheRefresher(db_factory)
    monkeypatch.setattr(refresher, "CONFERENCE_LEAGUES", {"cfb": ("football", "college", ("80",))})
    fetch = Mock(return_value=[{"key": "1", "name": "Test", "team_ids": ["2"]}])
    monkeypatch.setattr(refresher, "_fetch_conference_tree", fetch)
    assert refresher.refresh_conferences() == 1
    assert fetch.call_args.args[0] is client
    assert refresher.refresh_conferences() == 0
    fetch.assert_called_once()
    with db_factory() as conn:
        conn.execute("UPDATE provider_group_cache SET last_refreshed=datetime('now','-8 days')")
    fetch.side_effect = ValueError("Incomplete conference roster")
    assert refresher.refresh_conferences() == 0
    with db_factory() as conn:
        assert conn.execute("SELECT group_name FROM provider_group_cache").fetchone()[0] == "Test"
    fetch.side_effect = None
    assert refresher.refresh_conferences() == 1
    assert fetch.call_count == 3


def _populate(db_factory):
    with db_factory() as conn:
        conn.execute(
            "INSERT INTO team_cache(team_name, provider, provider_team_id, league, sport) "
            "VALUES ('Test','espn','1','eng.1','soccer')"
        )
        conn.commit()


def test_incomplete_refresh_is_not_retried_every_tick(db_factory):
    """A refresh that failed or saved only part never advances last_full_refresh,
    so the hourly tick repeated the whole refresh for as long as ESPN refused (#1329)."""
    refresher = CacheRefresher(db_factory)
    refresher._update_meta(1, 1, 1, None)
    _populate(db_factory)
    with db_factory() as conn:
        conn.execute("UPDATE cache_meta SET last_full_refresh=datetime('now','-2 days')")
        conn.commit()
    assert refresher.needs_refresh(1)

    refresher._update_meta(0, 0, 1, "Provider reads were denied or incomplete")
    assert not refresher.needs_refresh(1)

    hours = CacheRefresher.FAILED_REFRESH_RETRY_HOURS
    with db_factory() as conn:
        conn.execute(
            "UPDATE cache_meta SET last_refresh_attempt=?",
            ((datetime.now(UTC) - timedelta(hours=hours, minutes=1)).isoformat(),),
        )
        conn.commit()
    assert refresher.needs_refresh(1)

    # An empty cache is never held back: nothing works without it.
    refresher._update_meta(0, 0, 1, "still refused")
    assert not refresher.needs_refresh(1)
    with db_factory() as conn:
        conn.execute("DELETE FROM team_cache")
        conn.execute("DELETE FROM league_cache")
        conn.commit()
    assert refresher.needs_refresh(1)


def test_restart_on_another_version_refreshes_a_fresh_cache(db_factory, monkeypatch):
    """A release can add leagues; their teams used to arrive with the restart (#1329)."""
    refresher = CacheRefresher(db_factory)
    refresher._update_meta(1, 1, 1, None)
    _populate(db_factory)
    assert not refresher.needs_refresh(1)

    monkeypatch.setattr("teamarr.consumers.cache.refresh.VERSION", "9.9.9")
    assert refresher.needs_refresh(1)
    # An incomplete refresh on the new version leaves the upgrade owed one...
    refresher._update_meta(0, 0, 1, "refused")
    with db_factory() as conn:
        assert conn.execute("SELECT last_refresh_version FROM cache_meta").fetchone()[0] != "9.9.9"
    # ...and a complete one settles it.
    refresher._update_meta(1, 1, 1, None)
    assert not refresher.needs_refresh(1)


def test_one_unreadable_soccer_league_does_not_abandon_the_refresh(db_factory, monkeypatch):
    """A slug that fails without a 403 raised out of discovery and nothing was saved
    for any provider (#1329). It is a partial refresh over the known leagues."""
    call_metrics.reset()
    refresher = CacheRefresher(db_factory=db_factory)
    refresher._update_meta(23, 420, 1, None)
    with db_factory() as conn:
        conn.execute("DELETE FROM league_cache WHERE provider='espn'")
        conn.execute(
            "INSERT INTO league_cache(league_slug, provider, league_name, sport) "
            "VALUES ('eng.1','espn','Premier League','soccer')"
        )
        conn.commit()
    espn = ESPNClient()
    provider = ESPNProvider(client=espn)
    monkeypatch.setattr(provider, "get_supported_leagues", lambda: [])
    monkeypatch.setattr(
        "teamarr.consumers.cache.refresh.ProviderRegistry.get_all", lambda: [provider]
    )
    visited = []

    def fetch(provider, progress, leagues):
        visited.extend(leagues)
        return [], []

    monkeypatch.setattr(refresher, "_discover_from_provider", fetch)
    saved = []
    monkeypatch.setattr(refresher, "_save_cache", lambda *args: saved.append(args))
    monkeypatch.setattr(refresher, "refresh_conferences", lambda: 0)
    monkeypatch.setattr(refresher, "refresh_race_feeds", lambda: {})
    monkeypatch.setattr(refresher, "_refresh_soccer_team_leagues", lambda: 0)
    requests = []

    def respond(request):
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
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(respond)) as http:
        espn._client = http
        result = refresher.refresh()

    assert not result["success"]
    assert "saved complete leagues" in result["error"]
    assert visited == ["eng.1"]  # the league already known is still visited
    assert len(saved) == 1
    with db_factory() as conn:
        last_full, attempt = conn.execute(
            "SELECT last_full_refresh, last_refresh_attempt FROM cache_meta WHERE id=1"
        ).fetchone()
    assert attempt and attempt >= last_full
