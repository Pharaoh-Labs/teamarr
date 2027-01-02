"""Template demand on the wire: which ESPN sends an effective template costs.

Every test drives the real generators through the production HTTP client with
a recording transport, an isolated database and a frozen consumer clock. The
fixture PR #1428 counted (a team template whose guide shows only names and
times) is rendered with the reads its template can use, then again with every
optional read forced, which is the pre-change behaviour.
"""

import copy
import json
import random
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock
from xml.etree import ElementTree
from zoneinfo import ZoneInfo

import httpx
import pytest

from teamarr.consumers import team_epg
from teamarr.consumers.event_epg import EventEPGGenerator, EventEPGOptions
from teamarr.consumers.filler.event_filler import (
    EventFillerConfig,
    EventFillerGenerator,
    EventFillerOptions,
)
from teamarr.consumers.generation import run_full_generation
from teamarr.consumers.team_epg import TeamEPGGenerator, TeamEPGOptions
from teamarr.core.filler_types import FillerConfig, FillerTemplate
from teamarr.core.types import TemplateConfig
from teamarr.database.templates import (
    EventTemplateConfig,
    get_template,
    template_to_filler_config,
    template_to_programme_config,
)
from teamarr.providers.espn import ESPNProvider
from teamarr.services.sports_data import SportsDataService
from teamarr.templates.stats_usage import EVERYTHING
from teamarr.utilities import call_metrics as metrics
from teamarr.utilities.cache import CACHE_TTL_NEGATIVE, CACHE_TTL_RANKINGS
from tests.fakes import FakeCache
from tests.providers.test_espn_http_attempts import _nfl_payloads

FIXTURE = Path(__file__).parent / "fixtures" / "espn_nfl_summary_odds_reshape_2026.json"
TZ = ZoneInfo("America/New_York")
ROUTES = {"nfl": ("football", "nfl"), "ncaaf": ("football", "college-football")}
OPTIONAL = ("template_preview", "team_stats", "rankings")

RAVENS = ("33", "Baltimore Ravens", "Ravens", "BAL")
BROWNS = ("17", "Cleveland Browns", "Browns", "CLE")
CHARGERS = ("24", "Los Angeles Chargers", "Chargers", "LAC")
BENGALS = ("4", "Cincinnati Bengals", "Bengals", "CIN")
MICHIGAN = ("194", "Michigan Wolverines", "Wolverines", "MICH")
OHIO_STATE = ("1945", "Ohio State Buckeyes", "Buckeyes", "OSU")


# --- scripted wire ----------------------------------------------------------


class Send:
    def __init__(self, request):
        self.consumer = str(metrics._consumer.get())
        self.path = request.url.path
        self.params = dict(request.url.params)
        parts = self.path.rstrip("/").split("/")
        # A team resource is a "teams" read; its schedule is a "schedule" read.
        resource = parts[-2] if len(parts) >= 2 else ""
        self.endpoint = "teams" if resource == "teams" and parts[-1] != "schedule" else parts[-1]

    def __repr__(self):
        return f"Send({self.consumer}, {self.path}, {self.params})"


class Script:
    """Answers every ESPN send from scripted payloads and records it."""

    def __init__(self):
        self.events = {}
        self.summaries = {}
        self.teams = {}
        self.rankings = {}
        self.sends = []

    def __call__(self, request):
        send = Send(request)
        self.sends.append(send)
        path, params = send.path, send.params
        if path.endswith("/schedule"):
            # ESPN's team schedule endpoint lists the season's past games.
            now = datetime.now(UTC).isoformat()
            past = [raw for raw in self.events.values() if raw["date"] < now]
            return self._json({"events": past})
        if path.endswith("/scoreboard"):
            # ESPN asks for one day or a closed range, as YYYYMMDD.
            bounds = params.get("dates", "").split("-") or [""]
            day = lambda raw: raw["date"][:10].replace("-", "")  # noqa: E731
            events = [
                raw
                for raw in self.events.values()
                if not bounds[0] or bounds[0] <= day(raw) <= bounds[-1]
            ]
            return self._json({"events": events})
        if path.endswith("/summary"):
            return self._json(dict(self.summaries[params["event"]]))
        if path.endswith("/rankings"):
            slug = path.split("/sports/")[1].split("/")[1]
            return self._json(dict(self.rankings[slug]))
        if match := re.fullmatch(r".*/teams/(\d+)", path):
            # An unscripted team has no record: the provider reads it as None.
            return self._json(self.teams.get(match.group(1)) or {"team": {"record": {"items": []}}})
        pytest.fail(f"Unrecorded request: {request.url}")

    @staticmethod
    def _json(payload):
        return httpx.Response(200, json=payload)

    def of(self, *endpoints):
        return [send for send in self.sends if send.endpoint in endpoints]

    def summary_ids(self, consumer=None):
        return [
            send.params["event"]
            for send in self.of("summary")
            if consumer is None or send.consumer == consumer
        ]

    def team_ids(self, consumer=None):
        return [
            send.path.rsplit("/", 1)[-1]
            for send in self.of("teams")
            if consumer is None or send.consumer == consumer
        ]

    def optional(self):
        """The sends only an optional enrichment can cause, by consumer."""
        counts = {}
        for send in self.sends:
            if send.consumer in OPTIONAL:
                counts[send.consumer] = counts.get(send.consumer, 0) + 1
        return counts

    def clear(self):
        self.sends.clear()


