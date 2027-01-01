"""Unified stream matcher - the main entry point for stream matching.

Replaces CachedMatcher and MultiLeagueMatcher with a cleaner architecture:
1. Classify streams (placeholder, team_vs_team, event_card)
2. Route to appropriate matcher
3. Track results with MatchOutcome system
4. Handle caching with method tracking

Usage:
    from teamarr.consumers.matching import StreamMatcher

    matcher = StreamMatcher(
        service=sports_data_service,
        db_factory=get_db,
        group_id=1,
        search_leagues=["nfl", "nba"],
    )

    result = matcher.match_all(streams, target_date)
    matcher.purge_stale()
"""

import logging
import os
import re
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import TypedDict
from zoneinfo import ZoneInfo

from teamarr.config import get_user_timezone
from teamarr.consumers.matching.classifier import (
    NASCAR_SERIES_WORDS,
    ClassifiedStream,
    CustomRegexConfig,
    StreamCategory,
    classify_stream,
    detect_nascar_series,
    detect_racing_series_leagues,
    has_racing_text_evidence,
)
from teamarr.consumers.matching.constants import MATCH_WINDOW_DAYS
from teamarr.consumers.matching.epg_index import EPGProgramIndex
from teamarr.consumers.matching.epg_matcher import build_match_input, should_attempt
from teamarr.consumers.matching.event_matcher import EventCardMatcher
from teamarr.consumers.matching.normalizer import slash_date_order
from teamarr.consumers.matching.racing_matcher import RacingMatcher
from teamarr.consumers.matching.result import (
    ExcludedReason,
    FailedReason,
    FilteredReason,
    MatchMethod,
    MatchOutcome,
    ResultAggregator,
)
from teamarr.consumers.matching.team_matcher import ANCHOR_MATCH_TOLERANCE_SECONDS, TeamMatcher
from teamarr.consumers.matching.tennis_matcher import TennisMatcher, has_court_evidence
from teamarr.consumers.racing_segments import nearest_session
from teamarr.consumers.stream_match_cache import (
    FAILED_MATCH_EVENT_ID,
    StreamMatchCache,
    compute_fingerprint,
    get_generation_counter,
    increment_generation_counter,
)
from teamarr.core import Event, IncompleteEvents
from teamarr.database.leagues import get_leagues_bulk
from teamarr.services import SportsDataService
from teamarr.utilities.call_metrics import carry_attempt_context
from teamarr.utilities.event_status import is_event_final
from teamarr.utilities.fuzzy_match import normalize_text
from teamarr.utilities.source_timing import carry_source_timing

logger = logging.getLogger(__name__)

# Concurrency for the event prefetch. Shares ESPN_MAX_WORKERS with the team
# scan and cache refresh so a user throttling DNS (PiHole, AdGuard) turns both
# down with one knob.
PREFETCH_MAX_WORKERS = int(os.environ.get("ESPN_MAX_WORKERS", 24))


@dataclass
class _PrefetchSlot:
    """One (league, date) cell of the prefetch window.

    Planning, fetching and assembly are three separate passes over these, so a
    slot carries both the decision made about it and the events that answered
    it. ``reused`` marks a slot already served from ``shared_events`` — it must
    not be written back, since it came from there.

    ``failed`` marks a slot whose fetch raised or returned incomplete coverage.
    Its available games can be matched, but it must not be written back:
    ``shared_events`` treats an empty-but-freshly-fetched entry as authoritative
    (``shared_events or not was_cache_only or ...``), so publishing one would
    silently blank that league/date for every later group in the run instead of
    letting them retry.
    """

    league: str
    fetch_date: date
    shared_key: str
    cache_only: bool
    is_tsdb: bool
    events: list[Event] = field(default_factory=list)
    reused: bool = False
    failed: bool = False


class _ExtractionFields(TypedDict):
    """The fields _extraction_fields fills. A TypedDict, not a plain dict, so
    pyright still checks the ** spread at each MatchedStreamResult call site."""

    parsed_team1: str | None
    parsed_team2: str | None
    detected_league: str | None
    extracted_date: str | None
    extracted_time: str | None
    extracted_tz: str | None


def _is_user_skip(results: "list[MatchedStreamResult]") -> bool:
    """Whether a stream's verdict is the user's own skip (#869)."""
    return bool(results) and results[0].filtered_reason is FilteredReason.USER_SKIPPED


def _extraction_fields(classified: ClassifiedStream) -> _ExtractionFields:
    """Classification metadata carried on every result for the preview modal.

    Built once here rather than at each construction site: the matcher has four
    of them (three early-return gates plus _outcome_to_result), and #660 is the
    standing lesson that near-identical copies in this file drift apart.
    """
    league_hint = classified.league_hint
    normalized = classified.normalized
    return {
        "parsed_team1": classified.team1,
        "parsed_team2": classified.team2,
        # Multi-league hints are stored comma-separated.
        "detected_league": (
            ", ".join(league_hint) if isinstance(league_hint, list) else league_hint
        ),
        "extracted_date": (
            normalized.extracted_date.isoformat() if normalized.extracted_date else None
        ),
        "extracted_time": (
            normalized.extracted_time.strftime("%H:%M:%S") if normalized.extracted_time else None
        ),
        "extracted_tz": normalized.extracted_tz,
    }


# How many attempted-but-unbound guide programmes a preview row keeps per
# channel (#1026). The full guide is thousands of entries and mostly noise;
# these are only the ones that looked like a game and bound nothing.
EPG_UNBOUND_PROGRAMMES_MAX = 25


@dataclass
class MatchedStreamResult:
    """Result of matching a single stream.

    This is the business-level result that combines:
    - Match outcome from MatchOutcome
    - Inclusion decision (business rules)
    - Classification data from ClassifiedStream
    """

    stream_name: str
    stream_id: int

    # Match outcome
    matched: bool
    event: Event | None = None
    league: str | None = None

    # Inclusion decision
    included: bool = False
    exclusion_reason: str | None = None  # Human-readable string

    # Method tracking
    match_method: MatchMethod | None = None
    confidence: float = 0.0
    from_cache: bool = False
    origin_match_method: str | None = None  # For cache hits: original method (fuzzy, alias, etc.)

    # EPG matches: the program's broadcast slot, used by the lifecycle layer
    # (183.5) as the attach/detach window for time-shared linear streams.
    epg_program_start: datetime | None = None
    epg_program_end: datetime | None = None
    # EPG matches: the programme's title|sub_title, for exception keywords (#829).
    epg_program_title: str | None = None

    # Classification info
    category: StreamCategory | None = None
    parsed_team1: str | None = None
    parsed_team2: str | None = None
    detected_league: str | None = None
    card_segment: str | None = None  # For UFC: "early_prelims", "prelims", "main_card"
    extracted_date: str | None = None
    extracted_time: str | None = None
    extracted_tz: str | None = None

    # Exception handling
    exception_keyword: str | None = None

    # Feed separation
    feed_hint: str | None = None  # "home" or "away" if detected
    # TEAM_ONLY (#489): which event side the branded team is ("home"/"away").
    # The lifecycle persists that side's team id per-stream for ordering rules.
    matched_side: str | None = None

    # Detailed reason enums from MatchOutcome (preserved for type-safe access)
    failed_reason: FailedReason | None = None
    filtered_reason: FilteredReason | None = None
    excluded_reason: ExcludedReason | None = None
    detail: str | None = None  # Additional context from matching
    # Guide programmes that looked like games and bound nothing, each with its
    # own reason (#1026). Preview only; never persisted.
    epg_programmes: list[dict] | None = None

    @property
    def is_exception(self) -> bool:
        return self.exception_keyword is not None


@dataclass
class BatchMatchResult:
    """Result of matching a batch of streams."""

    results: list[MatchedStreamResult] = field(default_factory=list)
    target_date: date | None = None
    leagues_searched: list[str] = field(default_factory=list)
    include_leagues: list[str] = field(default_factory=list)

    # Cache stats
    cache_hits: int = 0
    cache_misses: int = 0

    # What this batch's names said about the source's slash dates (#1429):
    # True day/month, False month/day, None nothing. The processor stores a
    # verdict on the source so a later batch that says nothing keeps it.
    slash_date_order: bool | None = None

    # Aggregated stats
    aggregator: ResultAggregator = field(default_factory=ResultAggregator)

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def matched_count(self) -> int:
        """Count of matched *results* — match VOLUME, not stream coverage.

        One source stream can yield many matched results (a linear/EPG stream
        legitimately matches many events/day; TEAM_ONLY templates also fan out),
        so this can exceed the number of streams. Use ``matched_stream_count``
        for a 0–100% coverage rate; use this for "matches produced".
        """
        return sum(1 for r in self.results if r.matched)

    @property
    def matched_stream_count(self) -> int:
        """Count of distinct source streams that matched ≥1 event (coverage numerator)."""
        return len({r.stream_id for r in self.results if r.matched})

    @property
    def unmatched_stream_count(self) -> int:
        """Distinct source streams with no match (coverage; excludes exceptions).

        A stream whose name failed but whose EPG program matched counts as
        matched, so it is excluded here via set difference — a stream is never
        counted in both matched and unmatched.
        """
        matched_ids = {r.stream_id for r in self.results if r.matched}
        candidate_ids = {r.stream_id for r in self.results if not r.is_exception}
        return len(candidate_ids - matched_ids)

    @property
    def included_count(self) -> int:
        """Count of streams that will be included in output (matched AND not excluded)."""
        return sum(1 for r in self.results if r.included)

    @property
    def unmatched_count(self) -> int:
        """Count of streams that failed to match."""
        return sum(1 for r in self.results if not r.matched and not r.is_exception)

    @property
    def excluded_count(self) -> int:
        """Count of streams that matched but were excluded."""
        return sum(1 for r in self.results if r.matched and not r.included)

    @property
    def cache_hit_rate(self) -> float:
        total = self.cache_hits + self.cache_misses
        return self.cache_hits / total if total > 0 else 0.0


# --- Negative match caching (#754) -----------------------------------------
#
# 49% of match time goes to streams that never match, and a failing stream
# costs about what a matching one does (1.19ms vs 1.33ms). The same streams
# fail identically every run, so the verdict is worth remembering.
#
# ALLOWLIST, NEVER A DENYLIST. A FailedReason absent from this set is not
# cached, so adding a reason can never silently start suppressing matches —
# the failure mode here is invisible (a match that simply stops appearing),
# which is exactly the kind that must not be opt-out.
#
# Membership was measured, not guessed: for every stream that failed in run N,
# how often did it match in run N+1? Replayed over 24 consecutive production
# run pairs (~123,000 observations):
#
#   team1/team2_not_found      0 of   7,746   0.000%
#   no_tennis_match            0 of   5,436   0.000%
#   tennis_matchup_unknown     0 of     864   0.000%
#   fixture_not_in_league      3 of  14,973   0.020%
#   no_event_found            16 of  39,933   0.040%
#   ---- excluded below this line ----
#   no_epg_program_match      47 of  14,042   0.335%
#   no_event_card_match        8 of   1,579   0.507%
#   date_mismatch              6 of     543   1.105%
#
# The excluded three are an order of magnitude churnier: they depend on the
# event set moving under the stream rather than on anything stable about it.
# DATE_MISMATCH is the clearest case — it exists precisely because the dates
# disagreed, and that is what changes.
_CACHEABLE_FAILED_REASONS = frozenset(
    {
        FailedReason.TEAM1_NOT_FOUND,
        FailedReason.TEAM2_NOT_FOUND,
        FailedReason.BOTH_TEAMS_NOT_FOUND,
        FailedReason.FIXTURE_NOT_IN_LEAGUE,
        FailedReason.NO_EVENT_FOUND,
        FailedReason.NO_TENNIS_MATCH,
        FailedReason.TENNIS_MATCHUP_UNKNOWN,
        # Deliberately NOT cacheable: EVENT_BEYOND_WINDOW flips the moment the
        # event enters the fetch window, and FIXTURE_LEAGUE_NOT_SUBSCRIBED flips
        # the moment the user subscribes the league — a cached verdict would
        # suppress the match both changes were meant to enable (#754/#791).
    }
)


