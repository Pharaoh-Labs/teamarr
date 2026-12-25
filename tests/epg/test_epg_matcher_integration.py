"""Integration tests for the EPG path in StreamMatcher (teamarr-183.4).

We exercise the EPG-specific orchestration methods (_match_via_epg,
_reconcile_epg) on a matcher built with no service/DB, patching the shared
routing. This isolates the EPG logic: category gating, EPG/window tagging,
fan-out, and reconciliation.
"""

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from teamarr.consumers.matching.classifier import ClassifiedStream, StreamCategory
from teamarr.consumers.matching.epg_index import EPGProgramIndex
from teamarr.consumers.matching.matcher import MatchedStreamResult, StreamMatcher
from teamarr.consumers.matching.normalizer import normalize_stream
from teamarr.consumers.matching.result import (
    ExcludedReason,
    FailedReason,
    MatchMethod,
    MatchOutcome,
)
from teamarr.core.types import Event, EventStatus, Team
from teamarr.dispatcharr.types import DispatcharrProgram
from tests.fakes import make_stream_matcher, make_team_matcher

BASE = datetime(2026, 6, 1, 18, tzinfo=UTC)


def _prog(
    title="MLB Baseball", sub="Chicago Cubs at St. Louis Cardinals", cats=(), start=BASE, end=None
):
    return DispatcharrProgram.from_api(
        {
            "id": 1,
            "tvg_id": "espn",
            "title": title,
            "sub_title": sub,
            "start_time": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_time": (end or start + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "epg_source": "ext",
            "custom_properties": {"categories": list(cats)} if cats else {},
        }
    )


def _bare_matcher(index, team_streams_enabled=True, racing_leagues=()):
    """A StreamMatcher with only the fields the EPG methods touch."""
    return make_stream_matcher(
        leagues=racing_leagues,
        league_event_types={lg: "event" for lg in racing_leagues},
        league_sports={lg: "racing" for lg in racing_leagues},
        team_streams_enabled=team_streams_enabled,
        epg_index=index,
    )


def _matched_outcome(event_id="e1", start=None):
    event = SimpleNamespace(league="mlb", id=event_id, start_time=start, short_name="x")
    return MatchOutcome.matched(MatchMethod.FUZZY, event=event, confidence=0.9)


def _route_one(classified, sid, td, anchor_dt=None):
    """Fake _route_to_outcomes: one matched event, id keyed to the program title
    so distinct programs (distinct matchups) produce distinct events (no dedup)."""
    return [_matched_outcome(event_id=classified.normalized.original)]


# ============================================================= _match_via_epg


def test_match_via_epg_tags_method_and_window(monkeypatch):
    index = EPGProgramIndex({"espn": [_prog()]})
    m = _bare_matcher(index)
    monkeypatch.setattr(m, "_route_to_outcomes", _route_one)
    # passthrough: return the (now-tagged) outcome so we can assert on it
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    out = m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))
    assert len(out) == 1
    assert out[0].match_method == MatchMethod.EPG
    assert out[0].epg_program_start == BASE
    assert out[0].epg_program_end == BASE + timedelta(hours=3)
    # Exception keywords read the programme, not the stream name (#829).
    assert out[0].epg_program_title == "MLB Baseball | Chicago Cubs at St. Louis Cardinals"


def test_match_via_epg_passes_program_start_as_anchor(monkeypatch):
    # bead t5e: each program is matched with its OWN broadcast instant as the
    # anchor (not the generation target_date), so the matcher can gate candidate
    # events to the live occurrence and exclude encores / the wrong night.
    n1 = datetime(2026, 6, 1, 23, tzinfo=UTC)
    n2 = datetime(2026, 6, 3, 23, tzinfo=UTC)
    progs = [
        _prog(sub="Chicago Cubs at St. Louis Cardinals", start=n1),
        _prog(sub="Los Angeles Lakers at Boston Celtics", start=n2),
    ]
    index = EPGProgramIndex({"espn": progs})
    m = _bare_matcher(index)
    anchors = []

    def fake_route(classified, sid, td, anchor_dt=None):
        anchors.append(anchor_dt)
        return [_matched_outcome(event_id=classified.normalized.original)]

    monkeypatch.setattr(m, "_route_to_outcomes", fake_route)
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)
    m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))

    assert anchors == [progs[0].start_dt, progs[1].start_dt]


@pytest.fixture
def brentford_arsenal():
    return Event(
        id="brentford-arsenal",
        provider="espn",
        name="Arsenal at Brentford",
        short_name="ARS @ BRE",
        league="eng.1",
        sport="soccer",
        start_time=datetime(2026, 12, 2, 20, 15, tzinfo=UTC),
        status=EventStatus(state="scheduled"),
        home_team=Team(
            id="bre",
            provider="espn",
            name="Brentford",
            short_name="Brentford",
            abbreviation="BRE",
            league="eng.1",
            sport="soccer",
        ),
        away_team=Team(
            id="ars",
            provider="espn",
            name="Arsenal",
            short_name="Arsenal",
            abbreviation="ARS",
            league="eng.1",
            sport="soccer",
        ),
    )