def _service(monkeypatch):
    provider = ESPNProvider()
    monkeypatch.setattr(provider, "_get_sport_league_from_db", ROUTES.get)
    monkeypatch.setattr(provider, "supports_league", ROUTES.__contains__)
    monkeypatch.setattr("teamarr.services.sports_data._get_shared_cache", FakeCache)
    return SportsDataService(providers=[provider])


def _event(service, competition, league="nfl"):
    event = service._providers[0]._parse_event(_raw(competition), league)
    assert event is not None
    return event


# --- scripted payloads ------------------------------------------------------


def _team_payload(record="10-2", streak=3):
    stats = [
        {"name": "streak", "value": streak},
        {"name": "avgPointsFor", "value": 24.5},
        {"name": "avgPointsAgainst", "value": 18.0},
    ]
    return {"team": {"record": {"items": [{"type": "total", "summary": record, "stats": stats}]}}}


def _polls(ranks):
    fresh = (datetime.now(UTC) - timedelta(days=3)).strftime("%Y-%m-%dT%H:%MZ")
    return {
        "rankings": [
            {
                "name": "AP Top 25",
                "type": "ap",
                "ranks": [
                    {"current": rank, "lastUpdated": fresh, "team": {"id": team_id}}
                    for team_id, rank in ranks.items()
                ],
            }
        ]
    }


def _competition(event_id, start, home, away, *, final=False, home_score=None, away_score=None):
    """A scoreboard competition in the fixture file's shape."""
    template = json.loads(FIXTURE.read_text())["header"]["competitions"][0]
    competition = copy.deepcopy(template)
    competition["id"] = event_id
    competition["date"] = start.isoformat()
    competition["status"]["type"] = {
        "name": "STATUS_FINAL" if final else "STATUS_SCHEDULED",
        "state": "post" if final else "pre",
        "completed": final,
    }
    competition["odds"] = []
    sides = sorted(competition["competitors"], key=lambda c: c["homeAway"], reverse=True)
    for competitor, (team_id, name, short, abbrev), score in zip(
        sides, (home, away), (home_score, away_score), strict=True
    ):
        competitor["id"] = team_id
        competitor["score"] = "" if score is None else str(score)
        competitor.pop("record", None)
        competitor["team"].update(
            {
                "id": team_id,
                "name": short,
                "nickname": short,
                "displayName": name,
                "shortDisplayName": short,
                "abbreviation": abbrev,
            }
        )
    return competition


def _raw(competition, name="Fixture teams"):
    return {
        "id": competition["id"],
        "date": competition["date"],
        "name": name,
        "competitions": [competition],
    }


def _summary(competition, headline=None):
    payload = {"header": {"competitions": [copy.deepcopy(competition)]}}
    if headline:
        payload["article"] = {"type": "Preview", "headline": headline}
    return payload


