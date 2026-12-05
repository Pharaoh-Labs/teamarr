"""Per-run provider fetch-count regression guard (#285, teamarr-ddpi.5).

Call-volume regressions ship silently: #254's per-event refetch made 2,027
summary calls per run instead of ~289, and the pre-t82y miss storms fired
2,900+ serial 404s for one dead event id — both passed every functional test
because nothing pins HOW MANY provider calls a code path may make. These
tests pin the service-layer dedup seams at the provider-call level, so
reintroducing that bug class fails CI instead of hiding as a performance
cliff.

The pins are exact (== not <=): a legitimate change to fetch behavior should
consciously update the expected count, not slide past a loose bound.
"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
from time import sleep
from unittest.mock import MagicMock

import pytest

from teamarr.core.types import Event, EventStatus, Team, TeamStats, TemplateConfig
from teamarr.services.sports_data import SportsDataService
from tests.fakes import FakeCache


def _team(team_id: str, name: str, abbr: str) -> Team:
    # All identity fields populated so _enrich_event_teams takes its early
    # return instead of falling through to the team_cache DB backfill.
    return Team(
        id=team_id,
        provider="espn",
        name=name,
        short_name=name,
        abbreviation=abbr,
        league="nfl",
        sport="football",
    )


def _event(event_id: str) -> Event:
    return Event(
        id=event_id,
        provider="espn",
        name=f"Game {event_id}",
        short_name=f"G{event_id}",
        league="nfl",
        sport="football",
        start_time=datetime(2026, 7, 8, 20, 0, tzinfo=UTC),
        home_team=_team("1", "Team A", "TA"),
        away_team=_team("2", "Team B", "TB"),
        status=EventStatus(state="in"),
    )


def _service(provider: MagicMock) -> SportsDataService:
    provider.supports_league.return_value = True
    service = SportsDataService(providers=[provider])
    service._cache = FakeCache()
    return service


@pytest.mark.parametrize(
    ("sport", "league", "team_id"),
    [
        ("football", "nfl", ""),
        ("football", "nfl", "player_1"),
        ("football", "nfl", "event_1"),
        ("football", "nfl", "tournament_1"),
        ("hockey", "olympics-mens-ice-hockey", "1"),
        ("mma", "ufc", "1"),
        ("boxing", "boxing", "1"),
        ("racing", "f1", "1"),
        ("tennis", "atp", "1"),
        ("golf", "pga", "1"),
        ("cricket", "odi", "1"),
    ],
)
def test_no_team_stats_for_unsupported_competitors(monkeypatch, sport, league, team_id):
    from teamarr.providers.espn.provider import ESPNProvider
    from teamarr.templates.context_builder import ContextBuilder

    provider = ESPNProvider(client=MagicMock())
    monkeypatch.setattr(provider, "_get_sport_league_from_db", lambda lg: (sport, lg))
    assert provider.get_team_stats(team_id, league) is None
    provider._client.get_team.assert_not_called()

    base = _event("1")
    event = replace(
        base,
        league=league,
        sport=sport,
        home_team=replace(base.home_team, id=team_id),
        away_team=replace(base.away_team, id=team_id),
    )
    service = MagicMock()
    service.enrich_event_preview.return_value = event
    ContextBuilder(service).build_for_event(event, team_id, league)
    service.get_team_stats.assert_not_called()


def test_stats_misses_coalesce_by_team_and_rankings_by_league():
    provider = MagicMock()
    service = SportsDataService(providers=[provider])
    # Exercise the real per-key locks without touching persistent cache entries.
    cache = FakeCache()
    cache.lock_key = service._cache.lock_key
    service._cache = cache
    gate = Barrier(8)

    def stats(team_id, league):
        sleep(0.02)  # overlap provider reads if single-flight regresses
        return TeamStats(record="7-1")

    def rankings(league):
        sleep(0.02)
        return {"A": 4, "B": 7}

    provider.get_team_stats.side_effect = stats
    provider.get_rankings.side_effect = rankings
    league = "test-stats-fanout"

    def read(team_id):
        gate.wait(timeout=5)
        return service.get_team_stats(team_id, league).rank

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(read, ["A", "B"] * 4)) == [4, 7] * 4
    assert provider.get_team_stats.call_count == 2
    provider.get_rankings.assert_called_once_with(league)


def test_team_programme_builds_only_visible_context_but_keeps_full_schedule(monkeypatch):
    from teamarr.consumers.team_epg import TeamEPGGenerator, TeamEPGOptions

    now = _event("now").start_time
    monkeypatch.setattr("teamarr.consumers.team_epg.now_user", lambda: now)
    games = [
        replace(_event(str(days)), start_time=now + timedelta(days=days))
        for days in (-4, -2, 0, 4, 8)
    ]
    service = MagicMock()
    service.get_team_schedule.return_value = games
    generator = TeamEPGGenerator(service)
    build = MagicMock()
    monkeypatch.setattr(generator._context_builder, "build_for_event", build)
    monkeypatch.setattr(generator, "_event_to_programme", MagicMock(return_value=None))
    filler = MagicMock(return_value=[])
    monkeypatch.setattr(generator, "_generate_fillers", filler)
    options = TeamEPGOptions(output_days_ahead=1, template=TemplateConfig("", "", ""))
    generator.generate("1", "nfl", "ch", "Team A", options=options)
    assert build.call_count == 1
    context = build.call_args.kwargs
    assert (context["last_event"], context["event"], context["next_event"]) == tuple(games[1:4])
    assert filler.call_args.kwargs["events"] == games


class TestEventRefreshFanout:
    """refresh_event_status: the #254 seam.

    One event is matched to many channels and re-checked by the filler, so a
    single generation run refreshes the same event dozens-to-hundreds of
    times. The coalesce marker must absorb that fan-out into one provider
    fetch per event per window.
    """

    def test_repeated_refreshes_of_one_event_fetch_once(self):
        provider = MagicMock()
        provider.get_event.return_value = _event("100")
        service = _service(provider)

        event = _event("100")
        for _ in range(50):
            refreshed = service.refresh_event_status(event)
            assert refreshed.status is not None

        assert provider.get_event.call_count == 1

    def test_fanout_scales_with_events_not_channels(self):
        """5 events x 30 channels each -> 5 fetches, not 150 (the #254 shape)."""
        provider = MagicMock()
        provider.get_event.side_effect = lambda event_id, league: _event(event_id)
        service = _service(provider)

        events = [_event(str(i)) for i in range(5)]
        # Interleave like the per-channel matching pass does (channel-major,
        # not event-major) so the pin covers the real access pattern.
        for _channel in range(30):
            for event in events:
                service.refresh_event_status(event)

        assert provider.get_event.call_count == len(events)

    def test_revalidation_across_runs_and_kickoff(self, monkeypatch):
        now = datetime(2026, 7, 8, 20, tzinfo=UTC)
        monkeypatch.setattr("teamarr.services.sports_data.now_utc", lambda: now)
        events = {
            name: replace(
                _event(name),
                start_time=now + timedelta(hours=hours),
                status=EventStatus(state=state),
            )
            for name, hours, state in [
                ("far", 48, "scheduled"),
                ("near", 1, "scheduled"),
                ("overdue", -6, "scheduled"),
                ("live", -1, "live"),
                ("final", -72, "final"),
            ]
        }
        provider = MagicMock()
        provider.get_event.side_effect = lambda eid, _: events[eid]
        service = _service(provider)
        for event in events.values():
            service.refresh_event_status(event)
        provider.get_event.reset_mock()
        now += timedelta(hours=1)
        for event in events.values():
            service.refresh_event_status(event)
        assert [call.args[0] for call in provider.get_event.call_args_list] == [
            "near",
            "overdue",
            "live",
        ]
        # Ordinary summary readers share the policy, including late corrections.
        now += timedelta(hours=24)
        events["final"] = replace(events["final"], home_score=3)
        assert service.get_event("final", "nfl").home_score == 3
        service.refresh_event_status(events["far"])
        now = events["far"].start_time - timedelta(minutes=10)
        service.refresh_event_status(events["far"])
        now += timedelta(minutes=11)
        events["far"] = replace(events["far"], status=EventStatus(state="live"))
        assert service.refresh_event_status(events["far"]).status.state == "live"


def test_group_filters_before_fetch_and_keeps_open_segment_fresh(db_factory, monkeypatch):
    from teamarr.consumers.event_group_processor import EventGroupProcessor
    from teamarr.consumers.lifecycle import StreamProcessResult
    from teamarr.consumers.lifecycle.timing import ChannelLifecycleManager
    from teamarr.consumers.matching.matcher import BatchMatchResult
    from teamarr.database.groups import create_group, get_group
    from teamarr.database.settings import update_team_filter_settings
    from teamarr.services.stream_filter import FilterResult

    now = datetime(2026, 7, 8, 20, tzinfo=UTC)
    monkeypatch.setattr("teamarr.consumers.event_group_processor.matching.now_user", lambda: now)
    clock = ChannelLifecycleManager(create_timing="before_event", delete_timing="after_event")
    proc = EventGroupProcessor(db_factory, service=MagicMock())
    lifecycle = MagicMock()
    lifecycle._timing_manager = clock
    lifecycle._resolve_event_template.return_value = None
    monkeypatch.setattr(proc, "_get_lifecycle_service", lambda: lifecycle)
    events = [
        replace(_event(key), start_time=now + timedelta(hours=hours))
        for key, hours in [("near", 0), ("far", 24), ("past", -48), ("open", -48), ("team", 0)]
    ]
    events[-1] = replace(events[-1], home_team=_team("99", "Excluded", "EXC"))
    matches = [{"event": e, "stream": {"id": i + 1, "name": e.id}} for i, e in enumerate(events)]
    monkeypatch.setattr(proc, "_fetch_streams", lambda _: [m["stream"] for m in matches])
    monkeypatch.setattr(
        proc,
        "_filter_streams",
        lambda streams, _: (
            streams,
            FilterResult(total_input=len(streams), passed_count=len(streams)),
        ),
    )
    monkeypatch.setattr(proc, "_match_streams", lambda *a, **kw: BatchMatchResult())
    monkeypatch.setattr(proc, "_build_matched_stream_list", lambda *a, **kw: matches)
    monkeypatch.setattr(proc, "_process_channels", lambda *a, **kw: StreamProcessResult())
    monkeypatch.setattr(proc, "_generate_xmltv", lambda *a: ("", 0, 0, 0, 0))
    proc._service.refresh_event_status.side_effect = lambda event: event
    with db_factory() as conn:
        gid = create_group(conn, name="Window", leagues=["nfl"])
        update_team_filter_settings(
            conn,
            enabled=True,
            mode="exclude",
            exclude_teams=[{"provider": "espn", "team_id": "99", "league": "nfl"}],
        )
        conn.execute(
            "INSERT INTO managed_channels(event_id, segment, event_provider, tvg_id, channel_name) "
            "VALUES ('open-race', 'race', 'espn', 'test', 'open')"
        )
        conn.commit()
        group = get_group(conn, gid)
        result = proc._process_group_internal(conn, group, now.date())
        assert not result.errors
        assert result.filtered_team == 1
        assert {c.args[0].id for c in proc._service.refresh_event_status.call_args_list} == {
            "near",
            "open",
        }
        # The next run sees the retired channel; the far event enters its window.
        conn.execute("UPDATE managed_channels SET deleted_at=CURRENT_TIMESTAMP WHERE tvg_id='test'")
        now += timedelta(days=1)
        proc._service.refresh_event_status.reset_mock()
        assert not proc._process_group_internal(conn, group, now.date()).errors
        assert [c.args[0].id for c in proc._service.refresh_event_status.call_args_list] == ["far"]


class TestScoreboardFanout:
    """get_events: the per-(league, date) seam PR #261 extends.

    One ``get_events`` call spans three provider-day buckets (D-1, D, D+1)
    since #601 — a day-bucketed API can't return the ±1-day superset the
    date seam filters. The budget that matters is that repeats stay flat and
    neighbouring dates reuse buckets, not that the constant is 1.
    """

    def test_repeated_get_events_fetch_once(self):
        provider = MagicMock()
        provider.get_events.return_value = [_event("100")]
        service = _service(provider)

        for _ in range(10):
            events = service.get_events("nfl", date(2026, 7, 8))
            assert len(events) == 1

        # 3 buckets, fetched once each — flat in the number of repeats.
        assert provider.get_events.call_count == 3

    def test_empty_slate_is_cached(self):
        """A no-games day must cache the empty list, not re-poll the provider."""
        provider = MagicMock()
        provider.get_events.return_value = []
        service = _service(provider)

        for _ in range(10):
            assert service.get_events("nfl", date(2026, 7, 8)) == []

        assert provider.get_events.call_count == 3

    def test_distinct_dates_fetch_separately(self):
        """Sanity: the cache key includes the date — dedup must not over-merge."""
        provider = MagicMock()
        provider.get_events.return_value = [_event("100")]
        service = _service(provider)

        service.get_events("nfl", date(2026, 7, 8))
        service.get_events("nfl", date(2026, 7, 9))

        # {7,8,9} then {8,9,10}: only the 10th is new, so consecutive days
        # cost one bucket each after the first — the fan-out amortizes away.
        assert provider.get_events.call_count == 4