@pytest.mark.parametrize(
    ("guide_start_hm", "guide_end_hm", "subtitle", "matched"),
    [
        pytest.param((18, 0), (23, 15), "Brentford v Arsenal", True, id="epg-guru-long-slot"),
        pytest.param((19, 30), (20, 0), "Brentford v Arsenal", True, id="legacy-tolerance"),
        pytest.param((18, 0), (20, 15), "Brentford v Arsenal", False, id="kickoff-at-slot-end"),
        pytest.param((18, 0), (20, 0), "Brentford v Arsenal", False, id="kickoff-after-slot"),
        pytest.param((23, 15), (23, 59), "Brentford v Arsenal", False, id="unlabelled-replay"),
        pytest.param((18, 0), (23, 15), "Brentford", False, id="one-team-long-slot"),
        pytest.param((19, 30), (20, 0), "Brentford", True, id="one-team-legacy-tolerance"),
    ],
)
@pytest.mark.parametrize("leagues", [("eng.1",), ("eng.1", "eng.2")], ids=["single", "multi"])
def test_match_via_epg_checks_kickoff_against_live_slot(
    guide_start_hm, guide_end_hm, subtitle, matched, leagues, brentford_arsenal
):
    event = brentford_arsenal
    kickoff = event.start_time
    start = kickoff.replace(hour=guide_start_hm[0], minute=guide_start_hm[1])
    end = kickoff.replace(hour=guide_end_hm[0], minute=guide_end_hm[1])
    program = _prog(
        title="Live: Premier League",
        sub=subtitle,
        cats=("Sports event",),
        start=start,
        end=end,
    )
    matcher = make_stream_matcher(leagues=leagues, epg_index=EPGProgramIndex({"espn": [program]}))
    service = Mock()
    service.get_provider_name.return_value = "espn"
    service.get_events.side_effect = lambda league, day, **_: (
        [event] if (league, day) == (event.league, kickoff.date()) else []
    )
    matcher._team_matcher = make_team_matcher(service=service, cache=Mock())
    matcher._prefetched_events = {"eng.1": [event]}

    results = matcher._match_via_epg(100, "Sky Sports Ultra HD 2", "espn", kickoff.date())

    if matched:
        (result,) = results
        assert result.event == event
        assert result.match_method == MatchMethod.EPG
        assert (result.epg_program_start, result.epg_program_end) == (start, end)
    else:
        assert results == []


def test_long_epg_slot_keeps_existing_match_when_another_fixture_starts_later(brentford_arsenal):
    late = brentford_arsenal
    guide_start = late.start_time - timedelta(minutes=135)
    early = replace(
        late,
        id="early",
        start_time=guide_start + timedelta(minutes=30),
        home_team=replace(late.home_team, name="Brentford FC", short_name="Brentford FC"),
    )
    program = _prog(title="Live: Premier League", sub="Brentford v Arsenal", start=guide_start)
    matcher = make_stream_matcher(
        leagues=("eng.1", "eng.2"), epg_index=EPGProgramIndex({"espn": [program]})
    )
    matcher._team_matcher = make_team_matcher(cache=Mock())
    matcher._prefetched_events = {"eng.1": [late, early]}

    (result,) = matcher._match_via_epg(100, "Sky Sports", "espn", guide_start.date())

    assert result.event == early


def test_match_via_epg_dedupes_same_event_keeping_nearest(monkeypatch):
    # Two programs (a pre-game block and the live game) match the SAME event.
    # Only the one nearest the event start (the live broadcast) is kept, so the
    # window anchors to the live slot, not the lead-in (bead t5e).
    ev_start = datetime(2026, 6, 1, 18, tzinfo=UTC)
    pregame = _prog(sub="Cubs at Cardinals", start=ev_start - timedelta(hours=1))  # Δ=60m
    live = _prog(sub="Cubs at Cardinals", start=ev_start)  # Δ=0
    index = EPGProgramIndex({"espn": [pregame, live]})
    m = _bare_matcher(index)
    monkeypatch.setattr(
        m,
        "_route_to_outcomes",
        lambda c, sid, td, anchor_dt=None: [_matched_outcome(event_id="game1", start=ev_start)],
    )
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    out = m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))
    assert len(out) == 1
    assert out[0].epg_program_start == live.start_dt  # nearest the event, not pre-game


def test_match_via_epg_skips_non_event_before_routing(monkeypatch):
    index = EPGProgramIndex({"espn": [_prog(cats=("Sports non-event",))]})
    m = _bare_matcher(index)
    routed = []
    monkeypatch.setattr(m, "_route_to_outcomes", lambda *a, **k: routed.append(1) or [])
    out = m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))
    assert out == []
    assert not routed  # gated by should_attempt() before the matcher runs


def test_match_via_epg_skips_classic_replay(monkeypatch):
    index = EPGProgramIndex({"espn": [_prog(cats=("Sports event", "Classic Sport Event"))]})
    m = _bare_matcher(index)
    routed = []
    monkeypatch.setattr(m, "_route_to_outcomes", lambda *a, **k: routed.append(1) or [])
    assert m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1)) == []
    assert not routed


def test_match_via_epg_fans_out_one_per_program(monkeypatch):
    progs = [
        _prog(sub="Chicago Cubs at St. Louis Cardinals", start=BASE),
        _prog(sub="Los Angeles Lakers at Boston Celtics", start=BASE + timedelta(hours=4)),
    ]
    index = EPGProgramIndex({"espn": progs})
    m = _bare_matcher(index)
    monkeypatch.setattr(m, "_route_to_outcomes", _route_one)
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)
    out = m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))
    # one matched result per program (distinct matchups → distinct events)
    assert len(out) == 2
    assert out[0].epg_program_start == BASE
    assert out[1].epg_program_start == BASE + timedelta(hours=4)


def test_match_via_epg_carries_each_program_slot(monkeypatch):
    # Each matched program carries its own broadcast slot (start/end) for the
    # lifecycle attach/detach window. Clipping was removed (bead 6qx), so
    # back-to-back programs are independent — no neighbour boundaries involved.
    p0 = _prog(sub="A at B", start=BASE - timedelta(hours=2))  # 16:00-19:00
    p1 = _prog(sub="Chicago Cubs at St. Louis Cardinals", start=BASE)  # 18:00-21:00
    p2 = _prog(sub="C at D", start=BASE + timedelta(hours=4))  # 22:00-01:00
    index = EPGProgramIndex({"espn": [p0, p1, p2]})
    m = _bare_matcher(index)
    monkeypatch.setattr(m, "_route_to_outcomes", _route_one)
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    out = m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))
    assert [r.epg_program_start for r in out] == [p0.start_dt, p1.start_dt, p2.start_dt]
    assert [r.epg_program_end for r in out] == [p0.end_dt, p1.end_dt, p2.end_dt]
    assert not hasattr(out[1], "epg_clip_before")