class Schedule:
    """Three Ravens games around a frozen 'now': a final shutout two days
    back (Ravens 0, Browns 24), a game in three hours and one in two days."""

    LAST, CURRENT, NEXT = "700", "701", "702"
    HEADLINES = {
        LAST: "Browns recap",
        CURRENT: "Chargers preview copy",
        NEXT: "Bengals preview copy",
    }

    def __init__(self, now):
        self.competitions = {
            self.LAST: _competition(
                self.LAST,
                now - timedelta(days=2, hours=2),
                RAVENS,
                BROWNS,
                final=True,
                home_score=0,
                away_score=24,
            ),
            self.CURRENT: _competition(self.CURRENT, now + timedelta(hours=3), RAVENS, CHARGERS),
            self.NEXT: _competition(self.NEXT, now + timedelta(days=2), RAVENS, BENGALS),
        }

    def install(self, script):
        for event_id, competition in self.competitions.items():
            script.events[event_id] = _raw(competition)
            script.summaries[event_id] = _summary(competition, self.HEADLINES[event_id])
        for team, record in zip(
            (RAVENS, BROWNS, CHARGERS, BENGALS), ("10-2", "3-9", "5-6", "8-3"), strict=True
        ):
            script.teams[team[0]] = _team_payload(record=record)


@pytest.fixture
def clock(monkeypatch):
    """Freeze the consumer window on one instant, shared by every consumer."""
    now = datetime.now(UTC)
    frozen = now.astimezone(TZ)
    for module in ("teamarr.consumers.team_epg", "teamarr.consumers.filler.generator"):
        monkeypatch.setattr(f"{module}.now_user", lambda: frozen)
    monkeypatch.setattr("teamarr.templates.variables.datetime.now_user", lambda: frozen)
    return Schedule(now)


NO_FILLER = FillerConfig(pregame_enabled=False, postgame_enabled=False, idle_enabled=False)


def _team_options(title, *, description="", subtitle="", **fields):
    filler = fields.pop("filler", NO_FILLER)
    template = TemplateConfig(
        title_format=title, description_format=description, subtitle_format=subtitle, **fields
    )
    return TeamEPGOptions(template=template, filler_config=filler)


def _team_generate(service, options, team_id=RAVENS[0], league="nfl"):
    random.seed(7)
    return TeamEPGGenerator(service).generate(
        team_id=team_id,
        league=league,
        channel_id="team",
        team_name="Ravens",
        options=options,
    )


def _render(service, event, options, team_id, league):
    return TeamEPGGenerator(service).render_event(
        event, team_id=team_id, league=league, channel_id="team", logo_url=None, options=options
    )


def _shape(programmes):
    """Everything a guide shows about a programme."""
    return sorted(
        (
            p.start,
            p.stop,
            p.title,
            p.subtitle or "",
            p.description or "",
            p.icon or "",
            tuple(p.categories),
            p.filler_type or "",
        )
        for p in programmes
    )


def _by_title(programmes, title):
    (programme,) = [p for p in programmes if p.title == title]
    return programme


def _xmltv_programmes(xml):
    root = ElementTree.fromstring(xml)
    return [
        (
            programme.get("start"),
            programme.get("stop"),
            programme.findtext("title") or "",
            programme.findtext("sub-title") or "",
            programme.findtext("desc") or "",
            (programme.find("icon").get("src") if programme.find("icon") is not None else None),
            tuple(c.text for c in programme.findall("category")),
        )
        for programme in root.findall("programme")
    ]


# --- the PR #1428 fixture -----------------------------------------------------


def test_names_and_times_guide_sends_no_optional_reads(
    transport, monkeypatch, isolated_db, tmp_path
):
    """The fixture that cost one preview and two team-stat reads costs neither."""
    summary, raw, start = _nfl_payloads()
    script = Script()
    script.events[raw["id"]] = raw
    script.summaries[raw["id"]] = summary
    transport(script)
    monkeypatch.setattr(
        "teamarr.consumers.generation.create_default_service", lambda: _service(monkeypatch)
    )
    output = tmp_path / "fixture.xml"
    with isolated_db() as conn:
        conn.execute("UPDATE settings SET epg_output_path = ?", (str(output),))
        conn.execute(
            "INSERT INTO templates (name, template_type, title_format) "
            "VALUES ('fixture', 'team', 'Fixture game')"
        )
        template_id = conn.execute("SELECT id FROM templates WHERE name = 'fixture'").fetchone()[0]
        conn.execute(
            "INSERT INTO teams (provider, provider_team_id, primary_league, sport, "
            "team_name, channel_id, template_id, active) VALUES ('espn', '33', 'nfl', "
            "'football', 'Ravens', 'nfl', ?, 1)",
            (template_id,),
        )

    def generate():
        script.clear()
        result = run_full_generation(isolated_db)
        assert result.success, result.error
        with isolated_db() as conn:
            extra = json.loads(
                conn.execute(
                    "SELECT extra_metrics FROM processing_runs WHERE id = ?", (result.run_id,)
                ).fetchone()[0]
            )
        breakdown = extra["espn_http_attempts"]
        assert extra["espn_http_attempts_total"] == sum(breakdown.values()) == len(script.sends)
        return breakdown, output.read_text()

    breakdown, gated_xml = generate()
    scoreboards = len(script.of("scoreboard"))
    # Fixture reads only — the schedule and the scoreboards it is built from
    # — plus the status summary the postgame row selection already made.
    assert breakdown == {
        "generation:fixture_lookup:nfl:scoreboard": scoreboards,
        "generation:fixture_lookup:nfl:schedule": 1,
        "generation:template_rendering:nfl:summary": 1,
    }
    assert scoreboards >= 1

    monkeypatch.setattr("teamarr.consumers.team_epg._template_demand", lambda *a, **k: EVERYTHING)
    breakdown, forced_xml = generate()
    assert breakdown["generation:template_preview:nfl:summary"] == 1
    assert breakdown["generation:team_stats:nfl:teams"] == 2
    # Same guide either way.
    assert _xmltv_programmes(gated_xml) == _xmltv_programmes(forced_xml)
    assert [p[2] for p in _xmltv_programmes(gated_xml) if p[2] == "Fixture game"] == [
        "Fixture game"
    ]


