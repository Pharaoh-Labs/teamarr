"""ESPN attempts reconcile against the wire boundary, with no live providers."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Barrier
from xml.etree import ElementTree

import httpx
import pytest

from teamarr.consumers.cache.refresh import CacheRefresher
from teamarr.consumers.event_group_processor import EventGroupProcessor
from teamarr.consumers.filler.event_filler import (
    EventFillerConfig,
    EventFillerGenerator,
    EventFillerOptions,
)
from teamarr.consumers.filler.generator import FillerGenerator
from teamarr.consumers.generation import run_full_generation
from teamarr.core.filler_types import FillerConfig, FillerType
from teamarr.core.types import EventStatus
from teamarr.database import get_db, init_db
from teamarr.providers import base_client
from teamarr.providers.espn import ESPNClient, ESPNProvider
from teamarr.services.league_mappings import LeagueMappingService
from teamarr.services.sports_data import SportsDataService
from teamarr.templates.context import GameContext, TeamChannelContext, TemplateContext
from teamarr.utilities import call_metrics as metrics
from tests.fakes import FakeCache

NFL = ("football", "nfl")


@pytest.fixture
def transport(monkeypatch):
    """Use the production HTTP client factory, replacing only the transport."""
    original = httpx.Client
    clients = []

    def install(respond):
        sends = []

        def record(request):
            sends.append(request)
            return respond(request)

        def make_client(**kwargs):
            client = original(**kwargs, transport=httpx.MockTransport(record))
            clients.append(client)
            return client

        monkeypatch.setattr(base_client.httpx, "Client", make_client)
        return sends

    monkeypatch.setattr(base_client, "_sleep", lambda _: None)
    monkeypatch.setattr(
        base_client,
        "_espn_forbidden",
        {host: base_client._ForbiddenCooldown(host) for host in base_client._espn_forbidden},
    )
    monkeypatch.setattr(base_client, "_cooldowns", {})
    metrics.reset()
    yield install
    for client in clients:
        client.close()
    metrics.reset()


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    init_db()
    monkeypatch.setattr(
        "teamarr.services.league_mappings._league_mapping_service", LeagueMappingService(get_db)
    )
    return get_db


def test_attempts_include_misses_retries_and_probes_but_not_cache_or_cooldown(
    transport, monkeypatch
):
    responses = iter([200, 404, 503, 200, 403, 200])
    sends = transport(lambda _: httpx.Response(next(responses), json={"events": []}))
    now = 1000
    monkeypatch.setattr(base_client, "_monotonic", lambda: now)
    client = ESPNClient(retry_count=2)
    score = "generation:fixture_lookup:nfl:scoreboard"
    season = "generation:fixture_lookup:sa20:scoreboard"
    with metrics.attempt_scope(metrics.Trigger.GENERATION) as attempts:
        assert client.get_scoreboard("nfl", sport_league=NFL) == {"events": []}
        assert attempts.snapshot() == {score: 1}
        with metrics.league_scope("SA20"):
            assert client.get_cricket_season("20542", 2026) == {"events": []}
            assert attempts.snapshot() == {score: 1, season: 1}
            assert client.get_cricket_season("20542", 2026) == {"events": []}
        assert len(sends) == sum(attempts.snapshot().values()) == 2
        assert metrics.failures_snapshot() == {}
        assert client.get_scoreboard("nfl", sport_league=NFL) == {"events": []}
        assert len(sends) == sum(attempts.snapshot().values()) == 4
        assert client.get_scoreboard("nfl", sport_league=NFL) is None  # 403
        assert client.get_scoreboard("nfl", sport_league=NFL) is None  # skip
        assert len(sends) == sum(attempts.snapshot().values()) == 5
        now += base_client.ESPN_FORBIDDEN_COOLDOWN_SECONDS
        assert client.get_scoreboard("nfl", sport_league=NFL) == {"events": []}  # probe

    assert attempts.snapshot() == {score: 5, season: 1}
    assert len(sends) == sum(attempts.snapshot().values()) == 6
    assert metrics.snapshot() == {"espn:scoreboard": 3}
    assert metrics.failures_snapshot() == {"espn:scoreboard:403": 1}
    assert metrics.suppressed_snapshot() == {"espn:scoreboard": 1}


def test_closed_client_fails_without_sending(transport):
    sends = transport(lambda _: httpx.Response(200, json={}))
    client = ESPNClient(retry_count=1)
    client._get_client().close()
    with metrics.attempt_scope(metrics.Trigger.GENERATION) as attempts:
        assert client.get_scoreboard("nfl", sport_league=NFL) is None
    assert attempts.snapshot() == {}
    assert not sends
    assert metrics.failures_snapshot() == {"espn:scoreboard:connection": 1}


def test_explicit_fetch_logs_bounded_rankings_and_conference_labels(transport, caplog):
    sends = transport(lambda _: httpx.Response(200, json={}))
    client = ESPNClient()

    @metrics.explicit_attempts
    def fetch():
        with metrics.consumer_scope(metrics.Consumer.TEAM_STATS):
            client.get_rankings("college-football", ("football", "college-football"))
        client.get_season_group_teams("football", "college-football", 2026, "458")

    with caplog.at_level("INFO", logger=metrics.__name__):
        fetch()
    assert len(sends) == 2
    assert caplog.messages == [
        "[ESPN] HTTP attempts: {'explicit_setup_refresh_preview:rankings:college-football:rankings'"
        ": 1, 'explicit_setup_refresh_preview:roster_discovery:college-football:teams': 1}"
    ]


def test_generation_worker_and_automatic_directory_workers_overlap(
    transport, monkeypatch, isolated_db
):
    barrier = Barrier(2)

    def respond(request):
        if request.url.path.endswith("/teams") or request.url.params.get("dates"):
            barrier.wait(timeout=5)
        return httpx.Response(200, json={"events": [], "sports": []})

    sends = transport(respond)
    client = ESPNClient()
    provider = ESPNProvider(client=client)
    monkeypatch.setattr(provider, "_get_sport_league_from_db", lambda _: NFL)
    refresher = CacheRefresher(isolated_db)

    def refresh(denied, progress_callback):
        refresher._discover_from_provider(provider, supported_leagues=["nfl"])
        return {"success": True}

    monkeypatch.setattr(refresher, "_refresh", refresh)
    with ThreadPoolExecutor(max_workers=2) as pool:
        with metrics.attempt_scope(metrics.Trigger.GENERATION) as generation:
            background = pool.submit(refresher.refresh, automatic=True)
            pool.submit(
                metrics.carry_attempt_context(client.get_scoreboard), "nfl", "20261208", NFL
            ).result(timeout=10)
            refresh_summary = background.result(timeout=10)

    assert generation.snapshot() == {"generation:fixture_lookup:nfl:scoreboard": 1}
    breakdown = refresh_summary["espn_http_attempts"]
    assert breakdown["automatic_directory_refresh:roster_discovery:nfl:teams"] == 1
    assert all(key.startswith("automatic_directory_refresh:roster_discovery:") for key in breakdown)
    assert len(sends) == 1 + refresh_summary["espn_http_attempts_total"]
    assert metrics.snapshot() == {"espn:scoreboard": 1}
    assert refresh_summary["provider_calls"] == {"espn:success": len(sends) - 1}


def _service(monkeypatch):
    provider = ESPNProvider()
    routes = {"nfl": NFL, "sa20": ("cricket", "20542")}
    monkeypatch.setattr(provider, "_get_sport_league_from_db", routes.get)
    monkeypatch.setattr(provider, "supports_league", routes.__contains__)
    monkeypatch.setattr("teamarr.services.sports_data._get_shared_cache", FakeCache)
    return SportsDataService(providers=[provider])


def _nfl_payloads(start=None):
    path = Path(__file__).parent / "fixtures" / "espn_nfl_summary_odds_reshape_2026.json"
    summary = json.loads(path.read_text())
    competition = summary["header"]["competitions"][0]
    start = start or datetime.now(UTC) + timedelta(hours=5)
    competition["date"] = start.isoformat()
    for competitor in competition["competitors"]:
        competitor["team"]["shortDisplayName"] = competitor["team"]["name"]
    event = {
        "id": competition["id"],
        "date": competition["date"],
        "name": "Fixture teams",
        "competitions": [competition],
    }
    return summary, event, start


def test_lifecycle_and_preview_share_one_summary(transport, monkeypatch):
    summary, raw, _ = _nfl_payloads()
    # A sparse box score still populates the shared get_event cache; the
    # optional preview will consult it rather than send a second request.
    summary.pop("lastFiveGames", None)
    sends = transport(lambda _: httpx.Response(200, json=summary))
    service = _service(monkeypatch)
    event = service._providers[0]._parse_event(raw, "nfl")
    assert event is not None
    with metrics.attempt_scope(metrics.Trigger.GENERATION) as attempts:
        refreshed = service.refresh_event_status(event)
        assert refreshed.id == event.id
        preview = service.enrich_event_preview(event)
        assert preview.id == event.id
    assert attempts.snapshot() == {"generation:lifecycle_status:nfl:summary": 1}
    assert len(sends) == 1


@pytest.fixture
def summary_case(transport, monkeypatch, isolated_db):
    summary, raw, start = _nfl_payloads(datetime(2026, 11, 16, 17, tzinfo=UTC))
    summary["header"]["competitions"][0]["status"]["type"] = {
        "name": "STATUS_FINAL",
        "state": "post",
        "completed": True,
    }

    def respond(request):
        assert request.url.path.endswith("/football/nfl/summary")
        assert request.url.params["event"] == raw["id"]
        return httpx.Response(200, json=summary)

    sends = transport(respond)
    service = _service(monkeypatch)
    event = service._providers[0]._parse_event(raw, "nfl")
    assert event is not None
    event = replace(event, status=EventStatus(state="in"))
    monkeypatch.setattr(
        "teamarr.consumers.event_group_processor.matching.now_user",
        lambda: start + timedelta(hours=1),
    )
    return service, event, sends


FINAL_ROW = {"condition": "is_final", "priority": 50, "template": "Refreshed final"}


def _render_event_postgame(service, event):
    end = event.start_time + timedelta(hours=3)
    programmes = (
        EventFillerGenerator(service)
        .generate_with_counts(
            event,
            "event",
            config=EventFillerConfig(pregame_enabled=False, postgame_rows=[FINAL_ROW]),
            options=EventFillerOptions(
                epg_start=end,
                epg_end=end + timedelta(hours=1),
                event_end_override=end,
            ),
        )
        .programmes
    )
    assert programmes
    assert {p.description for p in programmes} == {"Refreshed final"}


def _refresh_for_lifecycle(service, event, db):
    processor = EventGroupProcessor(db, service=service)
    with db() as conn:
        (match,) = processor._enrich_matched_events([{"event": event}], conn)
    assert match["event"].status.state == "final"


@pytest.mark.parametrize(
    "callers",
    [("filler",), ("lifecycle",), ("lifecycle", "filler"), ("filler", "lifecycle")],
    ids=["cold-event-filler", "cold-lifecycle", "shared-lifecycle-first", "shared-filler-first"],
)
def test_event_postgame_and_lifecycle_summary_attribution(summary_case, isolated_db, callers):
    service, event, sends = summary_case
    with metrics.attempt_scope(metrics.Trigger.GENERATION) as attempts:
        for caller in callers:
            if caller == "filler":
                _render_event_postgame(service, event)
            else:
                _refresh_for_lifecycle(service, event, isolated_db)
    consumer = "template_rendering" if callers[0] == "filler" else "lifecycle_status"
    breakdown = attempts.snapshot()
    assert breakdown == {f"generation:{consumer}:nfl:summary": 1}
    assert sum(breakdown.values()) == len(sends)


@pytest.mark.parametrize("filler_type", [FillerType.POSTGAME, FillerType.IDLE])
def test_cold_team_filler_summary_attribution(summary_case, filler_type):
    service, event, sends = summary_case
    context = TemplateContext(
        game_context=None,
        team_stats=None,
        team_config=TeamChannelContext(
            team_id=event.home_team.id,
            team_name=event.home_team.name,
            league=event.league,
            sport=event.sport,
        ),
        last_game=GameContext(
            event=event, is_home=True, team=event.home_team, opponent=event.away_team
        ),
    )
    start = event.start_time + timedelta(hours=3)
    with metrics.attempt_scope(metrics.Trigger.GENERATION) as attempts:
        programmes = FillerGenerator(service)._create_filler_programmes(
            start_dt=start,
            end_dt=start + timedelta(hours=1),
            filler_type=filler_type,
            context=context,
            config=FillerConfig(postgame_rows=[FINAL_ROW], idle_rows=[FINAL_ROW]),
            channel_id="team",
            logo_url=None,
        )
    assert programmes
    assert {p.description for p in programmes} == {"Refreshed final"}
    breakdown = attempts.snapshot()
    assert breakdown == {"generation:template_rendering:nfl:summary": 1}
    assert sum(breakdown.values()) == len(sends)


def test_franchise_summaries_have_distinct_leagues_and_the_cricket_panel_is_shared(
    transport,
    isolated_db,
):
    summary, _, start = _nfl_payloads()

    def respond(request):
        if request.url.path.endswith("/scorepanel"):
            return httpx.Response(200, json={"scores": []})
        return httpx.Response(200, json=summary)

    sends = transport(respond)
    provider = ESPNProvider(league_mapping_source=LeagueMappingService(isolated_db))
    with metrics.attempt_scope(metrics.Trigger.GENERATION) as attempts:
        for league, event_id in [("bbl", "987654"), ("sa20", "876543")]:
            event = provider.get_event(event_id, league)
            assert event and (event.id, event.league) == (event_id, league)
        assert provider.get_events("cricket-odi", start.date()) == []
        assert provider.get_events("cricket-t20i", start.date()) == []
    assert [request.url.path.split("/sports/")[1] for request in sends] == [
        "cricket/8044/summary",
        "cricket/21275/summary",
        "cricket/scorepanel",
    ]
    breakdown = attempts.snapshot()
    assert breakdown == {
        "generation:fixture_lookup:bbl:summary": 1,
        "generation:fixture_lookup:sa20:summary": 1,
        "generation:fixture_lookup:all:scorepanel": 1,
    }
    assert sum(breakdown.values()) == len(sends)


@pytest.mark.parametrize("with_nfl_team", [False, True], ids=["empty", "nfl"])
def test_cold_directory_refresh_still_reads_soccer(
    transport, monkeypatch, isolated_db, with_nfl_team
):
    """The refresh visits its provider directory even without any soccer consumers."""
    soccer_ref = "https://sports.core.api.espn.com/v2/sports/soccer/leagues/700"

    def respond(request):
        match request.url.path.rsplit("/", 1)[-1]:
            case "leagues":
                return httpx.Response(200, json={"items": [{"$ref": soccer_ref}]})
            case "700":
                return httpx.Response(200, json={"slug": "eng.1"})
            case "teams":
                return httpx.Response(200, json={"sports": []})
            case "scoreboard":
                return httpx.Response(200, json={"leagues": [{"name": "Fixture"}]})
        pytest.fail(f"Unrecorded request: {request.url}")

    if with_nfl_team:
        with isolated_db() as conn:
            conn.execute(
                "INSERT INTO teams (provider, provider_team_id, primary_league, sport, "
                "team_name, channel_id, active) "
                "VALUES ('espn', '33', 'nfl', 'football', 'Baltimore', 'nfl', 1)"
            )
    sends = transport(respond)
    provider = ESPNProvider()
    monkeypatch.setattr(provider, "get_supported_leagues", lambda: [])
    monkeypatch.setattr(
        "teamarr.consumers.cache.refresh.ProviderRegistry.get_all", lambda: [provider]
    )
    refresher = CacheRefresher(isolated_db)
    monkeypatch.setattr(refresher, "refresh_race_feeds", lambda: {})
    monkeypatch.setattr(refresher, "refresh_conferences", lambda: 0)
    monkeypatch.setattr(refresher, "_get_league_metadata", lambda _: None)
    result = refresher.refresh(automatic=True)
    assert result["success"], result["error"]
    assert result["espn_http_attempts_total"] == len(sends) == 4
    assert result["espn_http_attempts"] == {
        "automatic_directory_refresh:roster_discovery:all:leagues": 2,
        "automatic_directory_refresh:roster_discovery:eng.1:teams": 1,
        "automatic_directory_refresh:roster_discovery:eng.1:scoreboard": 1,
    }


@pytest.mark.parametrize("leagues", [(), ("nfl",), ("nfl", "sa20")], ids=["empty", "nfl", "mixed"])
def test_recorded_generation(transport, monkeypatch, isolated_db, tmp_path, leagues):
    # Keep the cricket lookahead from crossing a calendar-year boundary.
    class CricketDate(date):
        @classmethod
        def today(cls):
            return cls(2026, 7, 1)

    monkeypatch.setattr("teamarr.providers.espn.cricket.date", CricketDate)
    summary, event, start = _nfl_payloads()

    def respond(request):
        path = request.url.path
        if path.endswith("/cricket/20542/scoreboard"):
            return httpx.Response(
                404 if "season" in request.url.params else 200, json={"events": []}
            )
        if path.endswith("/nfl/scoreboard"):
            dates = request.url.params.get("dates", "")
            day = start.strftime("%Y%m%d")
            bounds = dates.split("-")
            events = [event] if bounds[0] <= day <= bounds[-1] else []
            return httpx.Response(200, json={"events": events})
        if path.endswith("/schedule"):
            return httpx.Response(200, json={"events": []})
        if path.endswith("/summary"):
            return httpx.Response(200, json=summary)
        if "/nfl/teams/" in path:
            return httpx.Response(200, json={"team": {"record": {"items": []}}})
        pytest.fail(f"Unrecorded request: {request.url}")

    sends = transport(respond)
    service = _service(monkeypatch)
    monkeypatch.setattr("teamarr.consumers.generation.create_default_service", lambda: service)
    output = tmp_path / "fixture.xml"
    with isolated_db() as conn:
        conn.execute("UPDATE settings SET epg_output_path = ?", (str(output),))
        conn.execute(
            "INSERT INTO templates (name, template_type, title_format) "
            "VALUES ('fixture', 'team', 'Fixture game')"
        )
        template_id = conn.execute("SELECT id FROM templates WHERE name = 'fixture'").fetchone()[0]
        for league in leagues:
            conn.execute(
                "INSERT INTO teams (provider, provider_team_id, primary_league, sport, "
                "team_name, channel_id, template_id, active) VALUES ('espn', ?, ?, ?, ?, ?, ?, 1)",
                (
                    "33",
                    league,
                    "football" if league == "nfl" else "cricket",
                    league,
                    league,
                    template_id,
                ),
            )

    result = run_full_generation(isolated_db)
    assert result.success, result.error
    with isolated_db() as conn:
        extra = json.loads(
            conn.execute(
                "SELECT extra_metrics FROM processing_runs WHERE id = ?",
                (result.run_id,),
            ).fetchone()[0]
        )
    breakdown = extra["espn_http_attempts"]
    assert extra["espn_http_attempts_total"] == sum(breakdown.values()) == len(sends)
    if not leagues:
        assert breakdown == {}
        assert result.programmes_total == 0
    else:
        assert breakdown["generation:fixture_lookup:nfl:scoreboard"] >= 1
        assert breakdown["generation:template_preview:nfl:summary"] == 1
        assert breakdown["generation:team_stats:nfl:teams"] == 2
        assert {key.split(":")[2] for key in breakdown} == set(leagues)
        assert len(ElementTree.parse(output).findall("./programme[title='Fixture game']")) == 1
        # The two fixture season misses were always invisible to the dashboard.
        misses = 2 if "sa20" in leagues else 0
        assert extra["provider_calls_total"] == len(sends) - misses
        assert extra["provider_call_failures"] == {}