def test_match_via_epg_drops_unmatched_outcomes(monkeypatch):
    index = EPGProgramIndex({"espn": [_prog()]})
    m = _bare_matcher(index)
    monkeypatch.setattr(
        m,
        "_route_to_outcomes",
        lambda c, sid, td, anchor_dt=None: [MatchOutcome.failed(None)],  # not matched
    )
    assert m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1)) == []


# ============================================================== _reconcile_epg


def _result(matched, method=MatchMethod.FUZZY):
    return MatchedStreamResult(stream_name="x", stream_id=1, matched=matched, match_method=method)


def _epg_result():
    return MatchedStreamResult(
        stream_name="x",
        stream_id=1,
        matched=True,
        match_method=MatchMethod.EPG,
        epg_program_start=BASE,
    )


def test_reconcile_linear_epg_wins_over_name():
    # two programs => linear; EPG matched => EPG wins, name discarded
    index = EPGProgramIndex({"espn": [_prog(), _prog(start=BASE + timedelta(hours=4))]})
    m = _bare_matcher(index)
    name = [_result(matched=True)]
    epg = [_epg_result(), _epg_result()]
    out = m._reconcile_epg(name, epg, "espn")
    assert out == epg


def test_reconcile_linear_no_epg_keeps_name():
    index = EPGProgramIndex({"espn": [_prog(), _prog(start=BASE + timedelta(hours=4))]})
    m = _bare_matcher(index)
    name = [_result(matched=False)]
    out = m._reconcile_epg(name, [], "espn")
    assert out == name


def test_reconcile_dedicated_name_wins():
    # single program => dedicated; name match kept even if EPG also matched
    index = EPGProgramIndex({"espn": [_prog()]})
    m = _bare_matcher(index)
    name = [_result(matched=True)]
    epg = [_epg_result()]
    out = m._reconcile_epg(name, epg, "espn")
    assert out == name


def test_reconcile_dedicated_epg_fills_when_name_empty():
    index = EPGProgramIndex({"espn": [_prog()]})
    m = _bare_matcher(index)
    name = [_result(matched=False)]
    epg = [_epg_result()]
    out = m._reconcile_epg(name, epg, "espn")
    assert out == epg


def test_streaming_only_setting_excludes_team_name_but_preserves_guide(brentford_arsenal):
    index = EPGProgramIndex({"espn": [_prog()]})
    matcher = _bare_matcher(index)
    matcher._include_leagues = {brentford_arsenal.league}
    event = replace(brentford_arsenal, streaming_only_broadcast=True)

    def match(category, method, game=event):
        outcome = MatchOutcome.matched(method, game, detected_league=game.league)
        classified = ClassifiedStream(category=category, normalized=normalize_stream("Arsenal"))
        return matcher._outcome_to_result(outcome, 100, "Arsenal", classified)

    assert match(StreamCategory.TEAM_ONLY, MatchMethod.FUZZY).included
    matcher._skip_streaming_only_team_feeds = True
    excluded = match(StreamCategory.TEAM_ONLY, MatchMethod.FUZZY)
    assert excluded.matched and not excluded.included
    assert excluded.excluded_reason is ExcludedReason.STREAMING_ONLY_TEAM_FEED
    assert match(StreamCategory.TEAM_VS_TEAM, MatchMethod.FUZZY).included
    assert match(StreamCategory.TEAM_ONLY, MatchMethod.FUZZY, brentford_arsenal).included
    guide_match = match(StreamCategory.TEAM_ONLY, MatchMethod.EPG)
    assert guide_match.included
    corrected = match(StreamCategory.TEAM_ONLY, MatchMethod.USER_CORRECTED)
    assert corrected.included
    assert matcher._reconcile_epg([excluded], [guide_match], "espn") == [guide_match]
    assert matcher._reconcile_epg([excluded], [], "espn") == [excluded]
    another_game = replace(brentford_arsenal, id="another-game")
    other_match = match(StreamCategory.TEAM_ONLY, MatchMethod.FUZZY, another_game)
    assert matcher._reconcile_epg([excluded, other_match], [guide_match], "espn") == [
        guide_match,
        other_match,
    ]


# ============================================ racing fallback in _match_via_epg
#
# In a mixed group (team-sport dominant), racing EPG titles don't classify as
# RACING_EVENT on the primary pass — they land as TEAM_VS_TEAM (NASCAR "at City"
# format) or TEAM_ONLY (F1/WEC separator-free titles).  The racing fallback must
# re-classify them under league_event_type="event" and try the racing matcher.


def _racing_matched_outcome(event_id="race1", start=None):
    ev = SimpleNamespace(
        league="nascar-cup", id=event_id, start_time=start or BASE, short_name="Daytona 500"
    )
    return MatchOutcome.matched(MatchMethod.FUZZY, event=ev, confidence=0.9)


def test_epg_racing_fallback_nascar_at_city(monkeypatch):
    # NASCAR "at City" EPG format: title="NASCAR Cup Series", sub="at San Diego"
    # → build_match_input → "NASCAR Cup Series | at San Diego"
    # In a mixed group the DOMINANT type is "team_vs_team", so this classifies
    # TEAM_VS_TEAM on the primary pass.  Primary team route finds no match;
    # racing fallback re-classifies with "event" type → RACING_EVENT and matches.
    prog = _prog(title="NASCAR Cup Series", sub="at San Diego")
    index = EPGProgramIndex({"espn": [prog]})
    m = _bare_matcher(index, team_streams_enabled=True, racing_leagues=("nascar-cup",))
    # Simulate a mixed group: dominant type is "team_vs_team" (NASCAR is a minority)
    monkeypatch.setattr(m, "_get_dominant_event_type", lambda: "team_vs_team")
    monkeypatch.setattr(
        m, "_route_to_outcomes", lambda c, sid, td, anchor_dt=None: [MatchOutcome.failed(None)]
    )
    monkeypatch.setattr(
        m,
        "_match_racing_event",
        lambda classified, sid, td, anchor_dt=None: _racing_matched_outcome(),
    )
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    out = m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))

    assert len(out) == 1
    assert out[0].match_method == MatchMethod.EPG
    assert out[0].epg_program_start == BASE
    assert out[0].event.id == "race1"