# --- team channels ------------------------------------------------------------


def test_score_only_template_renders_a_zero_and_sends_nothing(
    transport, monkeypatch, isolated_db, clock
):
    script = Script()
    clock.install(script)
    transport(script)
    service = _service(monkeypatch)
    programme = _render(
        service,
        _event(service, clock.competitions[Schedule.LAST]),
        _team_options("{team_name} {final_score}"),
        RAVENS[0],
        "nfl",
    )
    assert programme.title == "Baltimore Ravens 0-24"
    assert script.sends == []


@pytest.mark.parametrize(
    ("title", "previewed"),
    [
        ("{game_preview.next}", [Schedule.NEXT]),
        ("{game_preview}", [Schedule.CURRENT, Schedule.NEXT]),
    ],
    ids=["next-only", "current-games"],
)
def test_preview_is_fetched_only_for_the_games_the_template_reads(
    transport, monkeypatch, isolated_db, clock, title, previewed
):
    script = Script()
    clock.install(script)
    transport(script)
    gated = _team_generate(_service(monkeypatch), _team_options(title))
    assert script.summary_ids(consumer="template_preview") == previewed
    assert script.team_ids() == []
    if title == "{game_preview.next}":
        # The next game's preview, not the current game's own.
        assert len([p for p in gated if p.title == "Bengals preview copy"]) == 1
        assert not [p for p in gated if p.title == "Chargers preview copy"]

    script.clear()
    monkeypatch.setattr("teamarr.consumers.team_epg._template_demand", lambda *a, **k: EVERYTHING)
    forced = _team_generate(_service(monkeypatch), _team_options(title))
    assert script.summary_ids(consumer="template_preview") == [Schedule.CURRENT, Schedule.NEXT]
    assert _shape(gated) == _shape(forced)


def test_a_result_on_last_reads_no_optional_data(transport, monkeypatch, isolated_db, clock):
    script = Script()
    clock.install(script)
    transport(script)
    options = _team_options("{team_name} {result_text.last} {opponent_the.last}")
    gated = _team_generate(_service(monkeypatch), options)
    # The schedule is read; nothing else is.
    assert {send.endpoint for send in script.sends} == {"schedule", "scoreboard"}
    assert _by_title(gated, "Baltimore Ravens lost to the Cleveland Browns")
    # The game in two days: the one before it has no result yet.
    assert _by_title(gated, "Baltimore Ravens the Los Angeles Chargers")

    script.clear()
    monkeypatch.setattr("teamarr.consumers.team_epg._template_demand", lambda *a, **k: EVERYTHING)
    forced = _team_generate(_service(monkeypatch), options)
    assert script.summary_ids(consumer="template_preview") == [Schedule.CURRENT, Schedule.NEXT]
    assert _shape(gated) == _shape(forced)