def _negative_cache_enabled() -> bool:
    """Whether failed matches are remembered between runs (#754). Default ON.

    Explicit 0 opts out. Read per call so overrides and tests can toggle it
    without reloading the module — same convention as
    TEAMARR_TOKEN_INDEX.
    """
    return os.environ.get("TEAMARR_NEGATIVE_CACHE", "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _description_name_forms(team) -> list[str]:
    """Normalised spellings of a team a guide description might carry (#1125).

    The full name, the short name and ESPN's ``location`` — plus every
    leading run of two or more tokens of the full name, the #650 rule: ESPN
    abbreviates the SCHOOL for college ("Kennesaw State Owls" is short-named
    "Kennesaw St"), so a Gracenote description reading "Liberty at Kennesaw
    State" matched neither form and the #540 fallback refused every college
    team with "State" in its name. Forms shorter than three characters are
    dropped; the result is longest first.
    """
    forms: set[str] = set()
    for form in (team.name, team.short_name, getattr(team, "location", None)):
        form_norm = normalize_text(form or "")
        if len(form_norm) >= 3:
            forms.add(form_norm)
    name_tokens = normalize_text(team.name or "").split()
    for n in range(2, len(name_tokens)):
        forms.add(" ".join(name_tokens[:n]))
    return sorted(forms, key=len, reverse=True)


class StreamMatcher:
    """Unified stream matcher with classification and caching.

    Matches streams to events using:
    1. Classification: placeholder, team_vs_team, event_card
    2. Routing: TeamMatcher for team sports, EventCardMatcher for UFC/boxing
    3. Caching: fingerprint cache with method tracking
    """

    def __init__(
        self,
        service: SportsDataService,
        db_factory,
        group_id: int,
        search_leagues: list[str],
        include_leagues: list[str] | None = None,
        include_final_events: bool = False,
        sport_durations: dict[str, float] | None = None,
        user_tz: ZoneInfo | None = None,
        generation: int | None = None,
        custom_regex_teams: str | None = None,
        custom_regex_teams_enabled: bool = False,
        custom_regex_date: str | None = None,
        custom_regex_date_enabled: bool = False,
        custom_regex_month: str | None = None,
        custom_regex_month_enabled: bool = False,
        custom_regex_day: str | None = None,
        custom_regex_day_enabled: bool = False,
        custom_regex_time: str | None = None,
        custom_regex_time_enabled: bool = False,
        custom_regex_league: str | None = None,
        custom_regex_league_enabled: bool = False,
        custom_regex_fighters: str | None = None,
        custom_regex_fighters_enabled: bool = False,
        custom_regex_event_name: str | None = None,
        custom_regex_event_name_enabled: bool = False,
        days_ahead: int | None = None,
        shared_events: dict[str, tuple[list[Event], bool]] | None = None,
        stream_timezone: str | None = None,
        feed_home_terms: list[str] | None = None,
        feed_away_terms: list[str] | None = None,
        name_match_enabled: bool = True,
        team_streams_enabled: bool = False,
        skip_streaming_only_team_feeds: bool = False,
        slash_dates_day_first: bool | None = None,
        tennis_majors_only: bool = False,
        epg_index: "EPGProgramIndex | None" = None,
        cache: StreamMatchCache | None = None,
    ):
        """Initialize the matcher.

        Args:
            service: Sports data service
            db_factory: Database connection factory
            group_id: Event group ID for cache fingerprints
            search_leagues: Leagues to search for events
            include_leagues: Whitelist of leagues to include (None = all search_leagues)
            include_final_events: Include completed events
            sport_durations: Sport duration settings
            user_tz: User timezone for date calculations
            generation: Cache generation counter (if None, will be fetched/incremented)
            custom_regex_teams: Custom regex pattern for extracting team names
            custom_regex_teams_enabled: Whether custom regex for teams is enabled
            custom_regex_date: Custom regex pattern for extracting date
            custom_regex_date_enabled: Whether custom regex for date is enabled
            custom_regex_time: Custom regex pattern for extracting time
            custom_regex_time_enabled: Whether custom regex for time is enabled
            custom_regex_league: Custom regex pattern for extracting league hint
            custom_regex_league_enabled: Whether custom regex for league is enabled
            custom_regex_fighters: Custom regex for extracting fighter names (Combat/Event Card)
            custom_regex_fighters_enabled: Whether custom regex for fighters is enabled
            custom_regex_event_name: Custom regex for extracting the event/card name
            custom_regex_event_name_enabled: Whether custom regex for event name is enabled
            days_ahead: Days to look ahead for events (if None, loaded from settings)
            shared_events: Shared events cache dict (keyed by "league:date") to reuse
                           across multiple matchers in a single generation run.
                           Values are (events, was_cache_only) tuples where was_cache_only
                           indicates if the result came from a cache-only lookup.
            stream_timezone: IANA timezone for interpreting stream dates (group setting)
            feed_home_terms: Terms indicating home feed (e.g., ["HOME"])
            feed_away_terms: Terms indicating away feed (e.g., ["AWAY"])
        """
        self._service = service
        self._db_factory = db_factory
        self._group_id = group_id
        self._search_leagues = search_leagues
        self._include_leagues = set(search_leagues if include_leagues is None else include_leagues)
        self._include_final_events = include_final_events
        self._sport_durations = sport_durations or {}
        self._user_tz = user_tz or get_user_timezone()

        # Stream timezone (group setting) - convert IANA string to ZoneInfo
        self._stream_tz: ZoneInfo | None = None
        if stream_timezone:
            try:
                self._stream_tz = ZoneInfo(stream_timezone)
            except (KeyError, ValueError):
                logger.warning("[MATCHER] Invalid stream_timezone: %s", stream_timezone)

        # Load days_ahead from settings if not provided
        if days_ahead is None:
            with db_factory() as conn:
                row = conn.execute(
                    "SELECT event_match_days_ahead FROM settings WHERE id = 1"
                ).fetchone()
                days_ahead = (
                    row["event_match_days_ahead"] if row and row["event_match_days_ahead"] else 3
                )
        self._days_ahead = days_ahead

        # Custom regex configuration - create if any pattern is enabled
        has_custom_regex = (
            (custom_regex_teams_enabled and custom_regex_teams)
            or (custom_regex_date_enabled and custom_regex_date)
            or (custom_regex_month_enabled and custom_regex_month)
            or (custom_regex_day_enabled and custom_regex_day)
            or (custom_regex_time_enabled and custom_regex_time)
            or (custom_regex_league_enabled and custom_regex_league)
            or (custom_regex_fighters_enabled and custom_regex_fighters)
            or (custom_regex_event_name_enabled and custom_regex_event_name)
        )
        # Whether this source writes slash dates day/month (#1429). Each
        # batch is asked in match_all; a batch that does not say keeps the
        # order the source last showed (`slash_dates_day_first`, stored on
        # the source by the processor).
        self._remembered_day_first = slash_dates_day_first
        self._day_first_dates = bool(slash_dates_day_first)
        self._custom_regex = (
            CustomRegexConfig(
                teams_pattern=custom_regex_teams,
                teams_enabled=custom_regex_teams_enabled,
                date_pattern=custom_regex_date,
                date_enabled=custom_regex_date_enabled,
                month_pattern=custom_regex_month,
                month_enabled=custom_regex_month_enabled,
                day_pattern=custom_regex_day,
                day_enabled=custom_regex_day_enabled,
                time_pattern=custom_regex_time,
                time_enabled=custom_regex_time_enabled,
                league_pattern=custom_regex_league,
                league_enabled=custom_regex_league_enabled,
                fighters_pattern=custom_regex_fighters,
                fighters_enabled=custom_regex_fighters_enabled,
                event_name_pattern=custom_regex_event_name,
                event_name_enabled=custom_regex_event_name_enabled,
            )
            if has_custom_regex
            else None
        )

        # Feed separation terms
        self._feed_home_terms = feed_home_terms
        self._feed_away_terms = feed_away_terms
        self._name_match_enabled = name_match_enabled
        self._team_streams_enabled = team_streams_enabled
        self._skip_streaming_only_team_feeds = skip_streaming_only_team_feeds

        # Initialize cache
        self._cache = cache or StreamMatchCache(db_factory)
        # Use provided generation or fetch current
        self._generation = generation or get_generation_counter(db_factory)
        self._generation_provided = generation is not None
        # Fingerprints of the streams the user skipped in this group (#869);
        # None = not loaded yet. Reloaded at the start of every batch.
        self._skipped_fingerprints: set[str] | None = None

        # Initialize sub-matchers
        self._team_matcher = TeamMatcher(
            service,
            self._cache,
            days_ahead=self._days_ahead,
            db_factory=db_factory,
            include_leagues=self._include_leagues,
        )
        self._event_matcher = EventCardMatcher(service, self._cache)
        self._racing_matcher = RacingMatcher(
            service, self._cache, db_factory=db_factory, days_ahead=self._days_ahead
        )
        self._tennis_matcher = TennisMatcher(
            service, self._cache, majors_only=tennis_majors_only, days_ahead=self._days_ahead
        )
        # EPG tennis programmes that could not be resolved to a matchup, per
        # tvg_id (mf7.9) — surfaced on the linear stream's result in
        # _reconcile_epg when nothing else matched.
        self._epg_tennis_unknown: dict[str, list[str]] = {}
        # Per-tvg_id summary of an EPG pass that attempted programmes but
        # matched none (#683) — surfaced as NO_EPG_PROGRAM_MATCH + detail on
        # the linear stream's failure row instead of the bare catch-all.
        # Keyed (not popped): mirrors of one linear channel share the tvg_id
        # and every one of them should carry the same diagnosis.
        self._epg_no_match: dict[str, str] = {}
        # Per tvg_id: the attempted programmes that bound nothing, with the
        # reason each one failed, capped (#1026).
        self._epg_unbound: dict[str, list[dict]] = {}

        # League event types + sports cache
        self._league_event_types: dict[str, str] = {}
        self._league_sports: dict[str, str] = {}

        # Shared events cache (cross-matcher in a single generation run)
        # Keys are "league:date" strings, values are (events, was_cache_only) tuples
        self._shared_events = shared_events

        # Prefetched events (populated in match_all for multi-league matching)
        self._prefetched_events: dict[str, list[Event]] | None = None

        # EPG program index (epic teamarr-183). When present (group opted in
        # via 183.6), the matcher augments name matching with EPG-title matching
        # for streams carrying a tvg_id. None = no EPG matching (default).
        self._epg_index = epg_index

        # Per-run memo of EPG-title match plans keyed by tvg_id. Many streams
        # share one guide channel (726 streams / 89 tvg_ids on a typical
        # channel-source group), and the classify+route work depends only on
        # the tvg_id's program timeline — not the stream — so compute it once
        # and materialize per-stream results from the shared plan.
        self._epg_plan_by_tvg: dict[str, list[tuple[MatchOutcome, ClassifiedStream]]] = {}

    def match_all(
        self,
        streams: list[dict],
        target_date: date,
        progress_callback: Callable | None = None,
        status_callback: Callable[[str], None] | None = None,
    ) -> BatchMatchResult:
        """Match all streams to events.

        Args:
            streams: List of dicts with 'id' and 'name' keys
            target_date: Date to match events for
            progress_callback: Optional callback(current, total, stream_name, matched)
            status_callback: Optional callback(status_message) for status updates

        Returns:
            BatchMatchResult with all results
        """
        logger.debug(
            "[STARTED] Stream matching: %d streams, %d leagues, date=%s",
            len(streams),
            len(self._search_leagues),
            target_date,
        )

        # Only increment generation if not provided from parent run
        # (When called as part of full EPG generation, generation is shared across groups)
        if not self._generation_provided:
            self._generation = increment_generation_counter(self._db_factory)

        # Load league event types
        self._load_league_event_types()

        # The user's skips for this source, read once per batch (#869)
        self._skipped_fingerprints = None

        # Learn the source's date format from the whole batch (#474): the
        # custom date regex describes where the date lives; the batch shows
        # how it's formatted (one 16/07 proves the source is day-first).
        if self._custom_regex is not None:
            self._custom_regex.learn_date_format(s.get("name", "") for s in streams)

        # The same for the built-in extraction (#1429): "2/1" is 2 January
        # for a provider that writes day/month, and only the source's other
        # streams say so.
        learned_order = slash_date_order(s.get("name", "") for s in streams)
        self._learned_slash_order = learned_order
        self._day_first_dates = (
            learned_order if learned_order is not None else bool(self._remembered_day_first)
        )
        if learned_order is not None and learned_order != bool(self._remembered_day_first):
            logger.info(
                "[CLASSIFY] Slash dates in this source are read %s",
                "day/month" if learned_order else "month/day",
            )

        # Prefetch events for multi-league matching (significant performance boost)
        # This fetches events ONCE for all streams instead of per-stream
        if len(self._search_leagues) > 1:
            self._prefetch_events(target_date, status_callback=status_callback)
        else:
            self._prefetched_events = None

        # Teach the identity index the batch's schedule before the first
        # stream is looked up (#912): a cached failure is replayed without ever
        # reaching the candidate loop that would have taught it, so the lesson
        # — and the cache invalidation it triggers — has to come first.
        if self._prefetched_events:
            self._team_matcher.learn_events(
                event for events in self._prefetched_events.values() for event in events
            )

        result = BatchMatchResult(
            target_date=target_date,
            leagues_searched=self._search_leagues,
            include_leagues=list(self._include_leagues),
            slash_date_order=self._learned_slash_order,
        )

        total_streams = len(streams)
        # One DB connection for the whole batch's cache traffic (2-3 cache
        # round-trips per stream otherwise each open a fresh connection).
        with self._cache.session():
            for idx, stream in enumerate(streams, 1):
                stream_id = stream.get("id", 0)
                stream_name = stream.get("name", "")

                name_results = self._match_single(
                    stream_id=stream_id,
                    stream_name=stream_name,
                    target_date=target_date,
                    remember_failure=False,
                )
                match_results = name_results

                # EPG augmentation (epic 183.4): for streams carrying a tvg_id in an
                # EPG-enabled group, also match via EPG program titles and reconcile.
                tvg_id = stream.get("tvg_id")
                if _is_user_skip(match_results):
                    # A skipped stream is skipped on every path (#869): its
                    # guide programmes are not consulted either.
                    pass
                elif guide_unavailable := getattr(self._epg_index, "unavailable", None):
                    # The guide could not be read this run (#1029) — say so,
                    # rather than leave the name path's skip on every stream.
                    self._mark_epg_unavailable(match_results, guide_unavailable)
                elif self._epg_index is not None and tvg_id:
                    epg_results = self._match_via_epg(
                        stream_id=stream_id,
                        stream_name=stream_name,
                        tvg_id=tvg_id,
                        target_date=target_date,
                    )
                    match_results = self._reconcile_epg(match_results, epg_results, tvg_id)
                elif self._epg_index is not None:
                    # EPG-enabled group, but nothing to look a guide up by.
                    self._mark_no_epg_channel(match_results, None)

                # Record negative-cache failures only AFTER EPG reconciliation (#1264):
                # a stream that failed by name but matched via EPG must not persist a
                # __FAILED__ row in stream_match_cache (or keep a stale one from a
                # previous run when EPG now matches).
                if any(r.matched for r in match_results):
                    if self._db_factory is not None and any(
                        r.from_cache and not r.matched for r in name_results
                    ):
                        self._cache.delete(self._group_id, stream_id, stream_name, failed_only=True)
                elif not any(r.from_cache for r in match_results):
                    self._remember_failure(
                        match_results,
                        stream_id,
                        stream_name,
                        target_date=target_date,
                    )

                # Track cache stats and accumulate (TEAM_ONLY may return multiple results)
                any_matched = False
                for match_result in match_results:
                    if match_result.from_cache:
                        result.cache_hits += 1
                    else:
                        result.cache_misses += 1
                    result.results.append(match_result)
                    if match_result.matched:
                        any_matched = True

                # Report per-stream progress (report once per source stream)
                if progress_callback:
                    progress_callback(idx, total_streams, stream_name, any_matched)

        logger.info(
            "[COMPLETED] Stream matching: %d/%d matched (%d included), cache_hit_rate=%.1f%%",
            result.matched_count,
            result.total,
            result.included_count,
            result.cache_hit_rate * 100,
        )

        return result

    def _prefetch_events(
        self,
        target_date: date,
        status_callback: Callable[[str], None] | None = None,
    ) -> None:
        """Prefetch all events for multi-league matching.

        For groups with many leagues (e.g., 278 leagues), fetching events
        per-stream is extremely slow (278 leagues × 15 days × 400 streams).
        Instead, fetch all events ONCE and reuse for all streams.

        Strategy:
        - Check shared_events first (reuse from prior groups in same generation)
        - Past dates: always cache-only (for stats tracking)
        - Today: fetch from API for group's configured leagues, cache for others
        - Future days: fetch from API ONLY for group's configured leagues
        - TSDB leagues: always cache-only

        Results are stored in shared_events (if provided) for reuse by subsequent
        matchers within the same generation run.

        Args:
            target_date: Target date for event matching
            status_callback: Optional callback(status_message) for status updates
        """
        # Rebuilt, never mutated in place. TeamMatcher memoizes its flattened
        # candidate lists against this dict's *identity* (_prefetched_candidates),
        # so mutating it after the fact would leave those memos serving stale
        # candidates for the rest of the batch. Replace the dict; don't edit it.
        self._prefetched_events = {}
        total_events = 0
        shared_hits = 0

        total_leagues = len(self._search_leagues)

        # Pass 1 (sequential): decide, for every league x date in the window,
        # whether the answer is already in shared_events or still has to be
        # fetched. Every shared_key is distinct, so no slot in this plan depends
        # on another's result — which is what makes pass 2 safe to parallelize.
        plan: list[list[_PrefetchSlot]] = []
        for league in self._search_leagues:
            is_tsdb = self._service.get_provider_name(league) == "tsdb"
            is_group_league = league in self._include_leagues
            slots: list[_PrefetchSlot] = []

            # Range: from -MATCH_WINDOW_DAYS to +days_ahead (inclusive)
            for offset in range(-MATCH_WINDOW_DAYS, self._days_ahead + 1):
                fetch_date = target_date + timedelta(days=offset)
                shared_key = f"{league}:{fetch_date.isoformat()}"

                # Cache-only rules:
                # - TSDB (non-subscribed): cache-only to avoid rate limits
                # - TSDB (subscribed): fetch from API like any other provider
                # - Older past (2+ days): always cache-only
                # - Yesterday: fetch from API (today's 30min TTL expires
                #   before next day's run can use it as cache)
                # - Future days: only fetch from API for group's configured leagues
                # - Today: fetch from API for group's leagues, cache for others
                if (is_tsdb and not is_group_league) or offset < -1:
                    cache_only = True
                elif offset == -1:
                    # Yesterday: fetch from API for group's leagues
                    cache_only = not is_group_league
                elif offset > 0:
                    # Future days: only fetch from API for group's leagues
                    cache_only = not is_group_league
                else:
                    # Today: fetch from API for group's leagues, cache for others
                    cache_only = not is_group_league

                slot = _PrefetchSlot(
                    league=league,
                    fetch_date=fetch_date,
                    shared_key=shared_key,
                    cache_only=cache_only,
                    is_tsdb=is_tsdb,
                )

                # Check shared events cache first (from prior groups in same run)
                if self._shared_events is not None and shared_key in self._shared_events:
                    shared_events, was_cache_only = self._shared_events[shared_key]

                    # Use shared result if:
                    # - It has events (data is valid regardless of how it was fetched)
                    # - OR it was fetched with API available (empty is legitimate)
                    # - OR current group doesn't need this league anyway
                    # Don't use if: empty + was_cache_only + we need this league
                    # (empty from cache miss shouldn't block groups that need API data)
                    if shared_events or not was_cache_only or not is_group_league:
                        slot.events = shared_events
                        slot.reused = True
                        shared_hits += 1
                slots.append(slot)
            plan.append(slots)

        # Pass 2: fill the slots that still need a service call. Network-bound
        # fetches (cache_only=False) go out concurrently — the window is
        # ~11 dates deep per league, and serializing every one of them was the
        # single longest stretch of dead wall-clock time in a run. Cache-only
        # slots stay inline: they never touch the network, so a thread would
        # only add GIL hand-off to pure deserialization work.
        #
        # TSDB is excluded from the pool on purpose. Its client serializes on a
        # rate limiter that sleeps while holding its lock, so concurrent callers
        # would queue up inside that sleep rather than overlap — all the cost of
        # threads, none of the overlap.
        pending = [s for row in plan for s in row if not s.reused]
        concurrent_slots = [s for s in pending if not s.cache_only and not s.is_tsdb]
        inline_slots = [s for s in pending if s.cache_only or s.is_tsdb]

        service_calls = len(pending)

        def _record(slot: _PrefetchSlot, exc: Exception) -> None:
            """One slot's failure must neither kill the batch nor be cached."""
            logger.warning("[PREFETCH] %s %s failed: %s", slot.league, slot.fetch_date, exc)
            slot.events = []
            slot.failed = True

        if concurrent_slots:
            workers = min(PREFETCH_MAX_WORKERS, len(concurrent_slots))
            get_events = carry_attempt_context(carry_source_timing(self._service.get_events))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="prefetch") as executor:
                futures = {
                    executor.submit(
                        get_events,
                        slot.league,
                        slot.fetch_date,
                        cache_only=slot.cache_only,
                    ): slot
                    for slot in concurrent_slots
                }
                for future in as_completed(futures):
                    slot = futures[future]
                    try:
                        slot.events = future.result()
                    except Exception as e:  # noqa: BLE001 - see _record
                        _record(slot, e)

        # Isolated per slot exactly like the concurrent path above. TSDB runs
        # here and is the flakiest fetch we make (rate-limited), so
        # letting it propagate would let one league take down the whole
        # prefetch for every other league.
        for slot in inline_slots:
            try:
                slot.events = self._service.get_events(
                    slot.league, slot.fetch_date, cache_only=slot.cache_only
                )
            except Exception as e:  # noqa: BLE001 - see _record
                _record(slot, e)

        # Pass 3 (sequential): assemble in league order and publish to
        # shared_events, exactly as the serial version did.
        for league_idx, (league, slots) in enumerate(zip(self._search_leagues, plan, strict=True)):
            league_events: list[Event] = []
            for slot in slots:
                league_events.extend(slot.events)
                if isinstance(slot.events, IncompleteEvents):
                    slot.failed = True
                # Reused slots came FROM shared_events; failed slots know
                # nothing (see _PrefetchSlot). Neither is ours to publish.
                if self._shared_events is not None and not slot.reused and not slot.failed:
                    self._shared_events[slot.shared_key] = (slot.events, slot.cache_only)

            if league_events:
                self._prefetched_events[league] = league_events
                total_events += len(league_events)

            # Report progress periodically (every 20 leagues or at end)
            if status_callback and (league_idx % 20 == 0 or league_idx == total_leagues - 1):
                status_callback(
                    f"Prefetching events: {league_idx + 1}/{total_leagues} leagues "
                    f"({total_events} events, {shared_hits} reused)"
                )

        failed_slots = [s for s in pending if s.failed]
        if failed_slots:
            # One line to grep for during a dev soak: a burst here (429s from a
            # provider under the prefetch's concurrency) is the signal to turn
            # PREFETCH_MAX_WORKERS down.
            logger.warning(
                "[PREFETCH] %d/%d fetches failed and were NOT cached; affected leagues: %s",
                len(failed_slots),
                service_calls,
                ", ".join(sorted({s.league for s in failed_slots})),
            )

        logger.debug(
            f"Prefetched {total_events} events from {len(self._prefetched_events)} leagues "
            f"(window: -{MATCH_WINDOW_DAYS} to +{self._days_ahead} days, "
            f"shared_hits={shared_hits}, service_calls={service_calls}, "
            f"concurrent={len(concurrent_slots)}, failed={len(failed_slots)})"
        )

    def _match_single(
        self,
        stream_id: int,
        stream_name: str,
        target_date: date,
        *,
        remember_failure: bool = True,
    ) -> list[MatchedStreamResult]:
        """Match a single stream. Returns a list — usually one element, but TEAM_ONLY
        streams can fan out to multiple results (one per matched event)."""
        # Step 1: Classify the stream
        # Determine event type from configured leagues
        league_event_type = self._get_dominant_event_type()
        event_league_sport = self._get_event_league_sport()

        classified = classify_stream(
            stream_name,
            league_event_type,
            self._custom_regex,
            self._feed_home_terms,
            self._feed_away_terms,
            event_league_sport=event_league_sport,
            stream_id=stream_id,
            day_first_dates=self._day_first_dates,
        )

        # A stream the user skipped stays skipped however it would have been
        # matched (#869). Checked here, before routing, because only the
        # team-vs-team matcher ever read the skip: team streams never look at
        # the cache, guide-anchored matches bypass it, and the event-card,
        # racing and tennis matchers used to delete the row.
        skipped = self._user_skipped(classified, stream_id, stream_name)
        if skipped is not None:
            return skipped

        # Step 2: Handle placeholders (streams that couldn't be classified)
        # Note: Placeholder pattern detection and unsupported sports filtering
        # is now handled by StreamFilter before streams reach the matcher.
        # This handles streams that passed filtering but still can't be classified
        # (e.g., no separator found, no custom regex match).
        if classified.category == StreamCategory.PLACEHOLDER:
            # A racing stream with a timestamp but no separator ("US (Peacock
            # 031) | IMSA CTMP Grand Prix (2026-07-12 14:00:00)") classifies
            # PLACEHOLDER — a date/time was extracted, so _classify_team_only
            # refuses it and nothing else fits. Give the racing fallback a
            # chance before writing it off as unclassifiable (same gate as
            # the TEAM_ONLY path below).
            if self._name_match_enabled:
                fallback = self._try_mixed_group_fallbacks(stream_name, stream_id, target_date)
                if fallback is not None:
                    return fallback
            return [
                MatchedStreamResult(
                    stream_name=stream_name,
                    stream_id=stream_id,
                    matched=False,
                    included=False,
                    category=StreamCategory.PLACEHOLDER,
                    exclusion_reason="unclassifiable",
                    **_extraction_fields(classified),
                )
            ]

        # Step 3: Gate TEAM_ONLY when disabled, then route by category.
        if classified.category == StreamCategory.TEAM_ONLY and not self._team_streams_enabled:
            # A racing stream without a separator ("F1 | Monaco Grand Prix")
            # classifies TEAM_ONLY in a mixed group — give the racing
            # fallback a chance before dropping it. Racing-by-name is a
            # Stream Name matching type, so it stays gated on name_match.
            if self._name_match_enabled:
                fallback = self._try_mixed_group_fallbacks(stream_name, stream_id, target_date)
                if fallback is not None:
                    return fallback
            return [
                MatchedStreamResult(
                    stream_name=stream_name,
                    stream_id=stream_id,
                    matched=False,
                    included=False,
                    category=StreamCategory.PLACEHOLDER,
                    exclusion_reason="team_streams_disabled",
                    **_extraction_fields(classified),
                )
            ]

        # Gate the name-identifies-event categories when Stream Name matching is
        # disabled for this source. TEAM_ONLY is gated above by Team matching; the
        # EPG path (program titles) is gated separately by epg_match_enabled.
        # Classification still runs so the other declared types can use it.
        if not self._name_match_enabled and classified.category in (
            StreamCategory.TEAM_VS_TEAM,
            StreamCategory.EVENT_CARD,
            StreamCategory.RACING_EVENT,
            StreamCategory.TENNIS_MATCH,
            StreamCategory.ALL_STAR,
        ):
            return [
                MatchedStreamResult(
                    stream_name=stream_name,
                    stream_id=stream_id,
                    matched=False,
                    included=False,
                    category=StreamCategory.PLACEHOLDER,
                    exclusion_reason="name_match_disabled",
                    **_extraction_fields(classified),
                )
            ]

        # Negative cache (#754): this stream failed recently for a reason that
        # does not change between runs, so skip routing, candidate scoring AND
        # the mixed-group fallbacks below. Classification has already run — it
        # happens before any cache check — so an unclassifiable stream is not a
        # target here and gains nothing.
        cached_fail = self._cached_failure(
            classified, stream_id, stream_name, target_date=target_date
        )
        if cached_fail is not None:
            return cached_fail

        outcomes = self._route_to_outcomes(classified, stream_id, target_date)

        # Mixed-group fallbacks (see _try_mixed_group_fallbacks): the primary
        # route found nothing and the stream may be a racing stream or a
        # tennis court feed whose classification was masked by a
        # team_vs_team-dominant group. Gated on name_match: TEAM_ONLY routing
        # runs even when Stream Name matching is off, and by-name matching
        # must not sneak in through it.
        if self._name_match_enabled and not any(o.is_matched for o in outcomes):
            fallback = self._try_mixed_group_fallbacks(
                stream_name, stream_id, target_date, primary=classified.category
            )
            if fallback is not None:
                return fallback

        results = [
            self._outcome_to_result(
                outcome=o,
                stream_id=stream_id,
                stream_name=stream_name,
                classified=classified,
            )
            for o in outcomes
        ]
        if remember_failure:
            self._remember_failure(outcomes, stream_id, stream_name, target_date=target_date)
        return results

    def _user_skipped(
        self,
        classified: ClassifiedStream,
        stream_id: int,
        stream_name: str,
    ) -> list[MatchedStreamResult] | None:
        """The user-skipped verdict for a stream, or None when it is not skipped."""
        # No database, no skips (see _cached_failure).
        if self._db_factory is None:
            return None
        if self._skipped_fingerprints is None:
            self._skipped_fingerprints = self._cache.user_skipped_fingerprints(self._group_id)
        if not self._skipped_fingerprints:
            return None
        fingerprint = compute_fingerprint(self._group_id, stream_id, stream_name)
        if fingerprint not in self._skipped_fingerprints:
            return None
        logger.debug("[CACHE_SKIP] stream_id=%d (user skipped)", stream_id)
        outcome = MatchOutcome.filtered(
            FilteredReason.USER_SKIPPED,
            stream_name=stream_name,
            stream_id=stream_id,
            detail="Skipped by user",
        )
        return [
            self._outcome_to_result(
                outcome=outcome,
                stream_id=stream_id,
                stream_name=stream_name,
                classified=classified,
            )
        ]

    def _cached_failure(
        self,
        classified,
        stream_id: int,
        stream_name: str,
        *,
        target_date: date | None = None,
    ) -> "list[MatchedStreamResult] | None":
        """A remembered failure for this stream, or None to match it properly (#754).

        Returns the SAME ``FailedReason`` the real attempt produced, read back
        from the cache entry. Reporting a generic verdict instead would flatten
        the failure taxonomy the UI reads — the trap #747 hit with
        FIXTURE_NOT_IN_LEAGUE — so a hit whose stored reason is missing or no
        longer cacheable is treated as a miss and re-matched.
        """
        # No database, no cache. A matcher built without a db_factory (unit
        # tests, ad-hoc callers) holds a StreamMatchCache whose connection
        # factory is None, and every read on it raises.
        if not _negative_cache_enabled() or self._db_factory is None:
            return None

        entry = self._cache.get(self._group_id, stream_id, stream_name, include_failed=True)
        if entry is None or entry.event_id != FAILED_MATCH_EVENT_ID:
            return None

        cached_data = entry.cached_data or {}
        raw = cached_data.get("failed_reason")
        try:
            reason = FailedReason(raw)
        except ValueError:
            return None
        if reason not in _CACHEABLE_FAILED_REASONS:
            # Written by an older build, or the allowlist shrank. Re-match
            # rather than trust a verdict this build no longer stands behind.
            return None

        # A dateless stream that failed with NO_EVENT_FOUND because its fixture
        # sat beyond +days_ahead can enter the window when target_date advances
        # (#1264). Re-match once per calendar day while keeping same-day runs
        # cached. Legacy rows have no date, so re-match those on first read.
        cached_target_date = cached_data.get("target_date")
        if (
            reason is FailedReason.NO_EVENT_FOUND
            and target_date is not None
            and cached_target_date != target_date.isoformat()
        ):
            self._cache.delete(self._group_id, stream_id, stream_name, failed_only=True)
            return None

        # A replayed failure is a sighting like any other (#1101). Every
        # success-hit path refreshes last_seen_generation through touch(); this
        # path did not, so a failed row kept the stamp it was written with,
        # purge_stale dropped it PURGE_FAILED_AFTER_GENERATIONS runs later and
        # every never-matching stream was re-scored on a fixed three-run cycle
        # (~800 streams on a real install, visible as streams_cached swinging
        # ~1,200 / ~1,200 / ~500).
        self._cache.touch(self._group_id, stream_id, stream_name, self._generation)
        # from_cache=True is what BatchMatchResult counts; no separate tally.
        return [
            MatchedStreamResult(
                stream_name=stream_name,
                stream_id=stream_id,
                matched=False,
                included=False,
                category=classified.category,
                failed_reason=reason,
                from_cache=True,
                **_extraction_fields(classified),
            )
        ]

    def _remember_failure(
        self,
        outcomes: "list[MatchOutcome] | list[MatchedStreamResult]",
        stream_id: int,
        stream_name: str,
        *,
        target_date: date | None = None,
    ) -> None:
        """Remember a failure whose reason is stable between runs (#754).

        Only when EVERY outcome failed: a TEAM_ONLY stream that fanned out to
        one match and one miss has matched, and caching that as a failure would
        lose the match on the next run. The reason must also be identical
        across outcomes — a mixed pair says the verdict is not the stable
        property this cache assumes.
        """
        if not _negative_cache_enabled() or self._db_factory is None or not outcomes:
            return
        if any(o.is_matched if isinstance(o, MatchOutcome) else o.matched for o in outcomes):
            return

        reasons = {o.failed_reason for o in outcomes}
        if len(reasons) != 1:
            return
        reason = reasons.pop()
        if reason not in _CACHEABLE_FAILED_REASONS:
            return

        self._cache.set_failed(
            group_id=self._group_id,
            stream_id=stream_id,
            stream_name=stream_name,
            generation=self._generation,
            reason=reason.value,
            target_date=(
                target_date.isoformat()
                if target_date is not None and reason is FailedReason.NO_EVENT_FOUND
                else None
            ),
        )

    def _route_to_outcomes(
        self,
        classified: ClassifiedStream,
        stream_id: int,
        target_date: date,
        anchor_dt: "datetime | None" = None,
    ) -> list[MatchOutcome]:
        """Route a classified stream to the right sub-matcher, returning outcomes.

        Shared by the stream-name path (_match_single) and the EPG-title path
        (_match_via_epg) so both reuse the exact same TeamMatcher/EventCardMatcher
        logic. EVENT_CARD and TEAM_VS_TEAM yield one outcome; TEAM_ONLY may fan
        out to several (one per matched event). Callers handle PLACEHOLDER and
        TEAM_ONLY-disabled gating before reaching here.

        anchor_dt (EPG path only): the program's broadcast instant, used to gate
        candidate events to the live occurrence (bead t5e).
        """
        if classified.category == StreamCategory.EVENT_CARD:
            return [self._match_event_card(classified, stream_id, target_date)]
        if classified.category == StreamCategory.RACING_EVENT:
            return [
                self._match_racing_event(classified, stream_id, target_date, anchor_dt=anchor_dt)
            ]
        if classified.category == StreamCategory.TENNIS_MATCH:
            return self._match_tennis_event(classified, stream_id, target_date)
        if classified.category == StreamCategory.TEAM_ONLY:
            return self._match_team_only(classified, stream_id, target_date, anchor_dt=anchor_dt)
        if classified.category == StreamCategory.ALL_STAR:
            return self._match_all_star(classified, stream_id, target_date, anchor_dt=anchor_dt)
        # TEAM_VS_TEAM
        return [self._match_team_vs_team(classified, stream_id, target_date, anchor_dt=anchor_dt)]

    def _match_via_epg(
        self,
        stream_id: int,
        stream_name: str,
        tvg_id: str,
        target_date: date,
    ) -> list[MatchedStreamResult]:
        """Match a stream to events via its EPG program titles (epic 183.4).

        The heavy classify+route work over the guide channel's program timeline
        depends only on the tvg_id, so it is computed once per tvg_id per run
        (_compute_epg_plan) and shared by every stream carrying that tvg_id —
        mirrors of one linear channel would otherwise re-match the identical
        program list once per stream. Per-stream results are materialized from
        the shared plan. Only MATCHED outcomes are returned — non-games
        self-reject in the pipeline.
        """
        plan = self._epg_plan_by_tvg.get(tvg_id)
        if plan is None:
            plan = self._compute_epg_plan(tvg_id, target_date, stream_id, stream_name)
            self._epg_plan_by_tvg[tvg_id] = plan
        return [
            self._outcome_to_result(
                outcome=outcome,
                stream_id=stream_id,
                stream_name=stream_name,
                classified=classified,
            )
            for outcome, classified in plan
        ]

    def _compute_epg_plan(
        self,
        tvg_id: str,
        target_date: date,
        stream_id: int,
        stream_name: str,
    ) -> "list[tuple[MatchOutcome, ClassifiedStream]]":
        """Match a guide channel's program timeline to events, once per tvg_id.

        Walks every program on the tvg_id (from the injected EPGProgramIndex),
        feeds each program's title+sub_title through the SAME classify_stream ->
        TeamMatcher pipeline used for stream names, and keeps the best outcome
        per matched event (a linear channel legitimately matches MANY
        events/day). Each outcome carries the program's broadcast window for
        the lifecycle layer.

        stream_id/stream_name are the first carrier of this tvg_id — used only
        for the sub-matchers' cache keys and log context.
        """
        # Keyed by matched event id so that when several programs match the SAME
        # event (e.g. a pre-game block + the game itself both pass the anchor
        # gate), we keep only the one whose start is nearest the event — the live
        # broadcast — giving a deterministic, correctly-anchored window (bead
        # t5e). Different events on the same channel keep distinct keys. Racing
        # events key by (event id, session) instead — see the bucketing below.
        best_by_event: dict[object, tuple[float, MatchOutcome, ClassifiedStream]] = {}
        league_event_type = self._get_dominant_event_type()

        # Full sorted timeline for this tvg_id. A linear channel legitimately
        # matches many programs/day; each matched program's broadcast slot drives
        # its own attach/detach window in the lifecycle layer.
        programs = self._epg_index.programs_for(tvg_id) if self._epg_index is not None else []
        attempted = 0
        skipped_non_event = 0
        attempted_titles: list[str] = []
        for program in programs:
            if not should_attempt(program):
                skipped_non_event += 1
                continue
            attempted += 1

            epg_input = build_match_input(program)
            attempted_titles.append(epg_input)

            def note(reason: str, detail: str | None = None, _title=epg_input, _program=program):
                unbound = self._epg_unbound.setdefault(tvg_id, [])
                if len(unbound) < EPG_UNBOUND_PROGRAMMES_MAX:
                    unbound.append(
                        {
                            "title": _title,
                            "start": _program.start_dt.isoformat() if _program.start_dt else None,
                            "reason": reason,
                            "detail": detail,
                        }
                    )

            # NOTE: event_league_sport is deliberately NOT passed here. One
            # guide programme ("Wimbledon, Day 7") covers MANY concurrent
            # matches, so routing programme titles through the tennis
            # pipeline mass-matched arbitrary linear channels (2026-07-05:
            # match volume 166 -> 1,099 on the channel-source group, 252
            # bindings to one WTA tournament). Tennis programmes are only
            # those that classify TENNIS_MATCH on their own evidence (atp/wta
            # league hint or a "Tennis" sport hint) and they take the
            # dedicated programme path below (mf7.9, #642), which requires a
            # tournament AND a player pair or court before binding anything.
            classified = classify_stream(
                epg_input,
                league_event_type,
                self._custom_regex,
                self._feed_home_terms,
                self._feed_away_terms,
            )
            if classified.category == StreamCategory.PLACEHOLDER:
                note("skipped:unclassifiable")
                continue
            # A programme with no tennis token of its own ("US Open 2026 |
            # Men's First Round: Shelton/Griekspoor") still takes the tennis
            # programme path when it names a tournament in the day's pool
            # (#689); match_program then demands a pair or a court, so the
            # 2026-07-05 fan-out cannot recur. If it binds nothing, the
            # programme falls through to the ordinary routing below.
            is_tennis = classified.category == StreamCategory.TENNIS_MATCH
            if is_tennis or self._program_names_tennis_tournament(program, epg_input, target_date):
                tennis_outcomes = self._match_tennis_program(
                    program, classified, epg_input, stream_id, tvg_id, target_date
                )
                for outcome in tennis_outcomes:
                    outcome.match_method = MatchMethod.EPG
                    outcome.epg_program_start = program.start_dt
                    outcome.epg_program_end = program.end_dt
                    outcome.epg_program_title = epg_input
                    ev_id = outcome.event.id if outcome.event else None
                    prev = best_by_event.get(ev_id)
                    skew_s = (
                        abs((outcome.event.start_time - program.start_dt).total_seconds())
                        if outcome.event is not None and program.start_dt is not None
                        else 0.0
                    )
                    if prev is None or skew_s < prev[0]:
                        best_by_event[ev_id] = (skew_s, outcome, classified)
                if is_tennis or tennis_outcomes:
                    if not tennis_outcomes:
                        note(FailedReason.TENNIS_MATCHUP_UNKNOWN.value)
                    continue

            # Same text-evidence gate as the racing fallback, applied to the
            # PRIMARY classification too: in a racing-dominant group
            # _get_dominant_event_type() returns "event" directly, so this
            # classify_stream call already defaults arbitrary EPG titles
            # (documentaries, movies) to RACING_EVENT with no series name in
            # the text — the fallback's gate never even runs for these groups
            # since primary_outcomes already "succeeds". Without this check,
            # any program on any linear channel resolved into a racing-only
            # group can bind to "the one race happening this weekend" by date
            # coverage alone.
            if classified.category == StreamCategory.RACING_EVENT and not (
                has_racing_text_evidence(epg_input)
            ):
                logger.debug(
                    "[EPG_MATCH] racing programme skipped, no series name in text: %s",
                    epg_input[:60],
                )
                note("skipped:no_series_name")
                continue

            # TEAM_ONLY gate: skip team routing when disabled, but fall
            # through with no outcomes so the later fallbacks still get their
            # chance — racing (self-gated on event-type leagues + series-name
            # text evidence; "F1 | Monaco Grand Prix" classifies TEAM_ONLY in
            # a mixed group) and the description fallback (#540; a league-only
            # programme title like "Scottish Premiership Football" also
            # classifies TEAM_ONLY, but with the full matchup in the
            # description it is morally TEAM_VS_TEAM, so the team-streams
            # toggle must not gate it).
            start_dt, end_dt = program.start_dt, program.end_dt
            if classified.category == StreamCategory.TEAM_ONLY and not self._team_streams_enabled:
                primary_outcomes: list[MatchOutcome] = []
            else:
                primary_outcomes = list(
                    self._route_to_outcomes(classified, stream_id, target_date, anchor_dt=start_dt)
                )

            # Pair each matched outcome with its effective classification so the
            # racing fallback (which re-classifies) can pass the right object to
            # _outcome_to_result without losing the RACING_EVENT category.
            matched_pairs: list[tuple[MatchOutcome, ClassifiedStream]] = [
                (o, classified) for o in primary_outcomes if o.is_matched
            ]

            # Racing fallback for mixed groups (see _try_racing_fallback).
            if not matched_pairs and classified.category != StreamCategory.RACING_EVENT:
                fallback = self._try_racing_fallback(
                    epg_input, stream_id, target_date, anchor_dt=start_dt, guide_text=True
                )
                if fallback is not None:
                    matched_pairs.append(fallback)

            # Description fallback (#540): Sky-style guides title sports
            # programmes by competition ("Scottish Premiership Football") and
            # carry the matchup only in the description ("Celtic v Dundee FC
            # Following final day triumph..."). When the title yielded a
            # league hint but no team pair, look for exactly one league event
            # airing inside the programme window whose BOTH team names appear
            # in the description.
            if not matched_pairs:
                desc_outcome = self._try_description_match(program, classified, stream_id)
                if desc_outcome is not None:
                    matched_pairs.append((desc_outcome, classified))

            # A long live slot can start well before kickoff (#1318). Retry only
            # explicit matchups, after the existing match paths have had a chance.
            if (
                not matched_pairs
                and classified.category == StreamCategory.TEAM_VS_TEAM
                and start_dt is not None
                and end_dt is not None
                and (end_dt - start_dt).total_seconds() > ANCHOR_MATCH_TOLERANCE_SECONDS
            ):
                outcome = self._match_team_vs_team(
                    classified, stream_id, target_date, anchor_dt=start_dt, anchor_end_dt=end_dt
                )
                if outcome.is_matched:
                    matched_pairs.append((outcome, classified))

            if not matched_pairs:
                # Keep what the pass saw for this programme, with the reason it
                # bound nothing, so the preview can list it under the channel
                # row instead of a count and three truncated titles (#1026).
                failed = next((o for o in primary_outcomes if o.failed_reason is not None), None)
                failed_reason = failed.failed_reason if failed is not None else None
                if (
                    classified.category == StreamCategory.TEAM_ONLY
                    and not self._team_streams_enabled
                ):
                    # A lone proper-noun title ("ACC Huddle Special", "This is
                    # TNT Sports Ultimate") classifies TEAM_ONLY. In a source
                    # with team matching off it is a studio show as far as the
                    # run is concerned: count it with the non-event programmes
                    # rather than list it — measured on a real channel source
                    # these were 3,081 of 5,103 entries and filled the cap
                    # before any game.
                    skipped_non_event += 1
                elif failed is not None and failed_reason is not None:
                    note(failed_reason.value, getattr(failed, "detail", None))
                else:
                    note(FailedReason.NO_EVENT_FOUND.value)

            for outcome, eff_classified in matched_pairs:
                # Tag as EPG and attach the program's broadcast window (183.5).
                outcome.match_method = MatchMethod.EPG
                outcome.epg_program_start = start_dt
                outcome.epg_program_end = end_dt
                # Exception keywords read the programme, not "ESPN 2" (#829).
                outcome.epg_program_title = epg_input
                # Diagnostic: time from the guide start to the event start.
                ev = outcome.event
                ev_start = getattr(ev, "start_time", None)
                ev_id = getattr(ev, "id", None)
                skew_s = (
                    abs((ev_start - start_dt).total_seconds())
                    if ev_start is not None and start_dt is not None
                    else 0.0
                )
                logger.debug(
                    "[EPG_MATCH] tvg=%s stream='%s' prog='%s' @%s -> event=%s '%s' @%s (Δ=%dm)",
                    tvg_id,
                    stream_name[:32],
                    epg_input[:48],
                    start_dt.isoformat() if start_dt else "?",
                    ev_id or "?",
                    (getattr(ev, "short_name", None) or getattr(ev, "name", None) or "?")[:32],
                    ev_start.isoformat() if ev_start is not None else "?",
                    round(skew_s / 60),
                )
                # Keep the nearest-to-event program per event (live over pre-game).
                # Racing weekends are the exception: the guide carries one
                # programme per SESSION (FP1, Qualifying, Race, ...) and every
                # one of them matches the same event — keyed by event id alone
                # they'd collapse to a single entry/window and the weekend's
                # other session channels would never see this stream. Bucket
                # racing programmes by (event, nearest session) instead, with
                # skew measured against that session so "live over pre-game"
                # still holds within each bucket.
                key: object = ev_id
                if (
                    ev is not None
                    and getattr(ev, "sessions", None)
                    and program.start_dt is not None
                ):
                    s_code, s_dist = nearest_session(ev, program.start_dt, self._sport_durations)
                    if s_code is not None:
                        key = (ev_id, s_code)
                        skew_s = s_dist
                prev = best_by_event.get(key)
                if prev is None or skew_s < prev[0]:
                    best_by_event[key] = (skew_s, outcome, eff_classified)

        plan = [(o, c) for _, o, c in best_by_event.values()]
        if programs and not plan:
            # Nothing on this guide channel bound to an event — record what
            # the pass actually saw so the failure row is diagnosable (#683).
            sample = " | ".join(t[:60] for t in attempted_titles[:3])
            self._epg_no_match[tvg_id] = (
                f"EPG: {len(programs)} programme(s) in window, {attempted} attempted, "
                f"{skipped_non_event} non-event" + (f"; e.g. {sample}" if sample else "")
            )
        if programs:
            tennis_unknown = len(self._epg_tennis_unknown.get(tvg_id, ()))
            logger.info(
                "[EPG_MATCH] tvg=%s (via stream '%s'): %d program(s), %d attempted, "
                "%d non-event skipped, %d event(s) matched%s",
                tvg_id,
                stream_name[:32],
                len(programs),
                attempted,
                skipped_non_event,
                len(plan),
                f", {tennis_unknown} tennis matchup(s) not known" if tennis_unknown else "",
            )
        return plan

    def _program_names_tennis_tournament(self, program, epg_input: str, target_date: date) -> bool:
        """EPG gate (#689): does this programme name a pooled tennis tournament?"""
        tennis_leagues = self._tennis_leagues()
        if not tennis_leagues or program.start_dt is None:
            return False
        description = (program.description or "").strip()
        text = f"{epg_input} | {description}" if description else epg_input
        return self._tennis_matcher.names_tournament(
            text, tennis_leagues, program.start_dt, self._user_tz, target_date
        )

    def _match_tennis_program(
        self,
        program,
        classified: ClassifiedStream,
        epg_input: str,
        stream_id: int,
        tvg_id: str,
        target_date: date,
    ) -> list[MatchOutcome]:
        """Tennis EPG programme → matched outcomes (mf7.9, #642).

        Feeds title + sub_title + description to TennisMatcher.match_program;
        a TENNIS_MATCHUP_UNKNOWN failure is recorded per tvg_id so the linear
        stream's result can carry it when nothing else matches.
        """
        tennis_leagues = self._tennis_leagues()
        if not tennis_leagues or program.start_dt is None or program.end_dt is None:
            return []
        description = (program.description or "").strip()
        program_text = f"{epg_input} | {description}" if description else epg_input
        outcomes = self._tennis_matcher.match_program(
            classified=classified,
            program_text=program_text,
            leagues=tennis_leagues,
            program_start=program.start_dt,
            program_end=program.end_dt,
            target_date=target_date,
            stream_id=stream_id,
            user_tz=self._user_tz,
            duration_hours=self._sport_durations.get("tennis", 3.0),
        )
        matched = [o for o in outcomes if o.is_matched]
        if not matched:
            detail = next((o.detail for o in outcomes if o.detail), "") or "matchup not known"
            self._epg_tennis_unknown.setdefault(tvg_id, []).append(f"{epg_input[:48]}: {detail}")
            logger.debug("[EPG_MATCH] tennis matchup not known: %s — %s", epg_input[:60], detail)
        return matched

    @staticmethod
    def _mark_epg_unavailable(results: list[MatchedStreamResult], why: str) -> None:
        """Say that the guide could not be read at all this run (#1029).

        An EPG-enabled group whose index could not be built (no Dispatcharr
        connection, catalog fetch failed, no programme search on this build)
        used to leave every linear stream with the name path's skip, so a whole
        source reading "no matchup in name" at once was indistinguishable from
        a provider that really writes no matchups. Same replacement rule as
        ``_mark_no_epg_channel``: only a name-path skip is replaced; a real
        failure or filter verdict stays, and the skip is kept in ``detail``.
        """
        for r in results:
            if r.matched or r.failed_reason is not None or r.filtered_reason is not None:
                continue
            r.failed_reason = FailedReason.EPG_UNAVAILABLE
            r.detail = f"EPG: guide could not be read this run ({why})" + (
                f" (name path: {r.exclusion_reason})" if r.exclusion_reason else ""
            )

    @staticmethod
    def _mark_no_epg_channel(results: list[MatchedStreamResult], tvg_id: str | None) -> None:
        """Say that the EPG path had no guide to read for this stream (#877).

        In an EPG-enabled group a stream with no tvg-id that neither its
        Dispatcharr channel nor its name could supply one for (#1215), or one
        whose tvg-id resolved to no programmes, never reaches the programme
        matcher — and
        the stored reason used to be whatever the NAME path left behind:
        "ITV1 HD RT" persisted as skipped:team_streams_disabled, a setting
        that has nothing to do with why a linear channel found no game. Only
        a name-path skip is replaced; a real failure or filter verdict is more
        specific and stays. The skip is kept in ``detail`` for triage.
        """
        for r in results:
            if r.matched or r.failed_reason is not None or r.filtered_reason is not None:
                continue
            r.failed_reason = FailedReason.NO_EPG_CHANNEL
            r.detail = (
                f"EPG: tvg-id '{tvg_id}' has no guide programmes in the window"
                if tvg_id
                else "EPG: stream carries no tvg-id, and no Dispatcharr channel guide or "
                "unambiguous guide name was found for it"
            ) + (f" (name path: {r.exclusion_reason})" if r.exclusion_reason else "")

    def _reconcile_epg(
        self,
        name_results: list[MatchedStreamResult],
        epg_results: list[MatchedStreamResult],
        tvg_id: str,
    ) -> list[MatchedStreamResult]:
        """Reconcile stream-name matches with EPG matches for one stream.

        Policy (user-confirmed 2026-06-01):
        - LINEAR tvg_id (multiple programs/day) + EPG matched -> EPG results win
          (time-windowed); the linear name-match is unreliable and discarded.
        - LINEAR + no EPG match -> keep the name result (usually unmatched).
        - DEDICATED tvg_id -> keep the name match; EPG only fills in when the
          name found nothing (a static-named single-event stream).
        """
        epg_matched = [r for r in epg_results if r.matched]
        if not epg_matched and not any(r.matched for r in name_results):
            # The stream will persist as a failure — say what the EPG pass
            # actually saw (#683) instead of the bare catch-all. Only rows
            # without a real failure/filter verdict are upgraded: a name-path
            # NO_EVENT_FOUND with near-miss detail is more specific and wins.
            # .get, not .pop: mirrors sharing the tvg_id all get the reason.
            unknown = self._epg_tennis_unknown.get(tvg_id)
            no_match = self._epg_no_match.get(tvg_id)
            for r in name_results:
                if r.failed_reason is not None or r.filtered_reason is not None:
                    continue
                if unknown:
                    # Tennis programmes with no resolvable matchup (mf7.9):
                    # the guide DID carry tennis, it just didn't say which
                    # match. A real FailedReason now — the old exclusion_reason
                    # overwrite persisted as bare "unmatched" (#683).
                    r.failed_reason = FailedReason.TENNIS_MATCHUP_UNKNOWN
                    r.detail = "; ".join(unknown[:3])
                elif no_match:
                    r.failed_reason = FailedReason.NO_EPG_PROGRAM_MATCH
                    r.detail = no_match
            if (
                not unknown
                and not no_match
                and self._epg_index is not None
                and not self._epg_index.programs_for(tvg_id)
            ):
                self._mark_no_epg_channel(name_results, tvg_id)
        if not epg_matched:
            return self._with_unbound(name_results, tvg_id)

        # An excluded team-name match leaves room for a guide match. Keep
        # exclusions for cleanup when the guide doesn't cover that game.
        streaming_exclusions = ExcludedReason.STREAMING_ONLY_TEAM_FEED
        name_matched = any(
            r.matched and r.excluded_reason is not streaming_exclusions for r in name_results
        )
        linear = self._epg_index is not None and self._epg_index.is_linear(tvg_id)
        prefer_guide = linear or not name_matched
        if self._skip_streaming_only_team_feeds:
            guide_events = {
                (r.event.provider, r.event.id): r for r in epg_matched if r.included and r.event
            }
            for i, result in enumerate(name_results):
                if result.excluded_reason is not streaming_exclusions or result.event is None:
                    continue
                guide_match = guide_events.get((result.event.provider, result.event.id))
                if prefer_guide and guide_match is None:
                    epg_matched.append(result)
                elif not prefer_guide and guide_match is not None:
                    name_results[i] = guide_match
        return self._with_unbound(epg_matched if prefer_guide else name_results, tvg_id)

    def _with_unbound(
        self, results: list[MatchedStreamResult], tvg_id: str
    ) -> list[MatchedStreamResult]:
        """Hang the channel's attempted-but-unbound programmes on its first row (#1026).

        One list per channel, on one row — a linear channel fans out into a
        row per matched event, and repeating the list on each would read as
        N times the programmes.
        """
        unbound = self._epg_unbound.get(tvg_id)
        if results and unbound:
            results[0].epg_programmes = list(unbound)
        return results

    def _try_description_match(
        self,
        program,
        classified: ClassifiedStream,
        stream_id: int,
    ) -> MatchOutcome | None:
        """EPG description fallback (#540).

        Sky-style guides title sports programmes by competition ("Scottish
        Premiership Football") with no sub_title; the matchup lives only in
        the description prose. Prose can't go through classify_stream (no
        reliable terminator after "Celtic v Dundee FC Following final day
        triumph..."), so instead of parsing it we verify against known
        events: the classification must carry a league hint, and exactly ONE
        event in the hinted league(s) may both air inside the programme's
        broadcast window AND have BOTH team names present in the description.
        Zero or multiple candidates -> no match (conservative by design:
        never bind on partial or ambiguous evidence).
        """
        description = program.description or ""
        if not description.strip():
            return None
        # The title/sub_title path already extracted a team pair — it had
        # its shot; this fallback is only for league-only programme titles.
        if classified.team1 and classified.team2:
            return None
        hint = classified.league_hint
        hint_leagues = [hint] if isinstance(hint, str) else list(hint or [])
        leagues = [
            lg
            for lg in hint_leagues
            if lg in self._include_leagues and self._league_sports.get(lg) != "tennis"
        ]
        if not leagues:
            # No league hint — scope by the title's sport hint instead
            # ("Scottish Premiership Football" carries a built-in Soccer/
            # Football hint but the league name is often only a user-defined
            # keyword). A hint of SOME kind is required: it anchors "this is
            # a sports programme about this competition" before we go
            # verifying prose against events.
            sport_hint = classified.sport_hint
            if not sport_hint:
                return None
            sports = {
                s.lower() for s in ([sport_hint] if isinstance(sport_hint, str) else sport_hint)
            }
            leagues = [
                lg
                for lg in self._include_leagues
                if self._league_sports.get(lg, "").lower() in sports
                and self._league_sports.get(lg) != "tennis"
            ]
        if not leagues:
            return None
        start_dt, end_dt = program.start_dt, program.end_dt
        if start_dt is None or end_dt is None:
            return None

        desc_norm = normalize_text(description)

        def _in_desc(team) -> bool:
            for form_norm in _description_name_forms(team):
                if re.search(rf"\b{re.escape(form_norm)}\b", desc_norm):
                    return True
            return False

        candidates: list[tuple[str, Event]] = []
        for league in leagues:
            events = None
            if self._prefetched_events is not None:
                events = self._prefetched_events.get(league)
            if events is None:
                # Single-league groups skip the prefetch — fetch the
                # programme-window dates directly (cache-backed).
                events = []
                dates = {
                    start_dt.astimezone(self._user_tz).date(),
                    end_dt.astimezone(self._user_tz).date(),
                }
                for d in dates:
                    events.extend(self._service.get_events(league, d))
            for event in events:
                ev_start = event.start_time
                if ev_start is None or not (start_dt <= ev_start <= end_dt):
                    continue
                if _in_desc(event.home_team) and _in_desc(event.away_team):
                    candidates.append((league, event))

        if len(candidates) != 1:
            if len(candidates) > 1:
                logger.debug(
                    "[EPG_MATCH] description fallback ambiguous (%d candidates) for prog '%s'",
                    len(candidates),
                    (program.title or "")[:48],
                )
            return None

        league, event = candidates[0]
        logger.info(
            "[EPG_MATCH] description fallback: prog '%s' -> event=%s '%s' (%s)",
            (program.title or "")[:48],
            event.id,
            (event.short_name or event.name or "?")[:40],
            league,
        )
        return MatchOutcome.matched(
            MatchMethod.EPG,
            event,
            detected_league=league,
            confidence=0.9,
            stream_name=classified.normalized.original,
            stream_id=stream_id,
        )

    def _non_tennis_leagues(self, leagues: list[str]) -> list[str]:
        """Drop tennis leagues from a generic team-matching candidate pool.

        Tennis events are player-vs-player, so through the TEAM_ONLY /
        TEAM_VS_TEAM paths arbitrary text sharing a surname can fuzzy-bind to
        them ("Good Day Chicago" -> "Kayla Day vs Diane Parry", #541) —
        bypassing both the tennis-EPG skip (mf7.9) and the tennis_majors_only
        filter, which only the tennis pipeline enforces. Tennis events must
        stay reachable solely via TENNIS_MATCH -> TennisMatcher.
        """
        return [lg for lg in leagues if self._league_sports.get(lg) != "tennis"]

    def _match_team_vs_team(
        self,
        classified: ClassifiedStream,
        stream_id: int,
        target_date: date,
        anchor_dt: "datetime | None" = None,
        anchor_end_dt: "datetime | None" = None,
    ) -> MatchOutcome:
        """Match a team-vs-team stream."""
        stream_tz = self._known_stream_tz(classified)

        search_leagues = self._non_tennis_leagues(self._search_leagues)
        if not search_leagues:
            return MatchOutcome.filtered(
                FilteredReason.LEAGUE_NOT_INCLUDED,
                stream_name=classified.normalized.original,
                stream_id=stream_id,
                detail="No non-tennis leagues configured for team matching",
            )

        # Determine if single-league or multi-league matching
        if len(search_leagues) == 1:
            league = search_leagues[0]
            return self._team_matcher.match_single_league(
                classified=classified,
                league=league,
                target_date=target_date,
                group_id=self._group_id,
                stream_id=stream_id,
                generation=self._generation,
                user_tz=self._user_tz,
                sport_durations=self._sport_durations,
                stream_tz=stream_tz,
                anchor_dt=anchor_dt,
                anchor_end_dt=anchor_end_dt,
            )
        else:
            return self._team_matcher.match_multi_league(
                classified=classified,
                enabled_leagues=search_leagues,
                target_date=target_date,
                group_id=self._group_id,
                stream_id=stream_id,
                generation=self._generation,
                user_tz=self._user_tz,
                sport_durations=self._sport_durations,
                prefetched_events=self._prefetched_events,
                stream_tz=stream_tz,
                anchor_dt=anchor_dt,
                anchor_end_dt=anchor_end_dt,
            )

    def _match_team_only(
        self,
        classified: ClassifiedStream,
        stream_id: int,
        target_date: date,
        anchor_dt: "datetime | None" = None,
    ) -> list[MatchOutcome]:
        """Match a single-team branded stream, returning one outcome per matched event."""
        stream_tz = self._known_stream_tz(classified)

        return self._team_matcher.match_team_only(
            classified=classified,
            enabled_leagues=self._non_tennis_leagues(list(self._include_leagues)),
            target_date=target_date,
            group_id=self._group_id,
            stream_id=stream_id,
            generation=self._generation,
            user_tz=self._user_tz,
            sport_durations=self._sport_durations,
            prefetched_events=self._prefetched_events,
            stream_tz=stream_tz,
            anchor_dt=anchor_dt,
        )

    def _match_all_star(
        self,
        classified: ClassifiedStream,
        stream_id: int,
        target_date: date,
        anchor_dt: "datetime | None" = None,
    ) -> list[MatchOutcome]:
        """Match a league All-Star stream to that league's All-Star event."""
        stream_tz = self._known_stream_tz(classified)

        return self._team_matcher.match_all_star(
            classified=classified,
            enabled_leagues=self._non_tennis_leagues(list(self._include_leagues)),
            target_date=target_date,
            group_id=self._group_id,
            stream_id=stream_id,
            generation=self._generation,
            user_tz=self._user_tz,
            sport_durations=self._sport_durations,
            prefetched_events=self._prefetched_events,
            stream_tz=stream_tz,
            anchor_dt=anchor_dt,
        )

    def _match_event_card(
        self,
        classified: ClassifiedStream,
        stream_id: int,
        target_date: date,
    ) -> MatchOutcome:
        """Match an event card stream (UFC, boxing)."""
        # Find the event card league in our search leagues
        event_card_leagues = [
            lg
            for lg in self._search_leagues
            if lg in self._include_leagues and self._league_event_types.get(lg) == "event_card"
        ]

        if not event_card_leagues:
            return MatchOutcome.filtered(
                FilteredReason.LEAGUE_NOT_INCLUDED,
                stream_name=classified.normalized.original,
                stream_id=stream_id,
                detail="No event card leagues configured",
            )

        # Try each event card league
        for league in event_card_leagues:
            outcome = self._event_matcher.match(
                classified=classified,
                league=league,
                target_date=target_date,
                group_id=self._group_id,
                stream_id=stream_id,
                generation=self._generation,
                user_tz=self._user_tz,
            )
            if outcome.is_matched:
                return outcome

        # No match in any event card league
        return MatchOutcome.failed(
            reason=outcome.failed_reason if outcome else None,
            stream_name=classified.normalized.original,
            stream_id=stream_id,
            detail="No matching event card found",
        )

    def _known_stream_tz(self, classified: ClassifiedStream) -> ZoneInfo | None:
        """The zone a stream's written date and time are in, or None when unknown.

        The zone code the name states, else the source's Stream Timezone
        setting. None is not the user timezone: callers that only act on a
        KNOWN zone (the #956 stated-time gate, the #1276 racing weekend gate)
        rely on the difference.
        """
        if classified.normalized.extracted_tz:
            try:
                return ZoneInfo(classified.normalized.extracted_tz)
            except (KeyError, ValueError):
                pass  # Keep group setting or None
        return self._stream_tz

    def _match_racing_event(
        self,
        classified: ClassifiedStream,
        stream_id: int,
        target_date: date,
        anchor_dt: "datetime | None" = None,
    ) -> MatchOutcome:
        """Match a racing stream (F1, NASCAR, IndyCar, MotoGP, ...).

        anchor_dt (EPG path only): the program's broadcast instant — candidate
        events are gated to those with a session actually airing near it.
        """
        # Find the racing leagues in our search leagues. The "event" type is
        # shared with tennis/golf, so exclude leagues whose sport is known to
        # be something else (unknown sport = legacy racing behavior).
        racing_leagues = [
            lg
            for lg in self._search_leagues
            if lg in self._include_leagues
            and self._league_event_types.get(lg) == "event"
            and self._league_sports.get(lg, "racing") == "racing"
        ]

        if not racing_leagues:
            return MatchOutcome.filtered(
                FilteredReason.LEAGUE_NOT_INCLUDED,
                stream_name=classified.normalized.original,
                stream_id=stream_id,
                detail="No racing leagues configured",
            )

        # Series scoping: when the stream text explicitly names a series
        # (MotoGP, NASCAR, ...), only that series' league(s) are eligible.
        # Without this, a stream for an unconfigured series carries racing
        # text evidence, reaches the racing matcher, and date-binds to
        # whatever configured series races that weekend ("MotoGP - Grand
        # Prix of Germany" direct-matched IMSA's Chevrolet Grand Prix via
        # the shared "Grand Prix" tokens). Generic racing text (a bare
        # "Monaco Grand Prix") names no series and stays unscoped.
        named_leagues = detect_racing_series_leagues(classified.normalized.original)
        if named_leagues:
            scoped = [lg for lg in racing_leagues if lg in named_leagues]
            if not scoped:
                return MatchOutcome.failed(
                    reason=FailedReason.NO_RACING_MATCH,
                    stream_name=classified.normalized.original,
                    stream_id=stream_id,
                    detail=(
                        "Stream names a racing series with no configured league "
                        f"({', '.join(named_leagues)})"
                    ),
                )
            racing_leagues = scoped

        # A stream that names exactly one NASCAR series belongs to that league
        # (#1158): the umbrella word scopes it to all three, and on a weekend
        # where two share a track the other series' session times fit just as
        # well. Other racing leagues are not touched.
        nascar_named = detect_nascar_series(classified.normalized.original)
        if len(nascar_named) == 1:
            racing_leagues = [
                lg for lg in racing_leagues if lg not in NASCAR_SERIES_WORDS or lg in nascar_named
            ]

        # Try each racing league, in a fixed order — the list is built from a
        # set upstream, and set order must never pick the event. A match that
        # rests on session times alone is held back in case a later league
        # matches the stream by name.
        outcome = None
        time_only_match: MatchOutcome | None = None
        for league in sorted(racing_leagues):
            outcome = self._racing_matcher.match(
                classified=classified,
                league=league,
                target_date=target_date,
                group_id=self._group_id,
                stream_id=stream_id,
                generation=self._generation,
                user_tz=self._user_tz,
                anchor_dt=anchor_dt,
                sport_durations=self._sport_durations,
                stream_tz=self._known_stream_tz(classified),
                # The held match is the one returned; a second time-only
                # match must not replace it in the cache.
                cache_time_only=time_only_match is None,
            )
            if outcome.is_matched:
                if not outcome.time_only:
                    return outcome
                time_only_match = time_only_match or outcome

        if time_only_match is not None:
            return time_only_match

        # No match in any racing league
        return MatchOutcome.failed(
            reason=outcome.failed_reason if outcome else None,
            stream_name=classified.normalized.original,
            stream_id=stream_id,
            detail="No matching racing event found",
        )

    def _tennis_leagues(self) -> list[str]:
        """Configured tennis leagues (event-type leagues whose sport is tennis)."""
        return [
            lg
            for lg in self._search_leagues
            if lg in self._include_leagues
            and self._league_event_types.get(lg) == "event"
            and self._league_sports.get(lg) == "tennis"
        ]

    def _try_mixed_group_fallbacks(
        self,
        stream_name: str,
        stream_id: int,
        target_date: date,
        primary: StreamCategory | None = None,
    ) -> list[MatchedStreamResult] | None:
        """Stream-name fallbacks for mixed groups, in order: racing, tennis feeds.

        ``primary`` is the category the first pass already tried, so the same
        sub-matcher is not asked twice. Returns finished results (the fallback
        classification rides in each result), or None when nothing applied.
        """
        if primary != StreamCategory.RACING_EVENT:
            fallback = self._try_racing_fallback(stream_name, stream_id, target_date)
            if fallback is not None:
                outcome, racing_classified = fallback
                return [
                    self._outcome_to_result(
                        outcome=outcome,
                        stream_id=stream_id,
                        stream_name=stream_name,
                        classified=racing_classified,
                    )
                ]
        if primary != StreamCategory.TENNIS_MATCH:
            fallback = self._try_tennis_feed_fallback(stream_name, stream_id, target_date)
            if fallback is not None:
                outcomes, tennis_classified = fallback
                return [
                    self._outcome_to_result(
                        outcome=o,
                        stream_id=stream_id,
                        stream_name=stream_name,
                        classified=tennis_classified,
                    )
                    for o in outcomes
                ]
        return None

    def _try_tennis_feed_fallback(
        self,
        text: str,
        stream_id: int,
        target_date: date,
    ) -> "tuple[list[MatchOutcome], ClassifiedStream] | None":
        """Tennis court-feed fallback for mixed groups (#689).

        ESPN+ carries a grand slam as one stream per court ("ESPN+ 17: Arthur
        Ashe Stadium @ Sep 01 11:30AM ET"); TSN+ as "US Open: Day #1 - Court 7
        (ft. …)". Neither carries a tennis token, so in a team-dominant group
        they classify TEAM_VS_TEAM/TEAM_ONLY/PLACEHOLDER and never reach
        TennisMatcher.match_feed. When the primary route found nothing, the
        group includes a tennis league, and the text names a COURT, re-classify
        under the tennis sport and let match_feed join the court against that
        day's slate. Veto-only in effect: no court in the pool that day → the
        feed matcher fails exactly as before. Rounds are deliberately not
        evidence (see has_court_evidence), and a re-classification that yields
        a player pair is left alone — pair streams reach the tennis path on
        their own tokens.
        """
        tennis_leagues = self._tennis_leagues()
        if not tennis_leagues or not has_court_evidence(text):
            return None

        tennis_classified = classify_stream(
            text,
            "event",
            self._custom_regex,
            self._feed_home_terms,
            self._feed_away_terms,
            day_first_dates=self._day_first_dates,
            event_league_sport="tennis",
        )
        if tennis_classified.category != StreamCategory.TENNIS_MATCH:
            return None
        if tennis_classified.team1 and tennis_classified.team2:
            return None

        outcomes = self._tennis_matcher.match_feed(
            classified=tennis_classified,
            leagues=tennis_leagues,
            target_date=target_date,
            stream_id=stream_id,
            user_tz=self._user_tz,
            duration_hours=self._sport_durations.get("tennis", 3.0),
        )
        if not any(o.is_matched for o in outcomes):
            return None
        return outcomes, tennis_classified

    def _try_racing_fallback(
        self,
        text: str,
        stream_id: int,
        target_date: date,
        anchor_dt: "datetime | None" = None,
        guide_text: bool = False,
    ) -> "tuple[MatchOutcome, ClassifiedStream] | None":
        """Racing fallback for mixed groups (#349): re-classify as racing and retry.

        `guide_text` marks a programme title: the slash-date order learned
        from the source's stream names (#1429) says nothing about a guide.

        In a group where team-sport leagues dominate, the dominant
        league_event_type is "team_vs_team", so a racing stream like
        "Formula 1 | Monaco Grand Prix" (TEAM_ONLY) or "NASCAR Cup Series |
        at San Diego" (TEAM_VS_TEAM) never classifies RACING_EVENT on the
        primary pass. When the primary route found nothing and the group
        includes event-type leagues, re-classify with
        league_event_type="event" to see if it reads as a racing stream.

        Requires TEXT evidence of racing (a series name in the input), not
        just the RACING_EVENT category. With league_event_type="event",
        racing is the classifier's default bucket for anything unrecognized —
        fine inside a curated racing group, but EPG programmes are arbitrary
        TV (documentaries, movies), and the racing matcher's date-coverage
        strategy then binds them to whatever race covers the date
        ("Brimstone" fuzzy-matched Silverstone at 62).

        Shared by the stream-name path (_match_single) and the EPG-title
        path (_match_via_epg). Returns the matched outcome paired with its
        racing classification, or None if the fallback doesn't apply/match.
        """
        if not any(self._league_event_types.get(lg) == "event" for lg in self._include_leagues):
            return None
        if not has_racing_text_evidence(text):
            return None

        racing_classified = classify_stream(
            text,
            "event",
            self._custom_regex,
            self._feed_home_terms,
            self._feed_away_terms,
            day_first_dates=self._day_first_dates and not guide_text,
        )
        if racing_classified.category != StreamCategory.RACING_EVENT:
            return None

        outcome = self._match_racing_event(
            racing_classified, stream_id, target_date, anchor_dt=anchor_dt
        )
        if not outcome.is_matched:
            return None
        return outcome, racing_classified

    def _match_tennis_event(
        self,
        classified: ClassifiedStream,
        stream_id: int,
        target_date: date,
    ) -> list[MatchOutcome]:
        """Match a tennis stream (ATP, WTA).

        Player-pair streams ("Zheng vs Norrie") match ONE event; court/round
        day-feeds ("Day #6 No 1 Court") fan out to every match on that
        court/round for the day (one outcome per match, each carrying its own
        time-share window — mirrors the TEAM_ONLY/EPG fan-out shape).
        """
        tennis_leagues = self._tennis_leagues()

        if not tennis_leagues:
            return [
                MatchOutcome.filtered(
                    FilteredReason.LEAGUE_NOT_INCLUDED,
                    stream_name=classified.normalized.original,
                    stream_id=stream_id,
                    detail="No tennis leagues configured",
                )
            ]

        # Court/round feeds: no player pair — fan out across ALL tennis
        # leagues at once (a court hosts both tours' draws).
        if not (classified.team1 and classified.team2):
            return self._tennis_matcher.match_feed(
                classified=classified,
                leagues=tennis_leagues,
                target_date=target_date,
                stream_id=stream_id,
                user_tz=self._user_tz,
                duration_hours=self._sport_durations.get("tennis", 3.0),
            )

        outcome = None
        for league in tennis_leagues:
            outcome = self._tennis_matcher.match(
                classified=classified,
                league=league,
                target_date=target_date,
                group_id=self._group_id,
                stream_id=stream_id,
                generation=self._generation,
                user_tz=self._user_tz,
            )
            if outcome.is_matched:
                return [outcome]

        return [
            MatchOutcome.failed(
                reason=outcome.failed_reason if outcome else None,
                stream_name=classified.normalized.original,
                stream_id=stream_id,
                detail=outcome.detail if outcome else "No matching tennis match found",
            )
        ]

    def _is_streaming_only_team_feed(
        self, outcome: MatchOutcome, classified: ClassifiedStream
    ) -> bool:
        """A team-name match for a game ESPN lists as streaming-only.

        A guide match is a programme, not a team feed. A user-corrected match
        is the user's own pairing, and it wins like "no event" does (#1160).
        """
        return (
            self._skip_streaming_only_team_feeds
            and classified.category == StreamCategory.TEAM_ONLY
            and outcome.match_method not in (MatchMethod.EPG, MatchMethod.USER_CORRECTED)
            and outcome.event is not None
            and bool(outcome.event.streaming_only_broadcast)
        )

    def _outcome_to_result(
        self,
        outcome: MatchOutcome,
        stream_id: int,
        stream_name: str,
        classified: ClassifiedStream,
    ) -> MatchedStreamResult:
        """Convert MatchOutcome to MatchedStreamResult."""
        # Determine inclusion
        included = False
        exclusion_reason = None
        excluded_reason = outcome.excluded_reason

        if outcome.is_matched and outcome.event:
            # Check if league is in include list
            if outcome.detected_league and outcome.detected_league in self._include_leagues:
                # Check if event is final
                if not self._include_final_events and is_event_final(outcome.event):
                    exclusion_reason = "event_final"
                elif self._is_streaming_only_team_feed(outcome, classified):
                    excluded_reason = ExcludedReason.STREAMING_ONLY_TEAM_FEED
                    exclusion_reason = excluded_reason.value
                else:
                    included = True
            else:
                exclusion_reason = f"league_not_included:{outcome.detected_league}"
        elif outcome.is_filtered:
            reason = outcome.filtered_reason.value if outcome.filtered_reason else "filtered"
            exclusion_reason = reason
        elif outcome.is_failed:
            reason = outcome.failed_reason.value if outcome.failed_reason else "failed"
            exclusion_reason = reason

        return MatchedStreamResult(
            stream_name=stream_name,
            stream_id=stream_id,
            matched=outcome.is_matched,
            event=outcome.event,
            league=outcome.detected_league,
            included=included,
            exclusion_reason=exclusion_reason,
            match_method=outcome.match_method,
            confidence=outcome.confidence,
            from_cache=outcome.match_method == MatchMethod.CACHE if outcome.match_method else False,
            origin_match_method=outcome.origin_match_method,  # For cache hits
            category=classified.category,
            card_segment=classified.card_segment,  # UFC segment from stream name
            **_extraction_fields(classified),
            # Preserve detailed reason enums from MatchOutcome
            failed_reason=outcome.failed_reason,
            filtered_reason=outcome.filtered_reason,
            excluded_reason=excluded_reason,
            detail=outcome.detail,
            feed_hint=classified.feed_hint,
            matched_side=outcome.matched_side,
            epg_program_start=outcome.epg_program_start,
            epg_program_end=outcome.epg_program_end,
            epg_program_title=outcome.epg_program_title,
        )

    def _get_dominant_event_type(self) -> str | None:
        """Get the dominant event type from the group's configured leagues.

        Uses `_include_leagues` (the group's subscribed leagues) rather than
        `_search_leagues` (all known leagues, used for broad fuzzy matching).
        Otherwise the dominant type across ~300 leagues is always
        "team_vs_team", masking event-type leagues like racing/event_card.
        """
        if not self._league_event_types:
            return None

        # Count event types
        type_counts: dict[str, int] = {}
        for league in self._include_leagues:
            event_type = self._league_event_types.get(league, "team_vs_team")
            type_counts[event_type] = type_counts.get(event_type, 0) + 1

        # Return the most common type
        if type_counts:
            return max(type_counts, key=lambda k: type_counts[k])
        return None

    def _load_league_event_types(self) -> None:
        """Load event types and sports for all search leagues (one bulk query)."""
        with self._db_factory() as conn:
            leagues_info = get_leagues_bulk(conn, list(self._search_leagues))
        for league in self._search_leagues:
            league_info = leagues_info.get(league.lower())
            if league_info:
                self._league_event_types[league] = league_info.get("event_type", "team_vs_team")
                sport = league_info.get("sport")
                if sport:
                    self._league_sports[league] = sport

    def _get_event_league_sport(self) -> str | None:
        """Dominant sport among the group's event-type leagues.

        The "event" league type is shared by all tournament sports (racing,
        tennis, golf); the classifier needs the sport to route between the
        RACING_EVENT and TENNIS_MATCH paths. Uses `_include_leagues` for the
        same reason as _get_dominant_event_type.
        """
        sport_counts: dict[str, int] = {}
        for league in self._include_leagues:
            if self._league_event_types.get(league) != "event":
                continue
            sport = self._league_sports.get(league)
            if sport:
                sport_counts[sport] = sport_counts.get(sport, 0) + 1

        if sport_counts:
            return max(sport_counts, key=lambda k: sport_counts[k])
        return None

    def purge_stale(self) -> int:
        """Purge stale cache entries.

        Call at end of EPG run.

        Returns:
            Number of entries purged
        """
        return self._cache.purge_stale(self._generation)

    def get_cache_stats(self) -> dict:
        """Get cache statistics."""
        return {
            "generation": self._generation,
            "size": self._cache.get_size(),
            **self._cache.get_stats(),
        }