def test_epg_racing_fallback_f1_team_only(monkeypatch):
    # F1 separator-free EPG: title="Formula 1", sub="Monaco Grand Prix"
    # → "Formula 1 | Monaco Grand Prix" → TEAM_ONLY in a mixed group.
    # With team_streams_enabled=False, the TEAM_ONLY gate normally returns early —
    # but it must not when racing leagues are present.
    prog = _prog(title="Formula 1", sub="Monaco Grand Prix")
    index = EPGProgramIndex({"espn": [prog]})
    m = _bare_matcher(index, team_streams_enabled=False, racing_leagues=("f1",))
    monkeypatch.setattr(m, "_get_dominant_event_type", lambda: "team_vs_team")
    routed = []
    monkeypatch.setattr(
        m, "_route_to_outcomes", lambda c, sid, td, anchor_dt=None: routed.append(1) or []
    )
    race_ev = SimpleNamespace(league="f1", id="monaco_gp", start_time=BASE, short_name="Monaco GP")
    monkeypatch.setattr(
        m,
        "_match_racing_event",
        lambda classified, sid, td, anchor_dt=None: MatchOutcome.matched(
            MatchMethod.FUZZY, event=race_ev, confidence=0.9
        ),
    )
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    out = m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))

    assert len(out) == 1
    assert out[0].match_method == MatchMethod.EPG
    assert out[0].event.id == "monaco_gp"
    assert not routed  # TEAM_ONLY gate was bypassed, not routed through team path


def test_epg_racing_fallback_not_triggered_for_team_sport_title(monkeypatch):
    # "MLB Baseball | Chicago Cubs at St. Louis Cardinals" must not produce a
    # racing match even in a mixed group with racing leagues present. The racing
    # fallback may attempt a match but the racing matcher returns no result for
    # a baseball title, so the final output is still empty.
    prog = _prog(
        title="MLB Baseball",
        sub="Chicago Cubs at St. Louis Cardinals",
        end=BASE + timedelta(hours=1),
    )
    index = EPGProgramIndex({"espn": [prog]})
    m = _bare_matcher(index, team_streams_enabled=True, racing_leagues=("nascar-cup",))
    monkeypatch.setattr(m, "_get_dominant_event_type", lambda: "team_vs_team")
    monkeypatch.setattr(
        m, "_route_to_outcomes", lambda c, sid, td, anchor_dt=None: [MatchOutcome.failed(None)]
    )
    monkeypatch.setattr(m, "_match_racing_event", lambda *a, **kw: MatchOutcome.failed(None))
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    out = m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))

    assert out == []


def test_epg_racing_fallback_not_triggered_without_racing_leagues(monkeypatch):
    # Without racing leagues in the group, _try_racing_fallback must bail out
    # immediately — even if the EPG title happens to look like a racing stream.
    prog = _prog(title="NASCAR Cup Series", sub="at San Diego")
    index = EPGProgramIndex({"espn": [prog]})
    m = _bare_matcher(index, team_streams_enabled=True, racing_leagues=())
    monkeypatch.setattr(m, "_get_dominant_event_type", lambda: "team_vs_team")
    monkeypatch.setattr(
        m, "_route_to_outcomes", lambda c, sid, td, anchor_dt=None: [MatchOutcome.failed(None)]
    )
    racing_called = []
    monkeypatch.setattr(
        m,
        "_match_racing_event",
        lambda *a, **kw: racing_called.append(1) or MatchOutcome.failed(None),
    )
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    out = m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))

    assert out == []
    assert not racing_called


def test_epg_racing_fallback_uses_racing_classification_in_result(monkeypatch):
    # The result returned from the racing fallback must carry the RACING_EVENT
    # classification (not the original TEAM_VS_TEAM), so downstream rules that
    # key on category (e.g. stream ordering) see the right type.
    prog = _prog(title="NASCAR Cup Series", sub="at San Diego")
    index = EPGProgramIndex({"espn": [prog]})
    m = _bare_matcher(index, team_streams_enabled=True, racing_leagues=("nascar-cup",))
    monkeypatch.setattr(m, "_get_dominant_event_type", lambda: "team_vs_team")
    monkeypatch.setattr(
        m, "_route_to_outcomes", lambda c, sid, td, anchor_dt=None: [MatchOutcome.failed(None)]
    )
    monkeypatch.setattr(
        m,
        "_match_racing_event",
        lambda classified, sid, td, anchor_dt=None: _racing_matched_outcome(),
    )
    captured = {}

    def capture_result(outcome, *, stream_id, stream_name, classified):
        captured["category"] = classified.category
        outcome.match_method = MatchMethod.EPG
        outcome.epg_program_start = BASE
        outcome.epg_program_end = BASE + timedelta(hours=3)
        return outcome

    monkeypatch.setattr(m, "_outcome_to_result", capture_result)

    m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))

    assert captured.get("category") == StreamCategory.RACING_EVENT


def test_epg_racing_fallback_requires_text_evidence(monkeypatch):
    # teamarr-w42k: with league_event_type="event", RACING_EVENT is the
    # classifier's default bucket, so without a text gate ANY unmatched
    # programme (documentary, movie) reaches the racing matcher and can bind
    # to the day's race by date coverage — one run produced 853 false
    # stream-event pairs ("Impossible Repairs" → Pirelli British GP).
    # The fallback must skip titles with no motorsports series name.
    prog = _prog(title="Impossible Repairs", sub="Big City Tunnel Boring Machine")
    index = EPGProgramIndex({"espn": [prog]})
    m = _bare_matcher(index, team_streams_enabled=True, racing_leagues=("f1",))
    monkeypatch.setattr(m, "_get_dominant_event_type", lambda: "team_vs_team")
    monkeypatch.setattr(
        m, "_route_to_outcomes", lambda c, sid, td, anchor_dt=None: [MatchOutcome.failed(None)]
    )
    racing_called = []
    monkeypatch.setattr(
        m,
        "_match_racing_event",
        lambda classified, sid, td, anchor_dt=None: (
            racing_called.append(1) or _racing_matched_outcome()
        ),
    )
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    out = m._match_via_epg(100, "US: Smithsonian Channel", "espn", date(2026, 6, 1))

    assert racing_called == []  # racing matcher never consulted
    assert out == []