def test_disabled_filler_costs_nothing_and_an_enabled_row_costs_its_read(
    transport, monkeypatch, isolated_db, clock
):
    script = Script()
    clock.install(script)
    transport(script)
    row = {
        "priority": 100,
        "template": "Last time out: {opponent_the.last} ({opponent_record.last})",
    }
    filler = FillerConfig(
        pregame_enabled=False,
        postgame_enabled=False,
        idle_enabled=False,
        postgame_template=FillerTemplate(title="After the game"),
        postgame_rows=[row],
    )
    disabled = _team_options("{team_name} vs {opponent}", filler=filler)
    gated_disabled = _team_generate(_service(monkeypatch), disabled)
    assert {send.endpoint for send in script.sends} == {"schedule", "scoreboard"}

    script.clear()
    enabled = _team_options(
        "{team_name} vs {opponent}",
        filler=FillerConfig(**{**filler.__dict__, "postgame_enabled": True}),
    )
    gated_enabled = _team_generate(_service(monkeypatch), enabled)
    # One read for each opponent a built context holds as its last game —
    # the Browns and the Chargers behind the two programmes, the Chargers
    # and the Bengals behind the two postgame fillers. The followed team's
    # own payload is never read: the row names the opponent alone.
    assert sorted(script.team_ids()) == sorted([BROWNS[0], CHARGERS[0], BENGALS[0]])
    assert all(send.consumer == "team_stats" for send in script.of("teams"))
    assert script.summary_ids(consumer="template_preview") == []
    postgame = [p for p in gated_enabled if p.title == "After the game"]
    assert {p.description for p in postgame} == {
        "Last time out: the Los Angeles Chargers (5-6)",
        "Last time out: the Cincinnati Bengals (8-3)",
    }

    script.clear()
    monkeypatch.setattr("teamarr.consumers.team_epg._template_demand", lambda *a, **k: EVERYTHING)
    forced = _team_generate(_service(monkeypatch), enabled)
    assert script.summary_ids(consumer="template_preview") == [Schedule.CURRENT, Schedule.NEXT]
    assert _shape(gated_enabled) == _shape(forced)
    assert not [p for p in gated_disabled if p.title == "After the game"]


def _wolverines_service(transport, monkeypatch, clock, *, record="10-2"):
    script = Script()
    clock.install(script)
    if record is not None:
        script.teams[MICHIGAN[0]] = _team_payload(record=record)
    # None leaves Michigan unscripted: the wire answers with a payload whose
    # record list is empty, which the provider reads as no usable record.
    script.rankings["college-football"] = _polls({MICHIGAN[0]: 4})
    transport(script)
    service = _service(monkeypatch)
    game = _competition("900", datetime.now(UTC) + timedelta(days=1), MICHIGAN, OHIO_STATE)
    return script, service, _event(service, game, "ncaaf")


def test_records_only_then_a_ranking_condition_on_the_same_cache(
    transport, monkeypatch, isolated_db, clock
):
    script, service, event = _wolverines_service(transport, monkeypatch, clock)

    # Records only: the followed team's payload, the opponent untouched, no
    # poll read.
    records = _render(service, event, _team_options("{team_record}"), MICHIGAN[0], "ncaaf")
    assert records.title == "10-2"
    assert script.team_ids() == [MICHIGAN[0]]
    assert script.of("rankings") == []

    # A rank-dependent row on the same cache: the poll is read now, neither
    # payload is read again, and the rank is not blank.
    ranked = TeamEPGOptions(
        template=TemplateConfig(
            title_format="{team_name}",
            subtitle_format="",
            description_format="",
            conditional_descriptions=[
                {"condition": "is_ranked", "priority": 10, "title": "No. {team_rank} {team_name}"}
            ],
        ),
        filler_config=NO_FILLER,
    )
    programme = _render(service, event, ranked, MICHIGAN[0], "ncaaf")
    assert programme.title == "No. 4 Michigan Wolverines"
    assert script.team_ids() == [MICHIGAN[0]]
    assert len(script.of("rankings")) == 1
    stats = service.get_team_stats(MICHIGAN[0], "ncaaf")
    assert stats is not None and stats.rank == 4


def test_rank_only_then_records_read_the_poll_once(transport, monkeypatch, isolated_db, clock):
    script, service, event = _wolverines_service(transport, monkeypatch, clock)

    # Ranking only: the polls answer it; no team payload is read.
    rank = _render(service, event, _team_options("{team_rank_display}"), MICHIGAN[0], "ncaaf")
    assert rank.title == "#4"
    assert len(script.of("rankings")) == 1
    assert script.team_ids() == []

    # Then records: the team's own payload is read once, the opponent's not
    # at all, and the cached poll fills the rank.
    records = _render(service, event, _team_options("{team_record}"), MICHIGAN[0], "ncaaf")
    assert records.title == "10-2"
    assert script.team_ids() == [MICHIGAN[0]]
    assert len(script.of("rankings")) == 1
    stats = service.get_team_stats(MICHIGAN[0], "ncaaf")
    assert stats is not None and stats.rank == 4