# ============================================= racing: primary text gate + anchor


def test_epg_primary_racing_requires_text_evidence_in_racing_only_group(monkeypatch):
    # A racing-ONLY group makes _get_dominant_event_type() return "event"
    # directly, so the PRIMARY classify_stream call in _match_via_epg already
    # defaults an unrelated programme to RACING_EVENT — the fallback's
    # text-evidence gate never even runs, since the primary route already
    # "succeeds". Same false-positive class as the fallback bug, just on a
    # different linear channel (a documentary airing during a race weekend).
    prog = _prog(title="Nature", sub="Wolves of Yellowstone")
    index = EPGProgramIndex({"pbs": [prog]})
    m = _bare_matcher(index, team_streams_enabled=True, racing_leagues=("wec",))
    racing_called = []
    monkeypatch.setattr(
        m,
        "_match_racing_event",
        lambda classified, sid, td, anchor_dt=None: (
            racing_called.append(1) or _racing_matched_outcome()
        ),
    )
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    out = m._match_via_epg(100, "PBS Affiliate", "pbs", date(2026, 6, 1))

    assert racing_called == []  # racing matcher never consulted
    assert out == []


def test_epg_primary_racing_matches_wec_title_with_series_name(monkeypatch):
    # The legitimate case the gate must NOT break: a genuine WEC programme
    # (series name present) in a racing-only group should still match.
    prog = _prog(title="WEC", sub="6 Hours of Spa - Free Practice 1")
    index = EPGProgramIndex({"wec-chan": [prog]})
    m = _bare_matcher(index, team_streams_enabled=True, racing_leagues=("wec",))
    monkeypatch.setattr(
        m,
        "_match_racing_event",
        lambda classified, sid, td, anchor_dt=None: _racing_matched_outcome(),
    )
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    out = m._match_via_epg(100, "WEC Channel", "wec-chan", date(2026, 6, 1))

    assert len(out) == 1
    assert out[0].event.id == "race1"


def test_epg_racing_receives_programme_instant_as_anchor(monkeypatch):
    # The racing route must receive the programme's own broadcast instant as
    # anchor_dt so RacingMatcher can reject programmes airing hours from any
    # session (the "Grand Prix of Europe" Disney Junior false match).
    prog = _prog(title="WEC", sub="6 Hours of Spa")
    index = EPGProgramIndex({"wec-chan": [prog]})
    m = _bare_matcher(index, team_streams_enabled=True, racing_leagues=("wec",))
    seen = {}

    def capture(classified, sid, td, anchor_dt=None):
        seen["anchor_dt"] = anchor_dt
        return _racing_matched_outcome()

    monkeypatch.setattr(m, "_match_racing_event", capture)
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    out = m._match_via_epg(100, "WEC Channel", "wec-chan", date(2026, 6, 1))

    assert len(out) == 1
    assert seen["anchor_dt"] == prog.start_dt


# ===================================================== description fallback (#540)

SKY_DESC = (
    "Celtic v Dundee FC Following final day triumph last time out, Celtic's "
    "defence of the Scottish Premiership title begins with the visit of Dundee"
)


def _sky_prog(desc=SKY_DESC, title="Scottish Premiership Football", start=None):
    """Sky-style guide entry: competition in the title, matchup only in the
    description, no sub_title (the observed #540 payload shape)."""
    start = start or datetime(2026, 8, 3, 17, 30, tzinfo=UTC)
    return DispatcharrProgram.from_api(
        {
            "id": 9,
            "tvg_id": "sky",
            "title": title,
            "sub_title": "",
            "description": desc,
            "start_time": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_time": (start + timedelta(minutes=225)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "epg_source": "ext",
            "custom_properties": {},
        }
    )


def _team(name, short=None):
    return SimpleNamespace(name=name, short_name=short or name)


def _soccer_event(eid, home, away, start, league="sco.1"):
    return SimpleNamespace(
        id=eid,
        home_team=_team(home),
        away_team=_team(away),
        start_time=start,
        league=league,
        name=f"{home} v {away}",
        short_name=f"{home} v {away}",
    )


def _sky_matcher(events, league="sco.1", team_streams_enabled=False):
    m = make_stream_matcher(
        leagues=(league,),
        league_event_types={league: "team_vs_team"},
        league_sports={league: "soccer"},
        team_streams_enabled=team_streams_enabled,
        epg_index=EPGProgramIndex({"sky": [_sky_prog()]}),
    )
    m._prefetched_events = {league: events}
    return m


def test_description_fallback_matches_sky_style_programme(monkeypatch):
    """#540: title carries only the competition; the matchup lives in the
    description. Exactly one league event airs inside the programme window
    with both team names in the prose -> match, tagged EPG with the
    programme's broadcast window. team_streams_enabled=False mirrors the
    channel-source group, so this also pins the TEAM_ONLY-gate fall-through."""
    kickoff = datetime(2026, 8, 3, 19, 0, tzinfo=UTC)
    event = _soccer_event("spfl1", "Celtic", "Dundee", kickoff)
    m = _sky_matcher([event])
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    out = m._match_via_epg(1, "Sky Sports UHD", "sky", date(2026, 8, 3))
    assert len(out) == 1
    assert out[0].event.id == "spfl1"
    assert out[0].match_method == MatchMethod.EPG
    assert out[0].epg_program_start == datetime(2026, 8, 3, 17, 30, tzinfo=UTC)


def test_description_fallback_requires_both_team_names(monkeypatch):
    """Only one of the event's teams appears in the prose -> no bind."""
    kickoff = datetime(2026, 8, 3, 19, 0, tzinfo=UTC)
    event = _soccer_event("spfl2", "Celtic", "Hibernian", kickoff)
    m = _sky_matcher([event])  # SKY_DESC never mentions Hibernian
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    assert m._match_via_epg(1, "Sky Sports UHD", "sky", date(2026, 8, 3)) == []


def test_description_fallback_ambiguous_candidates_skip(monkeypatch):
    """Two window events whose teams all appear in the prose (a multi-game
    preview blurb) -> conservative skip, never a guess."""
    kickoff = datetime(2026, 8, 3, 19, 0, tzinfo=UTC)
    ev1 = _soccer_event("spfl3", "Celtic", "Dundee", kickoff)
    ev2 = _soccer_event("spfl4", "Scottish", "Premiership", kickoff)  # names in title prose
    m = _sky_matcher([ev1, ev2])
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    assert m._match_via_epg(1, "Sky Sports UHD", "sky", date(2026, 8, 3)) == []


def test_description_fallback_requires_window_containment(monkeypatch):
    """The event must kick off inside the programme's broadcast window —
    a highlights show hours later must not bind."""
    late_kickoff = datetime(2026, 8, 3, 22, 30, tzinfo=UTC)  # window ends 21:15
    event = _soccer_event("spfl5", "Celtic", "Dundee", late_kickoff)
    m = _sky_matcher([event])
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    assert m._match_via_epg(1, "Sky Sports UHD", "sky", date(2026, 8, 3)) == []


def test_description_fallback_league_hint_scopes_scan(monkeypatch):
    """When the title carries a league hint, only that league's events are
    scanned — a same-window event in another soccer league can't bind."""
    kickoff = datetime(2026, 8, 3, 19, 0, tzinfo=UTC)
    prog = _sky_prog(
        desc="Arsenal v Chelsea: London derby coverage.",
        title="Premier League Football",
        start=datetime(2026, 8, 3, 18, 30, tzinfo=UTC),
    )
    m = make_stream_matcher(
        leagues=("eng.1", "sco.1"),
        league_event_types={"eng.1": "team_vs_team", "sco.1": "team_vs_team"},
        league_sports={"eng.1": "soccer", "sco.1": "soccer"},
        team_streams_enabled=False,
        epg_index=EPGProgramIndex({"sky": [prog]}),
    )
    epl = _soccer_event("epl1", "Arsenal", "Chelsea", kickoff, league="eng.1")
    # Same names in the wrong league — must be invisible to an eng.1-hinted scan
    decoy = _soccer_event("dec1", "Arsenal", "Chelsea", kickoff, league="sco.1")
    m._prefetched_events = {"eng.1": [epl], "sco.1": [decoy]}
    monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)

    out = m._match_via_epg(1, "Sky Sports UHD", "sky", date(2026, 8, 3))
    assert [o.event.id for o in out] == ["epl1"]


# ========================================= #683: unmatched EPG pass diagnosis


def test_epg_no_match_records_programme_summary(monkeypatch):
    progs = [
        _prog(sub="Chicago Cubs at St. Louis Cardinals", start=BASE),
        _prog(cats=("Sports non-event",), start=BASE + timedelta(hours=4)),
    ]
    index = EPGProgramIndex({"espn": progs})
    m = _bare_matcher(index)
    monkeypatch.setattr(
        m,
        "_route_to_outcomes",
        lambda c, sid, td, anchor_dt=None: [MatchOutcome.failed(None)],
    )
    assert m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1)) == []
    detail = m._epg_no_match["espn"]
    assert "2 programme(s)" in detail
    assert "1 attempted" in detail
    assert "1 non-event" in detail
    assert "Chicago Cubs at St. Louis Cardinals" in detail


def test_reconcile_unmatched_linear_carries_no_epg_program_match(monkeypatch):
    """The bare-"unmatched" rows (#683): guide had programmes, none bound."""
    index = EPGProgramIndex({"espn": [_prog(), _prog(start=BASE + timedelta(hours=4))]})
    m = _bare_matcher(index)
    monkeypatch.setattr(
        m,
        "_route_to_outcomes",
        lambda c, sid, td, anchor_dt=None: [MatchOutcome.failed(None)],
    )
    epg = m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))
    assert epg == []
    # Two streams mirroring one linear channel both carry the diagnosis
    # (the summary is keyed by tvg_id, not popped by the first stream).
    for _ in range(2):
        name = [_result(matched=False)]
        out = m._reconcile_epg(name, epg, "espn")
        assert out[0].failed_reason == FailedReason.NO_EPG_PROGRAM_MATCH
        assert "programme(s) in window" in (out[0].detail or "")


def test_reconcile_keeps_specific_name_failure():
    """A name-path verdict with evidence is more specific — never overridden."""
    index = EPGProgramIndex({"espn": [_prog(), _prog(start=BASE + timedelta(hours=4))]})
    m = _bare_matcher(index)
    m._epg_no_match["espn"] = "EPG: 2 programme(s) in window, 2 attempted, 0 non-event"
    name = [_result(matched=False)]
    name[0].failed_reason = FailedReason.NO_EVENT_FOUND
    name[0].detail = "near-miss: Cubs at Cardinals 95/100"
    out = m._reconcile_epg(name, [], "espn")
    assert out[0].failed_reason == FailedReason.NO_EVENT_FOUND
    assert out[0].detail == "near-miss: Cubs at Cardinals 95/100"


def test_reconcile_no_programmes_is_no_epg_channel():
    """No programmes to read is its own verdict (#877); the name path's skip
    used to be all the row said. The skip itself still rides alongside."""
    index = EPGProgramIndex({"espn": []})
    m = _bare_matcher(index)
    name = [_result(matched=False)]
    name[0].exclusion_reason = "name_match_disabled"
    out = m._reconcile_epg(name, [], "espn")
    assert out[0].failed_reason == FailedReason.NO_EPG_CHANNEL
    assert out[0].exclusion_reason == "name_match_disabled"