def test_one_context_builder_never_answers_a_fuller_read_with_a_partial_one(
    transport, monkeypatch, isolated_db, clock
):
    script, service, event = _wolverines_service(transport, monkeypatch, clock)
    generator = TeamEPGGenerator(service)

    def render(title):
        return generator.render_event(
            event,
            team_id=MICHIGAN[0],
            league="ncaaf",
            channel_id="team",
            logo_url=None,
            options=_team_options(title),
        )

    assert render("{team_rank_display}").title == "#4"
    # The rank-only result above carries no record; this template wants both.
    assert render("{team_record} {team_rank_display}").title == "10-2 #4"
    assert script.team_ids() == [MICHIGAN[0]]
    assert len(script.of("rankings")) == 1


# --- record misses stay independent of the poll -------------------------------


def test_rank_survives_a_record_miss_across_rerenders(transport, monkeypatch, isolated_db, clock):
    """Rank-only → record-only → rank-only on one cache: both ranks show #4.

    The team payload answers with no usable record, so its read is
    negative-cached; that miss says nothing about the polls, which stay
    cached and keep answering the rank. The record itself stays absent —
    never a 0-0 — and neither cache entry is written again.
    """
    script, service, event = _wolverines_service(transport, monkeypatch, clock, record=None)

    rank = _render(service, event, _team_options("{team_rank_display}"), MICHIGAN[0], "ncaaf")
    assert rank.title == "#4"
    assert script.team_ids() == []
    assert len(script.of("rankings")) == 1

    record = _render(service, event, _team_options("{team_record}"), MICHIGAN[0], "ncaaf")
    assert record.title == ""
    assert script.team_ids() == [MICHIGAN[0]]
    assert len(script.of("rankings")) == 1

    rank_again = _render(service, event, _team_options("{team_rank_display}"), MICHIGAN[0], "ncaaf")
    assert rank_again.title == "#4"
    assert script.team_ids() == [MICHIGAN[0]]
    assert len(script.of("rankings")) == 1
    negated = [
        (value.get("__not_found__", False), ttl)
        for key, value, ttl in service._cache.set_calls
        if key == f"stats:ncaaf:{MICHIGAN[0]}"
    ]
    assert negated == [(True, CACHE_TTL_NEGATIVE)]
    polls = [ttl for key, _, ttl in service._cache.set_calls if key == "rankings:ncaaf"]
    assert polls == [CACHE_TTL_RANKINGS]


def test_a_record_miss_does_not_blank_a_later_rank(transport, monkeypatch, isolated_db, clock):
    """Record-first: the miss is negative-cached, the rank still shows #4."""
    script, service, event = _wolverines_service(transport, monkeypatch, clock, record=None)

    record = _render(service, event, _team_options("{team_record}"), MICHIGAN[0], "ncaaf")
    assert record.title == ""
    assert script.team_ids() == [MICHIGAN[0]]

    rank = _render(service, event, _team_options("{team_rank_display}"), MICHIGAN[0], "ncaaf")
    assert rank.title == "#4"
    assert len(script.of("rankings")) == 1
    assert script.team_ids() == [MICHIGAN[0]]

    # The negative entry still serves the payload read: nothing is sent again.
    script.clear()
    record_again = _render(service, event, _team_options("{team_record}"), MICHIGAN[0], "ncaaf")
    assert record_again.title == ""
    assert script.sends == []


def test_a_template_reading_both_survives_a_record_miss(transport, monkeypatch, isolated_db, clock):
    """{team_record} {team_rank_display} over a missed payload: #4, no 0-0."""
    script, service, event = _wolverines_service(transport, monkeypatch, clock, record=None)

    both = _render(
        service, event, _team_options("{team_record} {team_rank_display}"), MICHIGAN[0], "ncaaf"
    )
    assert both.title == "#4"
    assert script.team_ids() == [MICHIGAN[0]]
    assert len(script.of("rankings")) == 1
    # And the caches behind it keep their shape: the payload stays negative,
    # the poll stays cached, a rerender sends nothing.
    script.clear()
    again = _render(
        service, event, _team_options("{team_record} {team_rank_display}"), MICHIGAN[0], "ncaaf"
    )
    assert again.title == "#4"
    assert script.sends == []