def test_reconcile_matched_stream_gets_no_failure_diagnosis(monkeypatch):
    """A matched stream must never be stamped with an EPG failure reason."""
    index = EPGProgramIndex({"espn": [_prog(), _prog(start=BASE + timedelta(hours=4))]})
    m = _bare_matcher(index)
    m._epg_no_match["espn"] = "EPG: 2 programme(s) in window, 2 attempted, 0 non-event"
    name = [_result(matched=True)]
    out = m._reconcile_epg(name, [], "espn")
    assert out[0].failed_reason is None


# ============================== #877: no guide at all is its own verdict


def _skipped(exclusion="team_streams_disabled"):
    return MatchedStreamResult(
        stream_name="ITV1 HD RT", stream_id=945, matched=False, exclusion_reason=exclusion
    )


def test_unresolved_tvg_id_reports_no_epg_channel_not_the_name_skip():
    """ "ITV1 HD RT" in an EPG-only group persisted as
    skipped:team_streams_disabled — the name path's leftover, pointing at a
    setting that has nothing to do with a linear channel finding no guide."""
    m = _bare_matcher(EPGProgramIndex({}), team_streams_enabled=False)
    out = m._reconcile_epg([_skipped()], [], "ITV1-RT")
    assert out[0].failed_reason == FailedReason.NO_EPG_CHANNEL
    assert "ITV1-RT" in out[0].detail
    assert "team_streams_disabled" in out[0].detail  # kept for triage


def test_stream_without_a_tvg_id_reports_no_epg_channel():
    results = [_skipped("unclassifiable")]
    StreamMatcher._mark_no_epg_channel(results, None)
    assert results[0].failed_reason == FailedReason.NO_EPG_CHANNEL
    assert "no tvg-id" in results[0].detail


def test_no_epg_channel_never_replaces_a_real_verdict():
    failed = MatchedStreamResult(
        stream_name="x",
        stream_id=1,
        matched=False,
        failed_reason=FailedReason.NO_EVENT_FOUND,
        detail="best=...",
    )
    matched = _result(matched=True)
    StreamMatcher._mark_no_epg_channel([failed, matched], None)
    assert failed.failed_reason == FailedReason.NO_EVENT_FOUND
    assert failed.detail == "best=..."
    assert matched.failed_reason is None


def test_a_guide_that_was_read_keeps_no_epg_program_match(monkeypatch):
    """Programmes existed and none bound: that is the #683 verdict, not this one."""
    index = EPGProgramIndex({"espn": [_prog(), _prog(start=BASE + timedelta(hours=4))]})
    m = _bare_matcher(index)
    monkeypatch.setattr(
        m,
        "_route_to_outcomes",
        lambda c, sid, td, anchor_dt=None: [MatchOutcome.failed(None)],
    )
    epg = m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))
    out = m._reconcile_epg([_skipped()], epg, "espn")
    assert out[0].failed_reason == FailedReason.NO_EPG_PROGRAM_MATCH


def _runnable(m, monkeypatch, db_factory):
    """Let a service-less matcher run match_all over a temp database."""
    from teamarr.consumers.stream_match_cache import StreamMatchCache

    m._cache = StreamMatchCache(db_factory)
    m._generation_provided = True
    monkeypatch.setattr(m, "_load_league_event_types", lambda: None)
    monkeypatch.setattr(m, "_match_single", lambda **kw: [_skipped()])
    return m


def test_match_all_marks_streams_without_tvg_id_in_an_epg_group(monkeypatch, db_factory):
    matcher = _bare_matcher(EPGProgramIndex({}), team_streams_enabled=False)
    m = _runnable(matcher, monkeypatch, db_factory)
    result = m.match_all([{"id": 945, "name": "ITV1 HD RT"}], date(2026, 6, 1))
    assert [r.failed_reason for r in result.results] == [FailedReason.NO_EPG_CHANNEL]


def test_match_all_leaves_non_epg_groups_alone(monkeypatch, db_factory):
    m = _runnable(_bare_matcher(None, team_streams_enabled=False), monkeypatch, db_factory)
    result = m.match_all([{"id": 945, "name": "ITV1 HD RT"}], date(2026, 6, 1))
    assert result.results[0].failed_reason is None
    assert result.results[0].exclusion_reason == "team_streams_disabled"


# ============================== #1029: a guide that could not be read is its own verdict


def test_match_all_marks_every_stream_when_the_guide_could_not_be_read(monkeypatch, db_factory):
    """No Dispatcharr, failed catalog fetch, no programme search: the index
    carries a reason and every linear stream says so, instead of the name
    path's "no matchup" skip on a whole source at once."""
    matcher = _bare_matcher(
        EPGProgramIndex({}, unavailable="no Dispatcharr connection"), team_streams_enabled=False
    )
    m = _runnable(matcher, monkeypatch, db_factory)
    result = m.match_all(
        [{"id": 945, "name": "ITV1 HD RT", "tvg_id": "itv1"}, {"id": 946, "name": "ESPN2"}],
        date(2026, 6, 1),
    )
    assert [r.failed_reason for r in result.results] == [FailedReason.EPG_UNAVAILABLE] * 2
    assert "no Dispatcharr connection" in result.results[0].detail
    assert "team_streams_disabled" in result.results[0].detail  # name-path skip kept for triage


def test_epg_unavailable_never_replaces_a_real_verdict():
    failed = MatchedStreamResult(
        stream_name="x",
        stream_id=1,
        matched=False,
        failed_reason=FailedReason.NO_EVENT_FOUND,
        detail="best=...",
    )
    matched = _result(matched=True)
    StreamMatcher._mark_epg_unavailable([failed, matched], "down")
    assert failed.failed_reason == FailedReason.NO_EVENT_FOUND
    assert failed.detail == "best=..."
    assert matched.failed_reason is None


def test_a_guide_that_was_read_and_held_nothing_is_not_unavailable(monkeypatch, db_factory):
    """An empty index with no reason means the guide WAS read: #877's verdict."""
    m = _runnable(
        _bare_matcher(EPGProgramIndex({}), team_streams_enabled=False), monkeypatch, db_factory
    )
    result = m.match_all([{"id": 945, "name": "ITV1 HD RT", "tvg_id": "itv1"}], date(2026, 6, 1))
    assert result.results[0].failed_reason == FailedReason.NO_EPG_CHANNEL


# ============================== #1026: unbound programmes are listed with a reason


def test_attempted_programmes_that_bound_nothing_are_kept_with_their_reason(monkeypatch):
    """The preview used to collapse them into a count and three truncated
    titles; a channel-source user was guessing why each one failed."""
    index = EPGProgramIndex(
        {
            "espn": [
                _prog(sub="Chicago Cubs at St. Louis Cardinals"),
                _prog(sub="Boston Red Sox at New York Yankees", start=BASE + timedelta(hours=4)),
            ]
        }
    )
    m = _bare_matcher(index)
    monkeypatch.setattr(
        m,
        "_route_to_outcomes",
        lambda c, sid, td, anchor_dt=None: [
            MatchOutcome.failed(FailedReason.NO_EVENT_FOUND, detail="best=41 vs floor 60")
        ],
    )
    epg = m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))
    out = m._reconcile_epg([_skipped()], epg, "espn")

    assert out[0].failed_reason == FailedReason.NO_EPG_PROGRAM_MATCH
    progs = out[0].epg_programmes
    assert [p["reason"] for p in progs] == ["no_event_found", "no_event_found"]
    assert progs[0]["title"].startswith("MLB Baseball")
    assert progs[0]["start"] == BASE.isoformat()
    assert progs[0]["detail"] == "best=41 vs floor 60"


def test_unbound_programmes_hang_on_one_row_only_and_are_capped(monkeypatch):
    from teamarr.consumers.matching.matcher import EPG_UNBOUND_PROGRAMMES_MAX

    progs = [_prog(start=BASE + timedelta(hours=i)) for i in range(EPG_UNBOUND_PROGRAMMES_MAX + 5)]
    m = _bare_matcher(EPGProgramIndex({"espn": progs}))
    monkeypatch.setattr(
        m,
        "_route_to_outcomes",
        lambda c, sid, td, anchor_dt=None: [MatchOutcome.failed(FailedReason.NO_EVENT_FOUND)],
    )
    epg = m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))
    out = m._reconcile_epg([_skipped(), _skipped()], epg, "espn")
    assert len(out[0].epg_programmes) == EPG_UNBOUND_PROGRAMMES_MAX
    assert out[1].epg_programmes is None


def test_a_programme_with_no_matchup_shape_says_so(monkeypatch):
    m = _bare_matcher(EPGProgramIndex({"espn": [_prog(title="SportsCenter", sub="")]}))
    monkeypatch.setattr(m, "_route_to_outcomes", lambda *a, **k: [])
    epg = m._match_via_epg(100, "ESPN", "espn", date(2026, 6, 1))
    out = m._reconcile_epg([_skipped()], epg, "espn")
    reasons = [p["reason"] for p in (out[0].epg_programmes or [])]
    # Either never attempted (non-event) or attempted and unclassifiable — never a
    # diagnosis of what the programme "is".
    assert all(r in ("skipped:unclassifiable", "no_event_found") for r in reasons)


# ======================================= description fallback, college names (#1125)


def _cfb_matcher(events, prog):
    m = make_stream_matcher(
        leagues=("college-football",),
        league_event_types={"college-football": "team_vs_team"},
        league_sports={"college-football": "football"},
        team_streams_enabled=False,
        epg_index=EPGProgramIndex({"cbssn": [prog]}),
    )
    m._prefetched_events = {"college-football": events}
    return m


def _cfb_prog(desc, title="College Football", start=None):
    start = start or datetime(2026, 10, 22, 23, 0, tzinfo=UTC)
    return DispatcharrProgram.from_api(
        {
            "id": 11,
            "tvg_id": "cbssn",
            "title": title,
            "sub_title": "",
            "description": desc,
            "start_time": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "end_time": (start + timedelta(minutes=210)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "epg_source": "ext",
            "custom_properties": {},
        }
    )


def test_description_fallback_reads_the_school_without_its_mascot(monkeypatch):
    """#1125: a Gracenote listing titled "College Football" with the matchup
    only in the description. ESPN's short name is "Kennesaw St" and the full
    name carries the mascot, so neither form appears in "Liberty at Kennesaw
    State"; the school is a leading run of the full name (#650)."""
    kickoff = datetime(2026, 10, 22, 23, 0, tzinfo=UTC)
    event = SimpleNamespace(
        id="cfb1",
        home_team=_team("Kennesaw State Owls", "Kennesaw St"),
        away_team=_team("Liberty Flames", "Liberty"),
        start_time=kickoff,
        league="college-football",
        name="Liberty Flames at Kennesaw State Owls",
        short_name="LIB @ KENN",
    )
    desc = "Liberty at Kennesaw State. The Flames visit the Owls in Conference USA play."
    for title in ("College Football", "Live: College Football"):
        m = _cfb_matcher([event], _cfb_prog(desc, title=title))
        monkeypatch.setattr(m, "_outcome_to_result", lambda outcome, **kw: outcome)
        out = m._match_via_epg(1, "CBS Sports Network", "cbssn", date(2026, 10, 22))
        assert [o.event.id for o in out] == ["cfb1"], title
        assert out[0].match_method == MatchMethod.EPG


def test_description_name_forms_are_longest_first_and_two_tokens_or_more():
    from teamarr.consumers.matching.matcher import _description_name_forms

    forms = _description_name_forms(_team("New Mexico State Aggies", "New Mexico St"))
    assert forms[0] == "new mexico state aggies"
    assert "new mexico state" in forms and "new mexico st" in forms
    assert "new" not in forms
    # A two-token full name has no prefix shorter than itself
    assert _description_name_forms(_team("Liberty Flames", "Liberty")) == [
        "liberty flames",
        "liberty",
    ]