# --- whose statistics a variable reads ----------------------------------------


def test_own_and_opponent_records_fetch_their_own_side(transport, monkeypatch, isolated_db, clock):
    """{team_record} costs the followed team's payload alone; {opponent_record}
    the game opponent's alone — from the home and the away perspective alike.
    A perspective variable ({home_team_record}) keeps both sides."""
    script = Script()
    clock.install(script)
    transport(script)
    game = clock.competitions[Schedule.LAST]  # Ravens host the Browns

    def render(title, team_id):
        # A fresh service per render — one cache, so the sends counted are
        # the sends this template alone costs.
        service = _service(monkeypatch)
        programme = _render(service, _event(service, game), _team_options(title), team_id, "nfl")
        sends = sorted(script.team_ids())
        script.clear()
        return programme, sends

    own_home, own_home_sends = render("{team_record}", RAVENS[0])
    assert own_home.title == "10-2"
    assert own_home_sends == [RAVENS[0]]

    own_away, own_away_sends = render("{team_record}", BROWNS[0])
    assert own_away.title == "3-9"
    assert own_away_sends == [BROWNS[0]]

    opp_home, opp_home_sends = render("{opponent_record}", RAVENS[0])
    assert opp_home.title == "3-9"
    assert opp_home_sends == [BROWNS[0]]

    opp_away, opp_away_sends = render("{opponent_record}", BROWNS[0])
    assert opp_away.title == "10-2"
    assert opp_away_sends == [RAVENS[0]]

    persp, persp_sends = render("{home_team_record} v {away_team_record}", RAVENS[0])
    assert persp.title == "10-2 v 3-9"
    assert persp_sends == sorted([RAVENS[0], BROWNS[0]])


def test_opponent_record_next_fetches_only_the_next_opponent(
    transport, monkeypatch, isolated_db, clock
):
    """{opponent_record.next} costs one payload — the Bengals, the next game's
    opponent — and neither the followed team nor the current game's."""
    script = Script()
    clock.install(script)
    transport(script)
    gated = _team_generate(_service(monkeypatch), _team_options("{opponent_record.next}"))
    assert script.team_ids() == [BENGALS[0]]
    assert all(send.consumer == "team_stats" for send in script.of("teams"))
    # The Bengals game is the next game: its programme renders the opponent's
    # record there; the current game's programme has no next record to show.
    assert len([p for p in gated if p.title == "8-3"]) == 1
    assert not [p for p in gated if p.title == "5-6"]

    script.clear()
    monkeypatch.setattr("teamarr.consumers.team_epg._template_demand", lambda *a, **k: EVERYTHING)
    forced = _team_generate(_service(monkeypatch), _team_options("{opponent_record.next}"))
    assert _shape(gated) == _shape(forced)


def test_conditions_fetch_the_sides_they_evaluate(transport, monkeypatch, isolated_db, clock):
    """An opponent-only rank condition is answered by the poll alone; a
    condition that reads both sides fetches both payloads and no poll."""
    script = Script()
    clock.install(script)
    script.teams[MICHIGAN[0]] = _team_payload(record="10-2")
    script.teams[OHIO_STATE[0]] = _team_payload(record="10-2", streak=1)
    script.rankings["college-football"] = _polls({MICHIGAN[0]: 4, OHIO_STATE[0]: 9})
    transport(script)
    game = _competition("900", datetime.now(UTC) + timedelta(days=1), MICHIGAN, OHIO_STATE)

    def options_with(condition):
        return TeamEPGOptions(
            template=TemplateConfig(
                title_format="{team_name}",
                subtitle_format="",
                description_format="",
                conditional_descriptions=[
                    {"condition": condition, "priority": 10, "title": "{opponent} are ranked"}
                ],
            ),
            filler_config=NO_FILLER,
        )

    event = _event(_service(monkeypatch), game, "ncaaf")
    opponent_only = _render(
        _service(monkeypatch), event, options_with("is_ranked_opponent"), MICHIGAN[0], "ncaaf"
    )
    assert opponent_only.title == "Ohio State Buckeyes are ranked"
    assert script.team_ids() == []
    assert len(script.of("rankings")) == 1

    script.clear()
    service = _service(monkeypatch)
    event = _event(service, game, "ncaaf")
    both_sides = _render(service, event, options_with("is_conference_game"), MICHIGAN[0], "ncaaf")
    assert sorted(script.team_ids()) == sorted([MICHIGAN[0], OHIO_STATE[0]])
    assert script.of("rankings") == []
    # Neither side carries conference data, so the row loses and the default
    # title stands.
    assert both_sides.title == "Michigan Wolverines"


# --- event channels -----------------------------------------------------------


def test_event_programme_channel_name_logo_and_filler_share_one_stats_read(
    transport, monkeypatch, isolated_db, clock
):
    from teamarr.consumers.lifecycle.service import ChannelLifecycleService

    script = Script()
    clock.install(script)
    transport(script)
    service = _service(monkeypatch)
    event = _event(service, clock.competitions[Schedule.CURRENT])
    template = EventTemplateConfig(
        channel_name_format="{home_team_abbrev} ({home_team_record})",
        title_format="{away_team} at {home_team}",
        subtitle_format="{venue_city}",
        description_format="{away_team_record} at {home_team_record}",
        program_art_url="{home_team_abbrev}/cover.png",
        event_channel_logo_url="{away_team_abbrev}/{home_team_record}.png",
    )

    # Lifecycle names the channel...
    lifecycle = ChannelLifecycleService(
        db_factory=isolated_db,
        sports_service=service,
        channel_manager=MagicMock(),
        logo_manager=MagicMock(),
        epg_manager=MagicMock(),
    )
    name = lifecycle._generate_channel_name(event, template, None)
    logo = lifecycle._resolve_logo_url(event, template, None)
    assert (name, logo) == ("BAL (10-2)", "LAC/10-2.png")
    assert sorted(script.team_ids()) == sorted([RAVENS[0], CHARGERS[0]])

    # ...the guide renders the programme and its channel from the same
    # reads, and the filler reads nothing more.
    generator = EventEPGGenerator(service)
    options = EventEPGOptions(template=template)
    programmes, channels = generator.generate_for_matched_streams(
        [{"stream": {"name": "Chargers at Ravens"}, "event": event}], options
    )
    assert channels[0].name == name == "BAL (10-2)"
    assert channels[0].icon == "LAC/10-2.png"
    assert programmes[0].icon == "BAL/cover.png"
    assert programmes[0].description == "5-6 at 10-2"
    filler = EventFillerGenerator(service).generate(
        event,
        "ch",
        EventFillerConfig(
            pregame_enabled=False,
            postgame_template=FillerTemplate(
                title="Final", description="{home_team_record} v {away_team_record}"
            ),
        ),
        EventFillerOptions(
            epg_start=datetime.now(UTC), epg_end=datetime.now(UTC) + timedelta(hours=12)
        ),
    )
    assert {p.description for p in filler} == {"10-2 v 5-6"}
    assert sorted(script.team_ids()) == sorted([RAVENS[0], CHARGERS[0]])
    # The event's own records (home_team_record reads the event first) cost
    # one preview read, shared by every consumer.
    assert script.summary_ids() == [Schedule.CURRENT]


# --- parity across the starter templates -------------------------------------


def _optional_sends(sends):
    counts: dict[str, int] = {}
    for send in sends:
        if send.consumer in OPTIONAL:
            counts[send.consumer] = counts.get(send.consumer, 0) + 1
    return counts


def test_starter_team_templates_render_identically_with_fewer_optional_reads(
    transport, monkeypatch, isolated_db, clock
):
    script = Script()
    clock.install(script)
    transport(script)
    with isolated_db() as conn:
        starters = conn.execute(
            "SELECT id, name FROM templates WHERE template_type = 'team' "
            "AND name LIKE '%(Starter)%' ORDER BY id"
        ).fetchall()
    assert starters
    gated_demand = team_epg._template_demand
    for template_id, name in starters:
        with isolated_db() as conn:
            template = get_template(conn, template_id)
            assert template is not None
            options = TeamEPGOptions(
                template=template_to_programme_config(template),
                filler_config=template_to_filler_config(template),
            )
        script.clear()
        gated = _team_generate(_service(monkeypatch), options)
        gated_sends = _optional_sends(script.sends)
        script.clear()
        monkeypatch.setattr(team_epg, "_template_demand", lambda *a, **k: EVERYTHING)
        forced = _team_generate(_service(monkeypatch), options)
        forced_sends = _optional_sends(script.sends)
        monkeypatch.setattr(team_epg, "_template_demand", gated_demand)
        assert _shape(gated) == _shape(forced), name
        assert sum(gated_sends.values()) <= sum(forced_sends.values()), (
            name,
            gated_sends,
            forced_sends,
        )
