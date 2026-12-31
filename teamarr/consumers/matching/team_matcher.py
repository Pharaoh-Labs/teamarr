"""Team vs Team stream matcher.

Matches streams that contain team matchups (vs/@/at) to provider events.
Supports two modes:
- Single-league: Search only the authoritative league (team EPG)
- Multi-league: Detect league hint, search enabled leagues (event EPG)
"""

import logging
import os
import re
import threading
from collections.abc import Iterable, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from time import monotonic
from typing import Any
from zoneinfo import ZoneInfo

from rapidfuzz import fuzz

from teamarr.config import get_matchup_order
from teamarr.consumers.matching import MATCH_WINDOW_DAYS
from teamarr.consumers.matching.candidate_index import (
    CandidateTokenIndex,
    tokenize,
)
from teamarr.consumers.matching.classifier import ClassifiedStream, StreamCategory
from teamarr.consumers.matching.constants import (
    ABBREVIATION_STOPWORDS,
    ALTERNATE_TEAM_CODES,
    BOTH_TEAMS_THRESHOLD,
    HIGH_CONFIDENCE_THRESHOLD,
    NEAR_MISS_DETAIL_MAX,
    SHORT_CODE_MAX_LEN,
)
from teamarr.consumers.matching.country_resolver import (
    _normalize as _normalize_country,
)
from teamarr.consumers.matching.country_resolver import (
    get_country_resolver,
)
from teamarr.consumers.matching.identity import (
    TaughtTeam,
    TeamIdentityIndex,
    residual_contradicts,
    span_key,
)
from teamarr.consumers.matching.normalizer import normalize_for_matching
from teamarr.consumers.matching.result import (
    FailedReason,
    FilteredReason,
    MatchMethod,
    MatchOutcome,
)
from teamarr.consumers.stream_match_cache import (
    USER_SKIPPED_EVENT_ID,
    StreamMatchCache,
    event_to_cache_data,
)
from teamarr.core.naming import matchup_home_first
from teamarr.core.types import (
    GENERATED_PREVIEW_FIELDS,
    KNOCKOUT_FIELDS,
    Event,
    EventStatus,
    RacingResult,
    RacingSession,
    Team,
    Venue,
)
from teamarr.services.sports_data import SportsDataService
from teamarr.utilities.constants import TEAM_ALIASES
from teamarr.utilities.fuzzy_match import get_matcher, normalize_text

logger = logging.getLogger(__name__)

# EPG anchored matching (bead t5e). Keep a tight tolerance around the guide
# start for schedule skew and pregame lead-in. A longer lead-in can qualify
# when the guide slot itself contains the event or session start (#1318).
ANCHOR_MATCH_TOLERANCE_SECONDS = 90 * 60


def _eligible_anchor_distance_seconds(
    event: Event, anchor_dt: datetime, anchor_end_dt: datetime | None = None
) -> int | None:
    """Rank an eligible event by distance to the guide start, or reject it with None.

    A multi-day event (a Test match, a race weekend) airs once per session,
    each on its own day at its own time, so the distance is to the nearest
    session start — ``event.start_time`` alone is day 1, and a day-2
    programme sat 24 h from it and was gated as a different occurrence
    (#1098: every Test day after the first read "No candidate in window").
    The programme end extends eligibility, not the distance used for ranking.
    """
    instants = [event.start_time] + [s.start_time for s in (event.sessions or [])]
    distance = min(abs(int((instant - anchor_dt).total_seconds())) for instant in instants)
    if distance <= ANCHOR_MATCH_TOLERANCE_SECONDS or (
        anchor_end_dt is not None
        and any(anchor_dt <= instant < anchor_end_dt for instant in instants)
    ):
        return distance
    return None


# "All-Star(s)" token used to recognise All-Star pseudo-teams in event names.
_ALL_STAR_TEAM_RE = re.compile(r"all[\s\-]?stars?", re.IGNORECASE)


def is_all_star_event(event: Event) -> bool:
    """True when both competitors are All-Star squads.

    ESPN names both sides of an All-Star game with an "All-Star(s)" token
    ("American All-Stars"/"National All-Stars" for MLB, "MLS All-Stars"/"Liga MX
    All-Stars" for MLS). Requiring the token on *both* sides is a precise,
    name-agnostic signal that survives the yearly change of opponents and does
    not misfire on a regular game against an all-star-branded club.
    """
    home = event.home_team.name if event.home_team else ""
    away = event.away_team.name if event.away_team else ""
    return bool(_ALL_STAR_TEAM_RE.search(home)) and bool(_ALL_STAR_TEAM_RE.search(away))


def _sport_hint_matches(sport_hint: str | list[str], event_sport: str) -> bool:
    """Check if a sport hint matches an event's sport.

    Handles both single hints ("Hockey") and multi-sport hints
    (["Soccer", "Football"]) for ambiguous terms.
    """
    event_lower = event_sport.lower()
    if isinstance(sport_hint, list):
        return event_lower in [s.lower() for s in sport_hint]
    return event_lower == sport_hint.lower()


# Type alias for user-defined aliases: (alias_text, league) -> team_name
UserAliasCache = dict[tuple[str, str], str]


# Built-in aliases keyed by matcher-normalized text (#480): TEAM_ALIASES keys
# are hand-written and a few contain punctuation ("miami-oh", "texas a&m-cc")
# that the stream side never has after normalize_for_matching — those entries
# could never fire. Lookups go through this view so store and lookup agree.
_NORMALIZED_TEAM_ALIASES: dict[str, str] = {normalize_text(k): v for k, v in TEAM_ALIASES.items()}


class _Unresolved:
    """Sentinel for the alias memo: None is a real, cacheable answer ("no alias").

    A class rather than a bare ``object()`` so callers can narrow the ``get()``
    union with ``isinstance`` and the real payload type flows through — the same
    pattern as ``_CacheMiss`` in services/sports_data.py.
    """

    __slots__ = ()


_UNRESOLVED = _Unresolved()


@dataclass(frozen=True)
class _DateWindow:
    """The +/- day window some candidate builders filter to.

    One object rather than three keyword arguments because the three only ever
    travel together: a caller either filters by date or does not. Grouping them
    makes that an invariant the type checker enforces, instead of three
    independently-optional values the body has to assume are consistent.
    Frozen so it can key the candidate memo.
    """

    user_tz: ZoneInfo
    target_date: date
    days: int


# Process-wide memo for the team identity index (#609). Rebuilt on expiry so a
# team_cache refresh is picked up without a restart; the window is generous
# because team identity barely moves and a generation run is far shorter.
def _token_index_enabled() -> bool:
    """Whether candidate narrowing is on (#747). Default ON; explicit 0 opts out.

    Read per call rather than captured at import so overrides and tests can
    toggle it without reloading the module. Matches the ``ESPN_MAX_WORKERS``
    convention for performance knobs.
    """
    return os.environ.get("TEAMARR_TOKEN_INDEX", "1").strip().lower() in {"1", "true", "yes", "on"}


_IDENTITY_INDEX_TTL = 900.0  # seconds
_identity_index_cache: tuple[float, TeamIdentityIndex] | None = None
_identity_index_lock = threading.Lock()


def _shared_identity_index(db_factory: Any) -> TeamIdentityIndex | None:
    """The shared identity index, rebuilt at most once per TTL window.

    Returns None — never a partial or empty index — when team_cache cannot be
    read or has not been seeded, so the fixture gate stays inert rather than
    vetoing every candidate (epic goax).
    """
    global _identity_index_cache

    now = monotonic()
    cached = _identity_index_cache
    if cached is not None and now - cached[0] < _IDENTITY_INDEX_TTL:
        return cached[1]

    with _identity_index_lock:
        # Re-check: another thread may have rebuilt it while we waited.
        cached = _identity_index_cache
        if cached is not None and monotonic() - cached[0] < _IDENTITY_INDEX_TTL:
            return cached[1]

        try:
            with db_factory() as conn:
                index = TeamIdentityIndex.from_db(conn)
        except Exception as e:
            logger.warning("[FIXTURE] Could not build team identity index: %s", e)
            return None

        if not len(index):
            logger.warning("[FIXTURE] team_cache is empty — fixture checking disabled")
            return None

        logger.debug("[FIXTURE] Team identity index: %d surface forms", len(index))
        _identity_index_cache = (monotonic(), index)
        return index


def reset_identity_index_cache() -> None:
    """Drop the shared index so the next lookup rebuilds it.

    Production callers should not reach for this directly — write to team_cache
    and call ``database.team_cache.invalidate_team_identity_caches``, which
    drops this and the enrichment memo together. Exposed separately for tests
    and so that helper has something to call.
    """
    global _identity_index_cache
    _identity_index_cache = None


# Teams this process has already taught an identity index (#912). The index is
# rebuilt every TTL window and re-taught the same schedule each time; only a
# team never taught before is news, and only news invalidates cached verdicts.
_taught_teams: set[TaughtTeam] = set()
_taught_teams_lock = threading.Lock()

# ESPN cricket writes an undecided side as "TBA"/"TBC" with a positive id (#944),
# so the name is the only tell.
_PLACEHOLDER_TEAM_NAMES = frozenset(
    {"tbd", "tba", "tbc", "to be announced", "to be confirmed", "to be decided"}
)


def _is_placeholder_team(team: Team) -> bool:
    """A bracket slot, not a team: "TBD", or ESPN's "Padres/Cubs".

    ESPN gives undecided playoff slots a negative id and a location of "TBD".
    Teaching one would make "TBD vs TBD" a known fixture in every league with
    an unplayed round.
    """
    return (
        not team.name
        or str(team.id).startswith("-")
        or team.name.strip().lower() in _PLACEHOLDER_TEAM_NAMES
        or (team.location or "").strip().lower() in _PLACEHOLDER_TEAM_NAMES
    )


def _team_surfaces(team: TaughtTeam) -> tuple[set[str], set[str]]:
    """The surfaces a stream could write for a taught team (#1153).

    Whole-word phrases: the full name, the short name, the provider's bare
    location, and every ≥2-token leading run of the full name (the #650
    rule — "Fairmont State" from "Fairmont State Falcons"). The abbreviation
    is returned apart, because it counts only where a stream writes it as a
    code (#799).
    """
    name, short_name, abbrev, location, _league, _sport = team[:6]
    phrases: set[str] = set()
    for surface in (name, short_name, location):
        norm = normalize_text(surface) if surface else ""
        if norm:
            phrases.add(norm)
    name_tokens = normalize_text(name).split() if name else []
    for end in range(2, len(name_tokens)):
        phrases.add(" ".join(name_tokens[:end]))
    codes: set[str] = set()
    code = normalize_text(abbrev) if abbrev else ""
    if code:
        codes.add(code)
    return phrases, codes


_WEEKDAY_WORDS = (
    frozenset({"mon", "monday"}),
    frozenset({"tue", "tues", "tuesday"}),
    frozenset({"wed", "weds", "wednesday"}),
    frozenset({"thu", "thur", "thurs", "thursday"}),
    frozenset({"fri", "friday"}),
    frozenset({"sat", "saturday"}),
    frozenset({"sun", "sunday"}),
)


def _weekday_words(stream_date: date | None) -> frozenset[str]:
    """The ways a stream might write the weekday its own date falls on."""
    return _WEEKDAY_WORDS[stream_date.weekday()] if stream_date else frozenset()


@lru_cache(maxsize=32768)
def _local_date(instant: datetime, tz: ZoneInfo) -> date:
    """The calendar date an instant falls on in ``tz``, memoized.

    Every candidate event is converted at least twice per stream (the search
    window and the date-proximity ranking), so a batch redoes the same
    ``astimezone`` once per (stream x event) when it depends only on the event.
    Kick-off times cluster hard on the hour, so the distinct-key count is far
    smaller than the event count.
    """
    return instant.astimezone(tz).date()


def _is_short_code(normalized: str) -> bool:
    """A single token this short is an abbreviation, not a team name (#472)."""
    return len(normalized) <= SHORT_CODE_MAX_LEN and " " not in normalized


def _resolve_alt_codes(tokens: set[str]) -> set[str]:
    """Expand stream tokens with canonical provider codes (AZ -> ARI, ...)."""
    return tokens | {ALTERNATE_TEAM_CODES[t] for t in tokens if t in ALTERNATE_TEAM_CODES}


@lru_cache(maxsize=16384)
def _code_tokens(team_name: str) -> frozenset[str]:
    """Alt-code-resolved tokens of a stream side, memoized.

    The abbreviation check runs once per (stream x candidate event), but its
    stream-side tokens depend only on the stream — normalizing and splitting
    them per candidate is work the whole batch repeats.
    """
    return frozenset(_resolve_alt_codes(set(normalize_text(team_name).split())))


def _code_cased_tokens(raw_side: str | None) -> frozenset[str]:
    """Normalized tokens of a side that the stream itself writes as codes (#799).

    A token is a code when it is upper-case alphabetic, 2-5 letters ("CCSU",
    "TCU", "NYY"), or when it is the whole side ("tb" in "tb vs det"). The
    abbreviation paths honour only these: "Day 1" carries no code, however
    many teams abbreviate to DAY. This is the rule behind the #705/#788
    stopword lists — measured there as DAY 1 upper / 217 lower — so the list
    is frozen and case decides from here on. Alternate codes are resolved so
    "AZ" still reaches ARI.
    """
    if not raw_side:
        return frozenset()
    tokens = raw_side.split()
    coded = {normalize_text(t) for t in tokens if t.isalpha() and t.isupper() and 2 <= len(t) <= 5}
    if len(tokens) == 1:
        coded.add(normalize_text(tokens[0]))
    coded.discard("")
    return frozenset(_resolve_alt_codes(coded))


def _abbrev_equals(stream_code: str, event_abbrev: str | None) -> bool:
    """Does a short stream code equal the event team's abbreviation (#472)?

    Disallows matching if either code is an abbreviation stop word (#705).
    """
    if not event_abbrev:
        return False
    code = ALTERNATE_TEAM_CODES.get(stream_code, stream_code)
    norm_event = normalize_text(event_abbrev)
    if code in ABBREVIATION_STOPWORDS or norm_event in ABBREVIATION_STOPWORDS:
        return False
    return code == norm_event


def _initialism(tokens: list[str]) -> str:
    """First letter of each token, in order ("san francisco" -> "sf")."""
    return "".join(t[0] for t in tokens if t)


@lru_cache(maxsize=16384)
def _short_name_leg_is_safe(stream_norm: str, name_norm: str, short_norm: str, abbrev: str) -> bool:
    """May the short_name score stand in for this stream candidate? (#569)

    Memoized: a pure function of four already-normalized strings, called once
    per (stream x candidate event x side) over a small pool of distinct inputs.

    token_set_ratio returns 100 whenever the short name is a token subset of
    the stream — so a bare nickname short_name makes every team sharing that
    nickname interchangeable. ESPN hands both the NFL and MLB Giants
    short_name "Giants", so "san francisco giants" scored 100 against the New
    York Giants (57 on the full name) and SF streams landed on NFL channels.

    The discriminator is whatever the full name carries beyond the nickname
    ("new york" for NYG). Accept the short_name leg only when the stream's own
    residual tokens are consistent with that discriminator — its own words,
    its initialism ("ny"), or the provider abbreviation. This keeps #480's
    "d backs" working, keeps "SF Giants" on the MLB side, and additionally
    pins "NY Giants" to the NFL side, which is ambiguous today.
    """
    short_tokens = set(short_norm.split())
    name_tokens = name_norm.split()
    discriminator = [t for t in name_tokens if t not in short_tokens]
    stream_residual = [t for t in stream_norm.split() if t not in short_tokens]

    # Bare nickname on either side carries no location to contradict.
    if not stream_residual or not discriminator:
        return True

    allowed = set(discriminator)
    allowed.add(_initialism(discriminator))
    allowed.add(_initialism(name_tokens))
    if abbrev:
        allowed.add(abbrev)
    return all(token in allowed for token in stream_residual)


def _best_name_score(stream_norm: str, event_team) -> float:
    """token_set_ratio against the best of the team's name and short_name.

    Thin wrapper over the memoized kernel below: a Team object is not hashable
    on identity in a useful way here (the same team arrives as a fresh instance
    from every event it appears in), but the three fields the score depends on
    are. A team plays several games inside the match window, so within one
    stream's pass over the candidate events the same (side, team) pair recurs
    once per fixture — and again for every stream sharing a normalized side.

    Official nicknames often share no words with the full name — ESPN's
    short_name for Arizona is literally "D-backs", which scores ~50 against
    "Arizona Diamondbacks" (#480). Streams use whichever form the provider
    liked, so both are fair game — but the short_name leg is gated by
    _short_name_leg_is_safe so a shared nickname can't erase the location
    that tells two teams apart (#569).

    The full-name leg carries the mirror-image gate (epic goax): when the stream
    and the team share tokens but each keeps words the other lacks, those
    residual words ARE the discriminator and they disagree — "tampa bay
    LIGHTNING" is not "tampa bay RAYS", however much city they share. This is
    the fallback for streams the identity index cannot resolve (an uncached
    league, a team the provider has not seeded); the fixture gate handles the
    rest. Aliases are unaffected: _side_score scores them separately and takes
    the max, so "Anaheim Angels" still reaches the Angels via its alias.
    """
    return _best_name_score_cached(
        stream_norm,
        event_team.name,
        getattr(event_team, "short_name", None) or "",
        getattr(event_team, "abbreviation", "") or "",
    )


def _has_shared_name_token(stream_norm: str, event_team) -> bool:
    """Whether a fuzzy side match has a meaningful token in common.

    Low fuzzy scores can result from coincidental character overlap alone,
    such as ``Barrie Colts`` and ``Erie Otters``. A partial team name should
    still contain at least one meaningful word from its full or short name.
    """
    stream_tokens = {token for token in stream_norm.split() if len(token) > 2}
    if not stream_tokens:
        return False

    names = [event_team.name, getattr(event_team, "short_name", None) or ""]
    return any(
        stream_tokens & {token for token in normalize_text(name).split() if len(token) > 2}
        for name in names
    )


# How far a stream's stated start may sit from the event's (#956). Measured on
# a week of production matches where the stream's timezone was known: 971
# pairs fell within 6 hours, none between 6 and 17, and 95 at 17 or more —
# every one of those the wrong day's game. Without a known timezone the stated
# time is not evidence (one provider stamps every stream 03:00), so the gate
# does not apply there.
STATED_TIME_GATE_HOURS = 14

# For a stream that states a time and no date: how close to that time a
# candidate must start, on its own day, for the time to count as naming it
# (#1264). Half an hour covers what a correct time looks like in a name (a
# pre-show start: "06:20 PM" for a 6:30 game) and still separates consecutive
# nights of a series (6:30 / 5:00, 7:00 / 6:00, 8:00 / 7:00 in the replay). A
# time written for another zone sits an hour or more from every candidate.
DATELESS_TIME_TOLERANCE_SECONDS = 30 * 60


# An age group written on a team: "U19", "U-21", "Under 17" (#1313). Ages 6-23
# only, so "U2" and a stray "U30" are not read as one.
_AGE_GROUP_RE = re.compile(r"\b(?:U-?|under[- ]?)(\d{1,2})\b", re.IGNORECASE)


def _age_groups(*texts: str | None) -> frozenset[int]:
    """The age groups named in the texts, as numbers."""
    found: set[int] = set()
    for text in texts:
        for value in _AGE_GROUP_RE.findall(text or ""):
            if 6 <= int(value) <= 23:
                found.add(int(value))
    return frozenset(found)


# A competition whose every team is one age group, where neither the team
# names nor the league code says so (#1397). The World Juniors is under-20
# hockey and TSN names its teams "Sweden" and "Finland"; a stream writing
# "Sweden - Finland U20 Men" named a group no event carried and was refused
# for the whole tournament. Add a league here only when the whole league is
# one age group; a junior league with an age RANGE (OHL, CHL: 16-20) has no
# single number to give and stays out.
_LEAGUE_AGE_GROUPS: dict[str, frozenset[int]] = {
    "iihf_juniors": frozenset({20}),
}


def _event_age_groups(league: str | None, event) -> frozenset[int]:
    """The age groups an event carries: in its teams' names, its own name, or its league code.

    ESPN writes youth sides with the marker ("England U21", "Arsenal U21") and
    names youth competitions with it (``fifa.world.u20``, ``uefa.euro_u21``).
    A league that is one age group without saying so in any of those is in
    ``_LEAGUE_AGE_GROUPS``.
    """
    home, away = getattr(event, "home_team", None), getattr(event, "away_team", None)
    event_league = getattr(event, "league", None) or ""
    found = _age_groups(
        getattr(event, "name", None),
        getattr(home, "name", None),
        getattr(home, "short_name", None),
        getattr(away, "name", None),
        getattr(away, "short_name", None),
        re.sub(r"[._]", " ", league or ""),
        re.sub(r"[._]", " ", event_league),
    )
    for code in (league, event_league):
        found = found | _LEAGUE_AGE_GROUPS.get(code or "", frozenset())
    return found


def _stated_start_gap_hours(ctx: "MatchContext", event) -> float:
    """Hours between the start a stream states and the event's start.

    0 when the stream does not state both a date and a time, or its timezone
    is unknown — the caller only gates on a positive answer.
    """
    normalized = ctx.classified.normalized
    if not (normalized.extracted_date and normalized.extracted_time and ctx.stream_tz):
        return 0.0
    # An unannounced start (#995) is a day, not a time: there is no start to
    # be far from, and the date gate above has already compared the days.
    if getattr(event, "time_tbd", False):
        return 0.0
    stated = datetime.combine(
        normalized.extracted_date, normalized.extracted_time, tzinfo=ctx.stream_tz
    )
    return abs((event.start_time - stated).total_seconds()) / 3600


def _exact_name_forms(team) -> frozenset[str]:
    """The normalized forms a stream can write that ARE this team's name."""
    return frozenset(
        normalize_text(form)
        for form in (
            getattr(team, "name", None),
            getattr(team, "short_name", None),
            getattr(team, "location", None),
        )
        if form
    )


def _exact_sides(team1_norm: str | None, team2_norm: str | None, event) -> int:
    """How many stream sides (0-2) equal one of the event's team names outright.

    A tie-break, never a score (#799). token_set_ratio gives 100 whenever one
    name is a token subset of the other, so a bare "Indiana" scores 100
    against Indiana State Sycamores exactly as it does against the Indiana
    Hoosiers, whose short name it IS. When two candidates score the same, the
    one the stream names outright is the one it means.
    """
    home = _exact_name_forms(event.home_team) if event.home_team else frozenset()
    away = _exact_name_forms(event.away_team) if event.away_team else frozenset()
    straight = (team1_norm in home) + (team2_norm in away)
    swapped = (team1_norm in away) + (team2_norm in home)
    return max(straight, swapped)


@lru_cache(maxsize=65536)
def _best_name_score_cached(
    stream_norm: str, team_name: str, team_short: str, team_abbrev: str
) -> float:
    """Memoized kernel of :func:`_best_name_score` — see its docstring."""
    name_norm = normalize_text(team_name)
    score = (
        0.0
        if residual_contradicts(stream_norm, name_norm)
        else fuzz.token_set_ratio(stream_norm, name_norm)
    )

    short = team_short
    if not short or short == team_name:
        return score

    short_norm = normalize_text(short)
    short_score = fuzz.token_set_ratio(stream_norm, short_norm)
    if short_score <= score:
        return score

    abbrev = normalize_text(team_abbrev)
    if _short_name_leg_is_safe(stream_norm, name_norm, short_norm, abbrev):
        return short_score
    return score


@dataclass
class MatchContext:
    """Context for a matching attempt."""

    stream_name: str
    stream_id: int
    group_id: int
    target_date: date
    generation: int
    user_tz: ZoneInfo
    classified: ClassifiedStream  # From classifier

    # Optional fields (must come after required fields)
    stream_tz: ZoneInfo | None = None  # TZ for stream dates
    team1: str | None = None  # Extracted team names (from classifier)
    team2: str | None = None

    # EPG matching (bead t5e): absolute broadcast instant of the matched program.
    # When set, same-team candidate events are ranked by absolute time proximity
    # to this anchor (nearest eligible start wins) instead of by calendar
    # date — so a series game whose title repeats across nights, or a post-game
    # encore airing, binds to the correct occurrence. The match cache is bypassed
    # for anchored matches (same title, different instants must not collide).
    anchor_dt: "datetime | None" = None
    anchor_end_dt: "datetime | None" = None

    # Sport durations for ongoing event detection (hours)
    sport_durations: dict[str, float] = field(default_factory=dict)

    # What this run searches for the stream (#1264): the leagues, and the
    # prefetch when the batch has one. The cache check reads them to confirm
    # that a cached upcoming event is still listed; left unset, every upcoming
    # event is a cache miss.
    search_leagues: Sequence[str] = ()
    prefetched_events: "dict[str, list[Event]] | None" = field(default=None, repr=False)

    def is_event_in_search_window(self, event: "Event") -> bool:
        """Check if an event falls within the 30-day search window for matching.

        V2 uses full 30-day cache for matching to support stats tracking.
        The lifecycle layer will categorize matched-but-past events as EXCLUDED,
        allowing users to see that streams matched correctly even if events are over.

        Final/completed status is NOT checked here - lifecycle handles exclusions.
        """
        event_date = _local_date(event.start_time, self.user_tz)

        earliest_date = self.target_date - timedelta(days=MATCH_WINDOW_DAYS)

        return event_date >= earliest_date


class TeamMatcher:
    """Matches team-vs-team streams to provider events.

    Flow:
    1. Check user-corrected cache (pinned)
    2. Check algorithmic cache
    3. Match via: aliases → patterns → fuzzy
    4. Validate date
    5. Cache result
    """

    def __init__(
        self,
        service: SportsDataService,
        cache: StreamMatchCache,
        db_factory: Any = None,
        days_ahead: int = 3,
        include_leagues: AbstractSet[str] | None = None,
    ):
        """Initialize matcher.

        Args:
            service: Sports data service for event/team lookups
            cache: Stream match cache
            db_factory: Optional database factory for alias lookups
            days_ahead: Days to look ahead for events (default 3)
            include_leagues: Leagues whose events this group subscribes to
                (None = unknown); used only to refine a fixture veto into
                FIXTURE_LEAGUE_NOT_SUBSCRIBED (#791)
        """
        self._service = service
        self._cache = cache
        self._db = db_factory
        self._fuzzy = get_matcher()
        self._days_ahead = days_ahead
        self._include_leagues = include_leagues
        # Load user-defined aliases from database
        # Forward cache: (alias, league) -> canonical
        self._user_aliases: UserAliasCache = self._load_user_aliases()
        # Reverse cache: alias -> [(canonical, league), ...]
        # Enables finding canonical name without knowing league first
        self._reverse_aliases: dict[str, list[tuple[str, str]]] = self._build_reverse_cache()
        # Locale-aware country name resolver (e.g. "brasil" → "Brazil")
        # Process-wide (see get_country_resolver): read-only after construction,
        # and ~17ms to build — which was 92% of this constructor's cost, paid
        # once per event group.
        self._country_resolver = get_country_resolver()
        # Memoize country resolution per team name: it's deterministic and the
        # same names are re-checked against every candidate event. Without this
        # the [ALIAS] log line repeats once per candidate (147x in #256).
        self._country_resolve_cache: dict[str, str | None] = {}
        # Memo for _resolve_alias, keyed (team_name, league). Cleared by
        # reload_aliases so a user's edit takes effect immediately.
        self._alias_resolve_cache: dict[tuple[str, str | None], str | None] = {}
        # Memo for the flattened prefetched-candidate list (see
        # _prefetched_candidates). Keyed by league set + date window, and reset
        # whenever a different prefetch dict arrives.
        self._candidates_source: dict[str, list[Event]] | None = None
        # (league, event id) -> event for the prefetch last seen by the cache
        # check (#1264); rebuilt when the prefetch is replaced.
        self._listed_source: dict[str, list[Event]] | None = None
        self._listed_index: dict[tuple[str, str], Event] = {}
        self._candidates_memo: dict[
            tuple[tuple[str, ...], _DateWindow | None], tuple[tuple[str, Event], ...]
        ] = {}
        # Window-filtered candidates per (candidate tuple, target date, tz).
        # Loop-invariant across the streams of a batch (#742/#747).
        self._in_window_memo: dict[tuple[int, Any, Any], tuple[tuple[str, Event], ...]] = {}
        # Token index per in-window candidate tuple (#747), keyed by identity.
        # Shared by every stream in the batch — see candidate_index.
        self._token_index_memo: dict[int, CandidateTokenIndex] = {}
        # league -> count per candidate tuple, for the narrowed fixture count (#747).
        self._league_counts_memo: dict[int, dict[str, int]] = {}
        # Global team identity index (epic goax), built lazily on first use so
        # matchers constructed without a db_factory (tests, racing/tennis paths)
        # cost nothing. _identity_loaded distinguishes "not tried yet" from
        # "tried and unavailable".
        self._identity_index: TeamIdentityIndex | None = None
        self._identity_loaded = False
        # Events whose teams this matcher has already taught the index (#912),
        # so the per-stream call in the candidate loop costs a set lookup per
        # event, and nothing at all for a shared candidate tuple seen before.
        self._taught_event_keys: set[tuple[str, str]] = set()
        self._taught_candidates: list[tuple[tuple[str, Event], ...]] = []

    def reload_aliases(self) -> None:
        """Reload aliases from database.

        Call this after alias CRUD operations to update the in-memory caches.
        Rebuilds both the forward cache (alias, league) -> canonical and
        the reverse cache alias -> [(canonical, league), ...].
        """
        self._user_aliases = self._load_user_aliases()
        self._reverse_aliases = self._build_reverse_cache()
        self._alias_resolve_cache.clear()
        logger.info(
            "[ALIAS] Reloaded aliases: %d forward, %d reverse entries",
            len(self._user_aliases),
            len(self._reverse_aliases),
        )

    def match_single_league(
        self,
        classified: ClassifiedStream,
        league: str,
        target_date: date,
        group_id: int,
        stream_id: int,
        generation: int,
        user_tz: ZoneInfo,
        sport_durations: dict[str, float] | None = None,
        stream_tz: ZoneInfo | None = None,
        anchor_dt: "datetime | None" = None,
        anchor_end_dt: "datetime | None" = None,
    ) -> MatchOutcome:
        """Single-league matching - search only the specified league.

        Used for team EPG where the league is known from the team config.

        Args:
            classified: Pre-classified stream
            league: Authoritative league code
            target_date: Date to match events for
            group_id: Event group ID (for caching)
            stream_id: Stream ID (for caching)
            generation: Cache generation counter
            user_tz: User timezone for date validation
            sport_durations: Sport duration settings for ongoing event detection
            stream_tz: Timezone for interpreting stream dates (from stream or group)

        Returns:
            MatchOutcome with result
        """
        if classified.category != StreamCategory.TEAM_VS_TEAM:
            return MatchOutcome.filtered(
                FilteredReason.NOT_EVENT,
                stream_name=classified.normalized.original,
                stream_id=stream_id,
            )

        ctx = MatchContext(
            stream_name=classified.normalized.original,
            stream_id=stream_id,
            group_id=group_id,
            target_date=target_date,
            generation=generation,
            user_tz=user_tz,
            stream_tz=stream_tz,
            classified=classified,
            team1=classified.team1,
            team2=classified.team2,
            sport_durations=sport_durations or {},
            anchor_dt=anchor_dt,
            anchor_end_dt=anchor_end_dt,
            search_leagues=(league,),
        )

        # Check cache first
        cache_result = self._check_cache(ctx)
        if cache_result:
            return cache_result

        # Fetch events from MATCH_WINDOW_DAYS back to days_ahead
        # - Today + future: fetch from API (ESPN)
        # - Past: always use cache
        # - TSDB leagues: always cache-only
        is_tsdb = self._service.get_provider_name(league) == "tsdb"
        events = []
        for offset in range(-MATCH_WINDOW_DAYS, self._days_ahead + 1):
            fetch_date = target_date + timedelta(days=offset)
            # Today and future: fetch from API; Past/TSDB: cache only
            cache_only = is_tsdb or offset < 0
            events.extend(self._service.get_events(league, fetch_date, cache_only=cache_only))

        if not events:
            return MatchOutcome.failed(
                FailedReason.NO_EVENT_FOUND,
                stream_name=ctx.stream_name,
                stream_id=stream_id,
                detail=f"No events in {league} for {target_date}",
                parsed_team1=ctx.team1,
                parsed_team2=ctx.team2,
            )

        # Try to match (is_event_ongoing filters out completed yesterday events)
        result = self._match_against_events(ctx, events, league)

        # Cache successful matches
        if result.is_matched and result.event:
            self._cache_result(ctx, result)

        return result

    def match_multi_league(
        self,
        classified: ClassifiedStream,
        enabled_leagues: list[str],
        target_date: date,
        group_id: int,
        stream_id: int,
        generation: int,
        user_tz: ZoneInfo,
        sport_durations: dict[str, float] | None = None,
        prefetched_events: dict[str, list["Event"]] | None = None,
        stream_tz: ZoneInfo | None = None,
        anchor_dt: "datetime | None" = None,
        anchor_end_dt: "datetime | None" = None,
    ) -> MatchOutcome:
        """Multi-league matching with league hint detection.

        Used for event EPG groups with multiple leagues configured.

        Strategy:
        1. Check cache
        2. Detect league hint from stream name
           - If hint not in enabled_leagues → FILTERED:LEAGUE_NOT_INCLUDED
           - If hint in enabled_leagues → search only that league
        3. If no hint, search all enabled leagues
        4. Match and cache

        Args:
            classified: Pre-classified stream
            enabled_leagues: List of league codes enabled for this group
            target_date: Date to match events for
            group_id: Event group ID (for caching)
            stream_id: Stream ID (for caching)
            generation: Cache generation counter
            user_tz: User timezone for date validation
            sport_durations: Sport duration settings for ongoing event detection
            prefetched_events: Optional pre-fetched events by league (for performance)
            stream_tz: Timezone for interpreting stream dates (from stream or group)

        Returns:
            MatchOutcome with result
        """
        if classified.category != StreamCategory.TEAM_VS_TEAM:
            return MatchOutcome.filtered(
                FilteredReason.NOT_EVENT,
                stream_name=classified.normalized.original,
                stream_id=stream_id,
            )

        ctx = MatchContext(
            stream_name=classified.normalized.original,
            stream_id=stream_id,
            group_id=group_id,
            target_date=target_date,
            generation=generation,
            user_tz=user_tz,
            stream_tz=stream_tz,
            classified=classified,
            team1=classified.team1,
            team2=classified.team2,
            sport_durations=sport_durations or {},
            anchor_dt=anchor_dt,
            anchor_end_dt=anchor_end_dt,
            search_leagues=enabled_leagues,
            prefetched_events=prefetched_events,
        )

        # Check cache first
        cache_result = self._check_cache(ctx)
        if cache_result:
            return cache_result

        # Detect league hint (can be single league or list for umbrella brands like EFL)
        league_hint = classified.league_hint

        if league_hint:
            # Normalize to list for uniform handling
            hint_leagues = [league_hint] if isinstance(league_hint, str) else league_hint
            # Filter to only leagues that are enabled for this group
            valid_leagues = [lg for lg in hint_leagues if lg in enabled_leagues]

            if not valid_leagues:
                # None of the hinted leagues are enabled
                hint_display = (
                    league_hint if isinstance(league_hint, str) else ", ".join(league_hint)
                )
                return MatchOutcome.filtered(
                    FilteredReason.LEAGUE_NOT_INCLUDED,
                    stream_name=ctx.stream_name,
                    stream_id=stream_id,
                    detail=f"League '{hint_display}' not in enabled leagues",
                )
            # Narrow search to valid hinted leagues
            leagues_to_search = valid_leagues
        else:
            # No hint, search all enabled leagues
            leagues_to_search = enabled_leagues

        # Use prefetched events if available (much faster for multi-stream matching)
        # Otherwise, fetch events: use full 30-day cache for matching
        all_events: Sequence[tuple[str, Event]] = []

        if prefetched_events:
            # Use pre-fetched events (already fetched once for all streams)
            all_events = self._prefetched_candidates(prefetched_events, leagues_to_search)
        else:
            # Fallback: fetch events per-stream (slower, used when no prefetch)
            for league in leagues_to_search:
                is_tsdb = self._service.get_provider_name(league) == "tsdb"
                for offset in range(-MATCH_WINDOW_DAYS, self._days_ahead + 1):
                    fetch_date = target_date + timedelta(days=offset)
                    # Today and future: fetch from API; Past/TSDB: cache only
                    cache_only = is_tsdb or offset < 0
                    events = self._service.get_events(league, fetch_date, cache_only=cache_only)
                    for event in events:
                        all_events.append((league, event))

        if not all_events:
            return MatchOutcome.failed(
                FailedReason.NO_EVENT_FOUND,
                stream_name=ctx.stream_name,
                stream_id=stream_id,
                detail=f"No events in any league for {target_date}",
                parsed_team1=ctx.team1,
                parsed_team2=ctx.team2,
            )

        # Try to match against all events
        result = self._match_against_multi_league_events(ctx, all_events)

        supplemental = self._reversed_fixture_schedule_candidates(ctx, result, all_events)
        if supplemental:
            result = self._match_against_multi_league_events(ctx, (*all_events, *supplemental))

        # If match failed with NO_EVENT_FOUND, try reverse alias resolution
        # This handles cases where classifier couldn't detect league but user has aliases
        if result.is_failed and result.failed_reason in (
            FailedReason.NO_EVENT_FOUND,
            FailedReason.CANDIDATES_GATED,
        ):
            retry_result = self._try_reverse_alias_match(ctx, all_events, leagues_to_search)
            if retry_result and retry_result.is_matched:
                result = retry_result

        # Cache successful matches
        if result.is_matched and result.event:
            self._cache_result(ctx, result)

        return result

    def _reversed_fixture_schedule_candidates(
        self,
        ctx: MatchContext,
        result: MatchOutcome,
        candidates: Sequence[tuple[str, Event]],
    ) -> tuple[tuple[str, Event], ...]:
        """Load a missing simultaneous reverse fixture from its team's schedule.

        Some providers' league scoreboards omit split-squad fixtures that their
        team schedules include. Only consult that richer source when a stream's
        explicit venue notation contradicts an otherwise valid selected event.
        """
        event = result.event
        separator = (ctx.classified.separator_found or "").strip().lower()
        if (
            not result.is_matched
            or event is None
            or event.provider not in {"mlbstats", "espn"}
            or not event.home_team.id
            or not event.away_team.id
            or (self._include_leagues is not None and event.league not in self._include_leagues)
            or self._has_away_home_orientation(ctx, event)
            or (separator not in {"@", "at"} and not separator.startswith("vs"))
        ):
            return ()

        known_ids = {(league, candidate.provider, candidate.id) for league, candidate in candidates}
        try:
            scheduled = self._service.get_team_schedule(
                event.home_team.id, event.league, days_ahead=self._days_ahead
            )
        except Exception as exc:
            logger.debug(
                "[SPLIT_SQUAD] Supplemental schedule unavailable for %s: %s", event.id, exc
            )
            return ()
        supplemental = tuple(
            (event.league, candidate)
            for candidate in scheduled
            if (
                candidate.start_time == event.start_time
                and candidate.away_team.id == event.home_team.id
                and candidate.home_team.id == event.away_team.id
                and (event.league, candidate.provider, candidate.id) not in known_ids
            )
        )
        if supplemental:
            logger.debug(
                "[SPLIT_SQUAD] stream_id=%d selected=%s supplemental=%s source=team_schedule",
                ctx.stream_id,
                event.id,
                [candidate.id for _, candidate in supplemental],
            )
        return supplemental

    def match_team_only(
        self,
        classified: ClassifiedStream,
        enabled_leagues: list[str],
        target_date: date,
        group_id: int,
        stream_id: int,
        generation: int,
        user_tz: ZoneInfo,
        sport_durations: dict[str, float] | None = None,
        prefetched_events: dict[str, list[Event]] | None = None,
        stream_tz: ZoneInfo | None = None,
        anchor_dt: "datetime | None" = None,
    ) -> list[MatchOutcome]:
        """Match a single-team branded stream (TEAM_ONLY) to all its events in the window.

        Unlike TEAM_VS_TEAM, the stream carries one team's brand (e.g.
        "NHL | Toronto Maple Leafs") and should be added to every event where
        that team plays within the date window. Returns one MatchOutcome per
        matched event so the caller can fan out to multiple channels.

        Args:
            classified: Pre-classified stream (category must be TEAM_ONLY)
            enabled_leagues: League codes subscribed for this group
            target_date: Date to anchor the search window
            group_id: Event group ID (for caching)
            stream_id: Stream ID (for caching)
            generation: Cache generation counter
            user_tz: User timezone for date validation
            sport_durations: Sport duration settings
            prefetched_events: Optional pre-fetched events by league
            stream_tz: Timezone for interpreting stream dates

        Returns:
            List of MatchOutcome — one per matched event, or a single
            filtered/failed outcome if nothing matched.
        """
        if classified.category != StreamCategory.TEAM_ONLY:
            return [
                MatchOutcome.filtered(
                    FilteredReason.NOT_EVENT,
                    stream_name=classified.normalized.original,
                    stream_id=stream_id,
                )
            ]

        stream_name = classified.normalized.original

        # Narrow search by league hint (same logic as match_multi_league)
        league_hint = classified.league_hint
        if league_hint:
            hint_leagues = [league_hint] if isinstance(league_hint, str) else league_hint
            valid_leagues = [lg for lg in hint_leagues if lg in enabled_leagues]
            if not valid_leagues:
                hint_display = (
                    league_hint if isinstance(league_hint, str) else ", ".join(league_hint)
                )
                return [
                    MatchOutcome.filtered(
                        FilteredReason.LEAGUE_NOT_INCLUDED,
                        stream_name=stream_name,
                        stream_id=stream_id,
                        detail=f"League '{hint_display}' not in enabled leagues",
                    )
                ]
            leagues_to_search = valid_leagues
        else:
            leagues_to_search = enabled_leagues

        # Narrow date window to ±2 days to minimise false positives.
        window_days = 2
        all_events: Sequence[tuple[str, Event]] = []
        if prefetched_events:
            all_events = self._prefetched_candidates(
                prefetched_events,
                leagues_to_search,
                window=_DateWindow(user_tz, target_date, window_days),
            )
        else:
            is_tsdb_map = {
                lg: self._service.get_provider_name(lg) == "tsdb" for lg in leagues_to_search
            }
            for league in leagues_to_search:
                for offset in range(-window_days, window_days + 1):
                    fetch_date = target_date + timedelta(days=offset)
                    cache_only = is_tsdb_map[league] or offset < 0
                    events = self._service.get_events(league, fetch_date, cache_only=cache_only)
                    for event in events:
                        all_events.append((league, event))

        if not all_events:
            return [
                MatchOutcome.failed(
                    FailedReason.NO_EVENT_FOUND,
                    stream_name=stream_name,
                    stream_id=stream_id,
                    detail=f"No events in window ±{window_days}d for {target_date}",
                    parsed_team1=classified.team1,
                )
            ]

        team_norm = normalize_for_matching(classified.team1) if classified.team1 else None
        if not team_norm:
            return [
                MatchOutcome.failed(
                    FailedReason.TEAMS_NOT_PARSED,
                    stream_name=stream_name,
                    stream_id=stream_id,
                    detail="No team candidate extracted",
                )
            ]

        # Identity gate (#1108). The fixture gate (#619) vetoes cross-sport
        # pairs on two-sided streams, but a team-only name never met it, and
        # token_set_ratio hands a subset a free 100: every token of "florida
        # panthers" is in "Florida International Panthers", and "rangers" is a
        # subset of "new york rangers", so an NHL team feed was attached to
        # FIU football and Rangers FC channels run after run. Same rules as
        # the pair gate: only an EXACT full-name identity speaks (a short
        # name, bare city or code defers — "Panthers" is five teams), a league
        # the index has no teams for is never vetoed, and an explicit league
        # hint keeps its #627 hatch. Teach the index the schedule first (#912).
        self._teach_candidates(all_events)
        identity_leagues = None if league_hint else self._identity_leagues(classified.team1)

        matched_outcomes: list[MatchOutcome] = []
        seen_event_ids: set[str] = set()
        identity_rejected = 0
        scored = 0

        for league, event in all_events:
            if event.id in seen_event_ids:
                continue

            if anchor_dt is not None:
                if _eligible_anchor_distance_seconds(event, anchor_dt) is None:
                    continue
            if self._fixture_vetoes(identity_leagues, event.league):
                identity_rejected += 1
                continue
            scored += 1
            score, side = self._score_single_team_against_event(team_norm, event)
            if score is None:
                continue
            seen_event_ids.add(event.id)
            logger.debug(
                "[TEAM_ONLY] Matched: stream_id=%d team='%s' event=%s league=%s conf=%.0f%%",
                stream_id,
                classified.team1,
                event.id,
                league,
                score,
            )
            matched_outcomes.append(
                MatchOutcome.matched(
                    MatchMethod.FUZZY,
                    event,
                    detected_league=league,
                    confidence=score / 100.0,
                    stream_name=stream_name,
                    stream_id=stream_id,
                    parsed_team1=classified.team1,
                    # Which event side the branded team is (#489) — the lifecycle
                    # persists that side's team id per-stream for ordering rules.
                    matched_side=side,
                )
            )

        if matched_outcomes:
            return matched_outcomes

        if identity_rejected and not scored:
            # Every candidate was vetoed: the stream names a real team and
            # none of the events in the window are in a league it plays in.
            # "No event found" would send the user hunting for a scheduling
            # gap; refine to the #791 reason when the team's leagues exist
            # but none are subscribed.
            if (
                identity_leagues
                and self._include_leagues is not None
                and identity_leagues.isdisjoint(self._include_leagues)
            ):
                reason = FailedReason.FIXTURE_LEAGUE_NOT_SUBSCRIBED
            else:
                reason = FailedReason.FIXTURE_NOT_IN_LEAGUE
            plays_in = ", ".join(sorted(identity_leagues or set()))
            return [
                MatchOutcome.failed(
                    reason,
                    stream_name=stream_name,
                    stream_id=stream_id,
                    detail=(
                        f"'{classified.team1}' plays in {plays_in}; "
                        f"{identity_rejected} candidate(s) in other leagues skipped"
                    ),
                    parsed_team1=classified.team1,
                )
            ]

        return [
            MatchOutcome.failed(
                FailedReason.NO_EVENT_FOUND,
                stream_name=stream_name,
                stream_id=stream_id,
                detail=f"No event found for team '{classified.team1}'",
                parsed_team1=classified.team1,
            )
        ]

    def match_all_star(
        self,
        classified: ClassifiedStream,
        enabled_leagues: list[str],
        target_date: date,
        group_id: int,
        stream_id: int,
        generation: int,
        user_tz: ZoneInfo,
        sport_durations: dict[str, float] | None = None,
        prefetched_events: dict[str, list[Event]] | None = None,
        stream_tz: ZoneInfo | None = None,
        anchor_dt: "datetime | None" = None,
    ) -> list[MatchOutcome]:
        """Match an All-Star stream (ALL_STAR) to the league's All-Star event.

        ESPN serves All-Star games inside the normal league scoreboard as two
        pseudo-teams whose names both carry an "All-Star(s)" token. We resolve
        the classified stream to the event in the hinted league(s) whose
        competitors are both All-Star squads (see ``is_all_star_event``) —
        name-agnostic, so the yearly-varying opponent needs no hardcoding.
        There is one All-Star event per league per season, so this normally
        returns a single outcome.

        Args:
            classified: Pre-classified stream (category must be ALL_STAR)
            enabled_leagues: League codes subscribed for this group
            target_date: Date to anchor the search window
            group_id: Event group ID (unused; kept for call-site symmetry)
            stream_id: Stream ID (for logging/outcomes)
            generation: Cache generation counter (unused; symmetry)
            user_tz: User timezone for the date window
            sport_durations: Sport duration settings (unused; symmetry)
            prefetched_events: Optional pre-fetched events by league
            stream_tz: Timezone for interpreting stream dates (unused; symmetry)
            anchor_dt: EPG path — gate to the live occurrence near this instant

        Returns:
            List of MatchOutcome — one per matched All-Star event, or a single
            filtered/failed outcome if nothing matched.
        """
        if classified.category != StreamCategory.ALL_STAR:
            return [
                MatchOutcome.filtered(
                    FilteredReason.NOT_EVENT,
                    stream_name=classified.normalized.original,
                    stream_id=stream_id,
                )
            ]

        stream_name = classified.normalized.original

        # An ALL_STAR classification always carries a league hint (enforced by
        # the classifier); narrow to the hinted leagues this group subscribes to.
        league_hint = classified.league_hint
        hint_leagues = [league_hint] if isinstance(league_hint, str) else list(league_hint or [])
        leagues_to_search = [lg for lg in hint_leagues if lg in enabled_leagues]
        if not leagues_to_search:
            hint_display = ", ".join(hint_leagues) if hint_leagues else "?"
            return [
                MatchOutcome.filtered(
                    FilteredReason.LEAGUE_NOT_INCLUDED,
                    stream_name=stream_name,
                    stream_id=stream_id,
                    detail=f"League '{hint_display}' not in enabled leagues",
                )
            ]

        # Narrow date window to ±2 days to minimise false positives.
        window_days = 2
        all_events: Sequence[tuple[str, Event]] = []
        if prefetched_events:
            all_events = self._prefetched_candidates(
                prefetched_events,
                leagues_to_search,
                window=_DateWindow(user_tz, target_date, window_days),
            )
        else:
            for league in leagues_to_search:
                is_tsdb = self._service.get_provider_name(league) == "tsdb"
                for offset in range(-window_days, window_days + 1):
                    fetch_date = target_date + timedelta(days=offset)
                    cache_only = is_tsdb or offset < 0
                    events = self._service.get_events(league, fetch_date, cache_only=cache_only)
                    for event in events:
                        all_events.append((league, event))

        matched_outcomes: list[MatchOutcome] = []
        seen_event_ids: set[str] = set()
        for league, event in all_events:
            if event.id in seen_event_ids:
                continue
            if not is_all_star_event(event):
                continue
            if anchor_dt is not None:
                if _eligible_anchor_distance_seconds(event, anchor_dt) is None:
                    continue
            seen_event_ids.add(event.id)
            logger.debug(
                "[ALL_STAR] Matched: stream_id=%d league=%s event=%s (%s vs %s)",
                stream_id,
                league,
                event.id,
                event.away_team.name,
                event.home_team.name,
            )
            matched_outcomes.append(
                MatchOutcome.matched(
                    MatchMethod.FUZZY,
                    event,
                    detected_league=league,
                    confidence=1.0,
                    stream_name=stream_name,
                    stream_id=stream_id,
                )
            )

        if matched_outcomes:
            return matched_outcomes

        return [
            MatchOutcome.failed(
                FailedReason.NO_EVENT_FOUND,
                stream_name=stream_name,
                stream_id=stream_id,
                detail=f"No All-Star event in window ±{window_days}d for {target_date}",
            )
        ]

    # =========================================================================
    # PRIVATE METHODS
    # =========================================================================

    def _prefetched_candidates(
        self,
        prefetched_events: dict[str, list[Event]],
        leagues_to_search: list[str],
        *,
        window: _DateWindow | None = None,
    ) -> tuple[tuple[str, Event], ...]:
        """Flattened ``[(league, event)]`` candidates, memoized for the batch.

        Every stream used to rebuild this list from the same prefetch — tens of
        thousands of tuple allocations per stream, plus an ``astimezone`` per
        event for the date-windowed callers. The list depends only on the
        prefetch, the leagues being searched and the window, and streams share
        those (the league set varies only when a stream carries a league hint),
        so it is built once per distinct key instead of once per stream.

        Returns a tuple, not a list: the result is shared by every stream in
        the batch, so a caller that mutated it would corrupt the candidates of
        every stream after it. Immutability makes that a TypeError instead of
        a quietly wrong guide.

        Freshness rests on ``prefetched_events`` being *replaced* rather than
        mutated in place — see the note at its producer,
        ``StreamMatcher._prefetch_events``.
        """
        if self._candidates_source is not prefetched_events:
            self._candidates_source = prefetched_events
            self._candidates_memo = {}
            self._taught_candidates = []
            self._in_window_memo = {}
            self._token_index_memo = {}
            self._league_counts_memo = {}

        key = (tuple(leagues_to_search), window)
        cached = self._candidates_memo.get(key)
        if cached is not None:
            return cached

        candidates: list[tuple[str, Event]] = []
        for league in leagues_to_search:
            for event in prefetched_events.get(league, ()):
                if window is not None:
                    event_date = _local_date(event.start_time, window.user_tz)
                    if abs((event_date - window.target_date).days) > window.days:
                        continue
                candidates.append((league, event))

        frozen = tuple(candidates)
        self._candidates_memo[key] = frozen
        return frozen

    def _check_cache(self, ctx: MatchContext) -> MatchOutcome | None:
        """Check cache for existing match.

        User-corrected entries are always trusted (pinned).
        Algorithmic entries are validated against date. An upcoming event is
        served only while this run still lists it (``_listed_event``, which
        reads ``ctx.search_leagues`` / ``ctx.prefetched_events``).
        """
        # Anchored (EPG) matches are keyed only by title in the cache, but two
        # programs with the same title (a series' Game 1/Game 2, or a live airing
        # + its encore) must resolve to different events by their own instant.
        # Skip the cache so each program is matched fresh against its anchor.
        if ctx.anchor_dt is not None:
            return None

        entry = self._cache.get(ctx.group_id, ctx.stream_id, ctx.stream_name)
        if not entry:
            return None

        # A manually skipped stream is a pinned no-match decision.  Older
        # versions stored it as NULL, so retain support for those rows as well.
        if entry.user_corrected and entry.event_id in (None, USER_SKIPPED_EVENT_ID):
            self._cache.touch(ctx.group_id, ctx.stream_id, ctx.stream_name, ctx.generation)
            logger.debug("[CACHE_SKIP] stream_id=%d (user skipped)", ctx.stream_id)
            return MatchOutcome.filtered(
                FilteredReason.USER_SKIPPED,
                stream_name=ctx.stream_name,
                stream_id=ctx.stream_id,
                detail="Skipped by user",
            )

        # Reconstruct event from cached data
        event = self._reconstruct_event(entry.cached_data)
        if not event:
            # Cache entry is invalid
            logger.debug(
                "[MATCH_CACHE] Invalid: failed to reconstruct event for stream=%d", ctx.stream_id
            )
            self._cache.delete(ctx.group_id, ctx.stream_id, ctx.stream_name)
            return None

        # User-corrected entries are pinned - always trust them regardless of date
        if entry.user_corrected:
            self._cache.touch(ctx.group_id, ctx.stream_id, ctx.stream_name, ctx.generation)
            logger.debug(
                "[CACHE_HIT] stream_id=%d event=%s (user corrected)",
                ctx.stream_id,
                event.id,
            )
            return MatchOutcome.matched(
                MatchMethod.USER_CORRECTED,
                event,
                detected_league=entry.league,
                confidence=1.0,
                stream_name=ctx.stream_name,
                stream_id=ctx.stream_id,
                parsed_team1=ctx.team1,
                parsed_team2=ctx.team2,
            )

        # A match cached before the age-group gate existed (#1313) does not
        # replay: a youth stream on a senior event is matched again, and the
        # gate in the candidate loop refuses it. A user's pick, above, stands.
        stream_age_groups = _age_groups(ctx.stream_name)
        if stream_age_groups and not (stream_age_groups & _event_age_groups(entry.league, event)):
            logger.debug(
                "[MATCH_CACHE] Stream names age group %s, cached event %s does not",
                sorted(stream_age_groups),
                event.id,
            )
            return None

        # V1 Parity: Cached events from yesterday should be re-matched to get fresh status.
        # The cached event has OLD status from when it was cached, which may have
        # changed to "final". Re-matching ensures we get current status from ESPN.
        event_date = event.start_time.astimezone(ctx.user_tz).date()
        session_dates = {
            s.start_time.astimezone(ctx.user_tz).date()
            for s in (event.sessions or [])
            if s.start_time is not None
        }
        active_today = event_date == ctx.target_date or ctx.target_date in session_dates
        latest_event_date = max({event_date} | session_dates)
        if latest_event_date < ctx.target_date:
            # Event is from a previous day - invalidate cache to get fresh status
            logger.debug(
                "[MATCH_CACHE] Stale: event from %s < target %s",
                latest_event_date,
                ctx.target_date,
            )
            return None

        # Today's events (or active multi-day events): use cache.
        #
        # An upcoming event (event_date > target_date) is served only when
        # both hold (#1264):
        #
        # * This run still lists it. The cached copy is the event as it was
        #   when the stream first matched; the listed object is the event as
        #   it is now, and that is the one returned — a rescheduled game must
        #   not keep its old start until its old day arrives. An event the run
        #   no longer lists is a miss.
        # * The stream's own trusted date is one of the event's days — the
        #   same day, not the day beside it. The matcher's one-day slack lets
        #   "(Nov 21)" match the Nov 20 game while that is the only game
        #   listed; when the Nov 21 game is published it wins on the date, and
        #   it can only win if this stream is matched again.
        #
        # Anything else is re-matched, as every upcoming event was before.
        if not active_today:
            extracted_date = ctx.classified.normalized.extracted_date
            if extracted_date is None or not ctx.classified.normalized.extracted_date_trusted:
                logger.debug(
                    "[MATCH_CACHE] Mismatch: event from %s != target %s",
                    event_date,
                    ctx.target_date,
                )
                return None
            listed = self._listed_event(ctx, entry.league, event)
            if listed is None:
                logger.debug(
                    "[MATCH_CACHE] Upcoming event %s is not in this run's candidates", event.id
                )
                return None
            compare_tz = ctx.stream_tz or ctx.user_tz
            listed_dates = {listed.start_time.astimezone(compare_tz).date()} | {
                s.start_time.astimezone(compare_tz).date()
                for s in (listed.sessions or [])
                if s.start_time is not None
            }
            if extracted_date not in listed_dates:
                logger.debug(
                    "[MATCH_CACHE] Upcoming event %s is not on the stream's date %s",
                    event.id,
                    extracted_date,
                )
                return None
            event = listed

        # Touch the cache entry only after validation succeeds (#1264)
        self._cache.touch(ctx.group_id, ctx.stream_id, ctx.stream_name, ctx.generation)

        logger.debug(
            "[CACHE_HIT] stream_id=%d event=%s",
            ctx.stream_id,
            event.id,
        )
        return MatchOutcome.matched(
            MatchMethod.CACHE,
            event,
            detected_league=entry.league,
            confidence=1.0,
            stream_name=ctx.stream_name,
            stream_id=ctx.stream_id,
            parsed_team1=ctx.team1,
            parsed_team2=ctx.team2,
            origin_match_method=entry.match_method,  # Original method (fuzzy, alias, etc.)
        )

    def _listed_event(
        self,
        ctx: MatchContext,
        league: str | None,
        cached: Event,
    ) -> Event | None:
        """This run's own copy of a cached event, or None when the run has none.

        The candidates of a run are the prefetch when there is one, otherwise
        what the service returns for the day. Only the league the cached match
        was found in is read, and only while the stream still searches it.
        """
        if not league or league not in ctx.search_leagues:
            return None
        prefetched_events = ctx.prefetched_events
        if prefetched_events:
            if self._listed_source is not prefetched_events:
                # Same freshness rule as ``_prefetched_candidates``: the
                # prefetch is replaced, never mutated in place.
                self._listed_source = prefetched_events
                self._listed_index = {
                    (lg, event.id): event
                    for lg, events in prefetched_events.items()
                    for event in events
                }
            return self._listed_index.get((league, cached.id))
        cache_only = self._service.get_provider_name(league) == "tsdb"
        day = cached.start_time.astimezone(ctx.user_tz).date()
        for event in self._service.get_events(league, day, cache_only=cache_only):
            if event.id == cached.id:
                return event
        return None

    def _match_against_events(
        self,
        ctx: MatchContext,
        events: list[Event],
        league: str,
    ) -> MatchOutcome:
        """Single-league entry point: every candidate carries ``league``."""
        return self._match_against_candidates(ctx, [(league, event) for event in events])

    def _match_against_multi_league_events(
        self,
        ctx: MatchContext,
        events: Sequence[tuple[str, Event]],
    ) -> MatchOutcome:
        """Multi-league entry point: candidates already carry their league."""
        return self._match_against_candidates(ctx, events)

    def _league_counts(self, candidates: Sequence[tuple[str, Event]]) -> dict[str, int]:
        """``league -> candidate count``, memoized for the shared batch tuple (#747)."""
        if not isinstance(candidates, tuple):
            counts: dict[str, int] = {}
            for _lg, event in candidates:
                counts[event.league] = counts.get(event.league, 0) + 1
            return counts

        cached = self._league_counts_memo.get(id(candidates))
        if cached is None:
            cached = {}
            for _lg, event in candidates:
                cached[event.league] = cached.get(event.league, 0) + 1
            self._league_counts_memo[id(candidates)] = cached
        return cached

    def _fixture_rejected_outside(
        self,
        in_window: Sequence[tuple[str, Event]],
        kept: Sequence[tuple[str, Event]],
        fixture_leagues: set[str],
        hinted_leagues: set[str],
    ) -> int:
        """How many narrowed-away candidates the fixture gate would have vetoed.

        See the call site for why this exists. Counting by league rather than by
        candidate is exact for the gate itself, because ``_fixture_vetoes`` reads
        nothing but the league.
        """
        total = self._league_counts(in_window)
        kept_counts = self._league_counts(kept)
        rejected = 0
        for league, count in total.items():
            remaining = count - kept_counts.get(league, 0)
            if not remaining or league in hinted_leagues:
                continue
            if self._fixture_vetoes(fixture_leagues, league):
                rejected += remaining
        return rejected

    def _in_window_candidates(
        self,
        ctx: MatchContext,
        events: Sequence[tuple[str, Event]],
    ) -> Sequence[tuple[str, Event]]:
        """``events`` restricted to the search window, memoized per batch (#742/#747).

        The window depends only on the candidate set and the batch's
        target_date/timezone, never on the stream, so every stream in a batch
        gets the same answer. Memoizing it removes a full pass per stream — and
        it is what gives the token index a candidate sequence with a STABLE
        identity to key on, which is the difference between building the index
        once per batch and once per stream.

        Only the shared tuple from ``_prefetched_candidates`` is memoized. A
        per-stream list (the single-league fallback) has no stable identity, so
        it is filtered inline exactly as before.
        """
        if not isinstance(events, tuple):
            return [pair for pair in events if ctx.is_event_in_search_window(pair[1])]

        key = (id(events), ctx.target_date, ctx.user_tz)
        cached = self._in_window_memo.get(key)
        if cached is None:
            cached = tuple(pair for pair in events if ctx.is_event_in_search_window(pair[1]))
            self._in_window_memo[key] = cached
        return cached

    def _narrow_candidates(
        self,
        ctx: MatchContext,
        events: Sequence[tuple[str, Event]],
    ) -> Sequence[tuple[str, Event]]:
        """Shrink the candidate list to events sharing a word with the stream (#747).

        Returns ``events`` unchanged whenever the index cannot speak, so this is
        an optimization that can only remove candidates no scorer could have
        accepted — an event sharing no word with the stream cannot clear a
        ``token_set_ratio`` floor.

        Deliberately narrow in scope:

        * **On by default** — ``TEAMARR_TOKEN_INDEX=0`` opts out.
        * **TEAM_VS_TEAM only.** Tennis, racing and event-card streams match
          through their own routes, and the safety measurement behind this did
          not cover them; they keep the full scan.
        * **Only the shared candidate tuple.** ``_prefetched_candidates``
          returns one tuple per batch, so the index is built once and reused by
          every stream. A per-stream list (the single-league fallback path) is
          both unindexed and already small, so it is left alone — building an
          index for one stream would cost more than the scan it saves.
        * **No tokens, no opinion.** A stream that tokenizes to nothing keeps
          the full list rather than matching nothing.
        * **An aliased side also brings its canonical name's words.** A
          nickname alias shares no word with the event ("Kzoo" for Western
          Michigan), and when both sides are written that way the stream's
          own tokens select nothing, so the alias the scorer would have
          applied never got a candidate to apply it to. Adding tokens can
          only widen the shortlist.
        """
        if not _token_index_enabled():
            return events
        if ctx.classified.category != StreamCategory.TEAM_VS_TEAM:
            return events
        if not isinstance(events, tuple):
            return events

        tokens = tokenize(f"{ctx.team1 or ''} {ctx.team2 or ''}")
        tokens |= self._alias_tokens(ctx.team1) | self._alias_tokens(ctx.team2)
        if not tokens:
            return events

        index = self._token_index_memo.get(id(events))
        if index is None:
            index = CandidateTokenIndex(events)
            self._token_index_memo[id(events)] = index

        narrowed = index.narrow(tokens, events)
        return events if narrowed is None else narrowed

    def _alias_tokens(self, side: str | None) -> set[str]:
        """Words of every canonical name or code an alias gives this side, built-in or user."""
        if not side:
            return set()
        key = normalize_text(side)
        names = [canonical for canonical, _league in self._reverse_aliases.get(key, [])]
        builtin = _NORMALIZED_TEAM_ALIASES.get(key)
        if builtin:
            names.append(builtin)
        country = self._country_resolver.resolve(side)
        if country:
            names.append(country)
        else:
            for tok in tokenize(side):
                resolved_tok = self._country_resolver.resolve(tok)
                if resolved_tok:
                    names.append(resolved_tok)
        found: set[str] = set()
        for name in names:
            found |= tokenize(name)
        for tok in tokenize(side):
            alt = ALTERNATE_TEAM_CODES.get(tok)
            if alt and alt not in ABBREVIATION_STOPWORDS:
                found.add(alt)
        for code in _code_cased_tokens(side):
            if 2 <= len(code) <= 5 and code.isalpha() and code not in ABBREVIATION_STOPWORDS:
                found.add(code)
        return found

    def _match_against_candidates(
        self,
        ctx: MatchContext,
        events: Sequence[tuple[str, Event]],
    ) -> MatchOutcome:
        """Score a stream against ``(league, event)`` candidates and pick the best.

        The ONE candidate loop (#660). Both the single-league and multi-league
        entry points delegate here, so a gate or fallback added to matching
        lands on every source type at once. It used to be two ~250-line
        copies that were 89% identical and had already drifted: the #627
        league-hint hatch below was added to the multi-league copy only, and
        the single-league copy — the one an "NCAAF only" source uses — kept
        vetoing (#650). ``TestPathParity`` in ``tests/matching/test_fixture_gate.py``
        pins the two entry points to the same verdict.

        Uses whole-name token_set_ratio matching with the following strategy:
        1. Try alias match first (100% confidence for known abbreviations)
        2. Fall back to token_set_ratio between extracted teams and event name
        3. If no match, strip parentheticals from raw names and retry
           (handles noise like "(Baseball)", "(Available outside Ottawa Region)"
           without breaking legitimate disambiguators like "Miami (OH)")
        4. Rank by: score > time proximity > date proximity
        """
        # Strip provider junk from both sides before anything reads them (#799).
        # Here, in the one loop, rather than at the entry points: #660 is the
        # standing lesson that a step added to a wrapper lands on one path.
        # ...and before even that, let the index learn from the schedule in
        # hand (#912): refinement and the fixture gate both read it.
        self._teach_candidates(events)
        self._refine_sides(ctx)

        team1_normalized = normalize_for_matching(ctx.team1) if ctx.team1 else None
        team2_normalized = normalize_for_matching(ctx.team2) if ctx.team2 else None

        if not team1_normalized and not team2_normalized:
            return MatchOutcome.failed(
                FailedReason.TEAMS_NOT_PARSED,
                stream_name=ctx.stream_name,
                stream_id=ctx.stream_id,
                detail="No team names extracted",
            )

        # Pre-compute parenthetical-stripped versions from RAW names for fallback.
        # normalize_for_matching strips parens as punctuation, so we must strip
        # from the raw names first, then normalize — otherwise the fallback
        # can never detect that parentheticals were removed.
        fallback_t1, fallback_t2, has_stripped_fallback = self._prepare_stripped_fallback(
            ctx.team1, ctx.team2, team1_normalized, team2_normalized
        )
        pipe_t1, pipe_t2, has_pipe_fallback = self._prepare_pipe_fallback(
            ctx.team1, ctx.team2, team1_normalized, team2_normalized
        )
        # Which tokens the stream writes as provider codes (#799): computed from
        # the raw sides once, honoured by every abbreviation check below.
        code_tokens = (_code_cased_tokens(ctx.team1), _code_cased_tokens(ctx.team2))

        # Check if we have date validation from the stream
        has_date_validation = ctx.classified.normalized.extracted_date is not None
        # "@" / "at" states who is away and who is home; "vs" does not (#1264).
        states_venue = (ctx.classified.separator_found or "").strip().lower() in {"@", "at"}

        best_match: Event | None = None
        best_league: str | None = None
        best_method: MatchMethod = MatchMethod.FUZZY
        best_confidence: float = 0.0
        best_is_future: bool = False  # Whether best match is today or future
        best_date_distance: int = 999  # Absolute days from target_date
        best_time_distance: int = 999999  # Seconds from stream time (for doubleheaders)
        best_anchor_dist: int = 999999999  # Seconds from EPG anchor (bead t5e)
        best_stream_date_dist: int = 999  # Days from the stream's declared date (#474)
        best_exact_sides: int = -1  # Stream sides that equal a team name outright (#799)
        best_away_home_orientation = False
        date_rejected = 0  # Candidates gated by a trusted stream date (#474)
        fixture_rejected = 0  # Candidates in a league these teams never meet in
        # Candidates skipped before scoring (window / EPG anchor / sport hint),
        # and the ones that actually reached the scorer (#662). The near-miss
        # summary reads the latter: reporting 100/100 for an event the loop
        # never scored sent triage after the fixture gate for a window miss.
        gated_rejected = 0
        scored: list[Event] = []
        # The age groups the stream names (#1313), read from the whole name:
        # refinement has already stripped "U19" from the sides as a digit
        # token, which is how a youth side came to score as the senior club.
        stream_age_groups = _age_groups(ctx.stream_name)

        # Which leagues could these two sides actually play each other in (epic
        # goax)? Resolved once per stream, not per candidate — it depends only on
        # the stream's own names. None = identity resolution had nothing to say.
        # A multi-league source offers candidates from every league it covers,
        # so a shared city has many more wrong events to land on there.
        fixture_leagues = self._fixture_leagues(ctx)

        league_hint = ctx.classified.league_hint
        hinted_leagues = {league_hint} if isinstance(league_hint, str) else set(league_hint or [])

        # Validate events are within the search window (lifecycle handles
        # exclusions). Hoisted out of the loop below (#742): the window depends
        # only on ctx.target_date and the event, so re-deciding it for every
        # STREAM in the group re-answered the same question 772k times in a
        # profiled run — and rejected nothing, because the prefetch is bounded
        # by the same MATCH_WINDOW_DAYS this gate tests. It stays as a real
        # gate rather than being deleted: candidates also arrive from
        # shared_events, filled by other groups whose target_date may differ.
        in_window = self._in_window_candidates(ctx, events)
        gated_rejected += len(events) - len(in_window)

        # Token narrowing (#747) runs AFTER the window gate on purpose, so
        # gated_rejected keeps counting exactly what it always did and the
        # failure taxonomy below reads the same with the flag on or off.
        candidates = self._narrow_candidates(ctx, in_window)
        narrowed_away = len(in_window) - len(candidates)

        # Narrowing removed candidates the loop would have counted, and the
        # fixture gate is the one whose count the user sees: a stream naming two
        # real teams that never meet reports FIXTURE_NOT_IN_LEAGUE rather than a
        # generic "no event found" — the difference between a useful answer and
        # sending someone hunting for a scheduling gap that isn't there (epic
        # goax). Restore it without re-walking candidates: _fixture_vetoes reads
        # nothing but the LEAGUE, so per-league counts answer it in O(leagues).
        #
        # This mirrors the loop's own gate exactly, league-hint hatch (#627)
        # included — dropping the hatch flipped one measured stream from
        # NO_EVENT_FOUND to FIXTURE_NOT_IN_LEAGUE. It remains an approximation
        # in one direction only: a narrowed-away candidate that the anchor or
        # sport-hint gate would have rejected before the fixture gate is counted
        # here as a fixture rejection. Those fire on EPG-anchored matches and on
        # sport-hinted streams without a league hint, and across the measured
        # corpus every stream now reports the reason the full scan reports.
        # A stream that names its sport outranks a veto resting on partial
        # readings (#1408). "Ice Hockey (M) N. Michigan at Wisconsin" resolves
        # "N. Michigan" to football only, because ESPN spells the school
        # "Northern Michigan" in hockey, and that incomplete answer vetoed the
        # real game. The stream itself says hockey, which is stronger evidence
        # than an incomplete index, on the same ground as the league-hint
        # hatch (#627). Exact readings keep their veto: "Tampa Bay Lightning"
        # is a full name, and no hint makes it a baseball team.
        sport_opened = self._sport_opened_leagues(ctx, fixture_leagues, in_window)

        if narrowed_away and fixture_leagues is not None:
            fixture_rejected += self._fixture_rejected_outside(
                in_window, candidates, fixture_leagues, hinted_leagues | sport_opened
            )

        for league, event in candidates:
            anchor_dist = 0
            if ctx.anchor_dt is not None:
                anchor_dist = _eligible_anchor_distance_seconds(
                    event, ctx.anchor_dt, ctx.anchor_end_dt
                )
                if anchor_dist is None:
                    gated_rejected += 1
                    continue

            event_date = _local_date(event.start_time, ctx.user_tz)

            # Date validation from the stream (#474). A trusted date (built-in
            # extraction, declared component groups, or a learned per-source
            # format) gates candidates with ±1 day of tolerance for provider
            # timezone day-boundaries. An untrusted date (blind per-string
            # format guess) never rejects — it ranks candidates instead, so a
            # misread date can no longer zero out the whole group.
            stream_date_dist = 0
            if ctx.classified.normalized.extracted_date:
                # The date in the stream name is in the provider's timezone.
                # A multi-day event (a Test, a race weekend) is on time on any
                # of its days, so the distance is to the nearest session (#944).
                compare_tz = ctx.stream_tz or ctx.user_tz
                event_days = [_local_date(event.start_time, compare_tz)] + [
                    _local_date(s.start_time, compare_tz) for s in (event.sessions or [])
                ]
                stream_date_dist = min(
                    abs((ctx.classified.normalized.extracted_date - d).days) for d in event_days
                )

            # Check for sport mismatch from stream (if detected)
            # Skip when league hint is present - league is more specific and avoids
            # sport naming inconsistencies (e.g., "Football" vs "soccer")
            if ctx.classified.sport_hint and not ctx.classified.league_hint:
                if not _sport_hint_matches(ctx.classified.sport_hint, event.sport):
                    gated_rejected += 1
                    continue

            # Age-group gate (#1313). A stream that names an age group is a
            # youth game; an event that names none is the senior side of the
            # same club or nickname. "Canadiens U10 vs Knights U10" is not
            # Canadiens at Golden Knights, and "Arsenal U19 vs Dortmund U19"
            # (UEFA Youth League, played the same day) is not the Champions
            # League tie. Veto-only: a stream naming no age group is never
            # gated, so a feed that drops the marker still reaches its game.
            if stream_age_groups and not (stream_age_groups & _event_age_groups(league, event)):
                gated_rejected += 1
                continue

            # Fixture gate (epic goax). Both stream sides name real teams, and
            # this event's league is not one where they could meet — so no score
            # against it can be meaningful. This is what stops an NHL stream from
            # riding a shared city into an MLB channel: "Tampa Bay Lightning" vs
            # "Tampa Bay Rays" scores 78 on text alone, but the Lightning play in
            # exactly one league and it is not this one.
            #
            # An explicit league hint already narrowed this stream to the
            # candidate's league (#627). It is stronger evidence than an
            # incomplete cross-league identity index; unhinted streams retain
            # the gate. The multi-league caller has already narrowed the search
            # to the hinted leagues, so there the hatch simply disables the gate
            # for hinted streams; in the single-league path it fires only when
            # the hint names the configured league — the honest guard (#660).
            if (
                self._fixture_vetoes(fixture_leagues, event.league)
                and event.league not in hinted_leagues
                and event.league not in sport_opened
            ):
                fixture_rejected += 1
                continue

            scored.append(event)

            # Try alias match first (100% confidence)
            match_result = self._check_alias_match(team1_normalized, team2_normalized, event)

            # Fall back to whole-name matching using extracted teams
            if not match_result:
                match_result = self._match_teams_to_event(
                    team1_normalized, team2_normalized, event, has_date_validation, code_tokens
                )

            # Fallback: retry with parentheticals stripped from raw names
            # Handles noise like "(Baseball)", "(03.10 /4PM PT)" without
            # breaking legitimate disambiguators like "Miami (OH)" (tried above)
            if not match_result and has_stripped_fallback:
                match_result = self._match_teams_to_event(
                    fallback_t1, fallback_t2, event, has_date_validation, code_tokens
                )

            # Fallback: retry with pipe metadata trimmed (#652). Last tier, so
            # a name that matches intact never reaches it.
            if not match_result and has_pipe_fallback:
                match_result = self._match_teams_to_event(
                    pipe_t1, pipe_t2, event, has_date_validation, code_tokens
                )

            # Trusted-date gate (#474), applied AFTER team scoring (#480):
            # only candidates whose teams actually matched count as date
            # rejections, so DATE_MISMATCH is reported only when the date is
            # what killed an otherwise-good match — not whenever unrelated
            # games elsewhere in the window were skipped.
            if (
                match_result
                and stream_date_dist > 1
                and ctx.classified.normalized.extracted_date_trusted
            ):
                date_rejected += 1
                continue

            # Stated-time gate (#956). The one-day slack above exists because a
            # date alone cannot say which side of midnight a game falls on. A
            # stream that states its start to the minute, in a timezone we
            # know, can: a gap of most of a day is another game — yesterday's
            # leg of a series, a leftover listing, or the same schools in a
            # different sport the next afternoon.
            if (
                match_result
                and ctx.stream_tz is not None
                and ctx.classified.normalized.extracted_date_trusted
                and _stated_start_gap_hours(ctx, event) > STATED_TIME_GATE_HOURS
            ):
                date_rejected += 1
                continue

            if match_result:
                method, score = match_result
                away_home_orientation = self._has_away_home_orientation(ctx, event)

                # Calculate date metrics for comparison
                days_from_target = (event_date - ctx.target_date).days
                is_future = days_from_target >= 0  # Today or future
                abs_distance = abs(days_from_target)

                # Calculate time proximity for doubleheader disambiguation
                # Use stream_tz if available - the time in stream name is in provider's timezone
                time_distance = 999999
                if ctx.classified.normalized.extracted_time:
                    time_tz = ctx.stream_tz or ctx.user_tz
                    ref_date = event.start_time.astimezone(time_tz).date()
                    stream_dt = datetime.combine(
                        ref_date, ctx.classified.normalized.extracted_time, tzinfo=time_tz
                    )
                    time_distance = abs(
                        int((event.start_time.astimezone(time_tz) - stream_dt).total_seconds())
                    )

                # Ranking: score > time proximity > future over past > date proximity.
                # For EPG anchored matches, nearest to the program instant wins
                # outright (the encore/series guard already gated the candidates).
                exact_sides = _exact_sides(team1_normalized, team2_normalized, event)

                is_better = False
                if score > best_confidence:
                    is_better = True
                elif score == best_confidence:
                    if exact_sides != best_exact_sides:
                        # The stream names this event's teams outright and the
                        # other's only as part of a longer name ("Indiana" is
                        # the Hoosiers, not Indiana State) — #799. Same-team
                        # fixtures tie here and fall through to the date and
                        # time rules below, unchanged.
                        is_better = exact_sides > best_exact_sides
                    elif stream_date_dist != best_stream_date_dist:
                        # Agreement with the stream's declared date is the
                        # strongest equal-score disambiguator (#474)
                        is_better = stream_date_dist < best_stream_date_dist
                    elif ctx.anchor_dt is not None:
                        if anchor_dist != best_anchor_dist:
                            is_better = anchor_dist < best_anchor_dist
                        else:
                            is_better = away_home_orientation and not best_away_home_orientation
                    elif (
                        not has_date_validation
                        and ctx.classified.normalized.extracted_time is not None
                        and (time_distance <= DATELESS_TIME_TOLERANCE_SECONDS)
                        == (best_time_distance <= DATELESS_TIME_TOLERANCE_SECONDS)
                    ):
                        # The stream states a time and no date, and the time
                        # does not tell these two fixtures apart (#1264): both
                        # start near it on their own day (tonight's 7:10 game
                        # and the 7:05 one three weeks ago), or neither does —
                        # the time is written in a zone we are not reading it
                        # in ("Orlando Magic @ Boston Celtics | 17/11 00:15" is
                        # UK time, 15 h and 19 h from the two meetings). Only
                        # then does the day decide: future over past, then the
                        # nearer day, then the closer time (a same-day
                        # doubleheader). A stream that states the venue ("A @
                        # B", "A at B") is first held to the meeting played
                        # that way round — the return leg is another game. A
                        # "vs" order is a provider convention we only guess
                        # at, so there it stays the last tie-break. When
                        # exactly one start is near the stated time, the rules
                        # below stand and the time ranks first: a stream still
                        # listed after its game stays on that game, not the
                        # team's next fixture.
                        cand_key = (
                            states_venue and away_home_orientation,
                            is_future,
                            -abs_distance,
                            -time_distance,
                            away_home_orientation,
                        )
                        best_key = (
                            states_venue and best_away_home_orientation,
                            best_is_future,
                            -best_date_distance,
                            -best_time_distance,
                            best_away_home_orientation,
                        )
                        is_better = cand_key > best_key
                    elif time_distance < best_time_distance:
                        # Closer to stream time wins (doubleheader case)
                        is_better = True
                    elif time_distance == best_time_distance:
                        if is_future and not best_is_future:
                            # Future beats past
                            is_better = True
                        elif is_future == best_is_future and abs_distance < best_date_distance:
                            # Same future/past status, prefer closer
                            is_better = True
                        elif is_future == best_is_future and abs_distance == best_date_distance:
                            is_better = away_home_orientation and not best_away_home_orientation

                if is_better:
                    best_match = event
                    best_league = league
                    best_method = method
                    best_confidence = score
                    best_is_future = is_future
                    best_date_distance = abs_distance
                    best_anchor_dist = anchor_dist
                    best_time_distance = time_distance
                    best_stream_date_dist = stream_date_dist
                    best_exact_sides = exact_sides
                    best_away_home_orientation = away_home_orientation

        if best_match and best_league:
            logger.debug(
                "[MATCHED] stream_id=%d method=%s event=%s league=%s confidence=%.0f%%",
                ctx.stream_id,
                best_method.value,
                best_match.id,
                best_league,
                best_confidence,
            )
            return MatchOutcome.matched(
                best_method,
                best_match,
                detected_league=best_league,
                confidence=best_confidence / 100.0,
                stream_name=ctx.stream_name,
                stream_id=ctx.stream_id,
                parsed_team1=ctx.team1,
                parsed_team2=ctx.team2,
            )

        # No match found
        stream_date = ctx.classified.normalized.extracted_date
        stream_date_trusted = ctx.classified.normalized.extracted_date_trusted
        beyond_note: str | None = None
        if team1_normalized and not team2_normalized:
            reason = FailedReason.TEAM2_NOT_FOUND
        elif team2_normalized and not team1_normalized:
            reason = FailedReason.TEAM1_NOT_FOUND
        elif date_rejected:
            # Candidates existed but every one was gated by the stream's
            # date — say so instead of a generic "no event found" (#474).
            # Deliberately ahead of EVENT_BEYOND_WINDOW: a gated candidate
            # was actually compared against the stream's date, which is the
            # more specific verdict.
            reason = FailedReason.DATE_MISMATCH
        elif (
            stream_date is not None
            and stream_date_trusted
            and (stream_date - ctx.target_date).days > self._days_ahead
        ):
            # The stream names its own date and it sits beyond the fetch
            # window (#791): no candidate for it can exist in the pool, and
            # NO_EVENT_FOUND would point triage at an unrelated near-miss.
            # The stream will match as the event enters the window.
            reason = FailedReason.EVENT_BEYOND_WINDOW
            beyond_note = (
                f"stream date {stream_date.isoformat()} is beyond "
                f"the +{self._days_ahead}d match window"
            )
        elif fixture_rejected:
            # The stream names two real teams and this league is not where they
            # meet (epic goax). "No event found" would send the user hunting for
            # a scheduling gap that isn't there. Refine further when the sides
            # DO share leagues but none of them are subscribed (#791): the
            # fixture can exist, its events just never get fetched.
            if (
                fixture_leagues
                and self._include_leagues is not None
                and fixture_leagues.isdisjoint(self._include_leagues)
            ):
                reason = FailedReason.FIXTURE_LEAGUE_NOT_SUBSCRIBED
            else:
                reason = FailedReason.FIXTURE_NOT_IN_LEAGUE
        elif gated_rejected and not scored and not narrowed_away:
            # Every candidate was skipped before scoring — nothing was ever
            # compared, so "no event found" would be a claim about scores that
            # never happened (#662).
            #
            # Token-narrowed candidates (#747) are excluded from this branch:
            # they were not "skipped before scoring" in the sense this reason
            # means. Sharing no word with the stream IS a comparison — it proves
            # the candidate could not clear the floor — so the honest answer
            # stays NO_EVENT_FOUND, which is what the same stream reports with
            # the flag off.
            reason = FailedReason.CANDIDATES_GATED
        else:
            reason = FailedReason.NO_EVENT_FOUND

        logger.debug(
            "[FAILED] stream_id=%d reason=%s teams=%s/%s",
            ctx.stream_id,
            reason.value,
            ctx.team1,
            ctx.team2,
        )
        near_miss = self._near_miss_summary(
            ctx,
            scored,
            team1_normalized,
            team2_normalized,
            date_rejected,
        )
        if gated_rejected:
            near_miss = f"{near_miss}; gated={gated_rejected}"
        if beyond_note is not None:
            near_miss = f"{near_miss}; {beyond_note}"
        elif reason is FailedReason.FIXTURE_LEAGUE_NOT_SUBSCRIBED:
            wanted = ", ".join(sorted(fixture_leagues or set()))
            near_miss = f"{near_miss}; fixture needs unsubscribed league(s): {wanted}"
        logger.debug("[NEAR_MISS] stream_id=%d %s", ctx.stream_id, near_miss)
        return MatchOutcome.failed(
            reason,
            stream_name=ctx.stream_name,
            stream_id=ctx.stream_id,
            detail=near_miss,
            parsed_team1=ctx.team1,
            parsed_team2=ctx.team2,
        )

    def _near_miss_summary(
        self,
        ctx: MatchContext,
        candidates: list[Event],
        team1_norm: str | None,
        team2_norm: str | None,
        date_rejected: int,
    ) -> str:
        """Why the closest candidate lost, as one line (#480, persisted by #661).

        A bare "reason=no_event_found" hides everything a bug report needs:
        which candidate came closest, the per-side scores vs the threshold,
        and whether aliases resolved. This reports the single best-scoring
        candidate, enough to diagnose misses like 'D-backs' scoring 50 against
        the Diamondbacks.

        Returned rather than logged (#661). It used to go only to a DEBUG log,
        where two things destroyed it: installs that raise LOG_LEVEL never
        computed it at all, and the support bundle caps log tails at 256KB, so
        78 of 11,279 failures kept their line. Meanwhile the structured record
        the bundle ships complete had an empty `detail` column. The caller now
        puts this on the MatchOutcome, so the evidence travels with the failure.

        Cost: bounded at 300 candidates, and only ever runs on the failure
        path. The per-side scores come from the same memoized kernel the match
        loop just used, so the pairs are overwhelmingly cache hits.
        """

        def side(stream_norm: str | None, team) -> float:
            if not stream_norm:
                return 0.0
            if _is_short_code(stream_norm):
                return 100.0 if _abbrev_equals(stream_norm, team.abbreviation) else 0.0
            return _best_name_score(stream_norm, team)

        best: tuple[float, float, float, Event] | None = None
        for event in candidates[:300]:
            o1 = min(side(team1_norm, event.home_team), side(team2_norm, event.away_team))
            o2 = min(side(team1_norm, event.away_team), side(team2_norm, event.home_team))
            pair = max(
                (o1, side(team1_norm, event.home_team), side(team2_norm, event.away_team)),
                (o2, side(team1_norm, event.away_team), side(team2_norm, event.home_team)),
            )
            if best is None or pair[0] > best[0]:
                best = (pair[0], pair[1], pair[2], event)

        if best is None:
            return f"no candidates in window; date_gated={date_rejected}"

        _, s1, s2, event = best
        # Resolve against the candidate's league — user aliases are
        # league-scoped, so league=None under-reports ("alias2=none" for an
        # alias that WOULD fire in the real path).
        alias1 = self._resolve_alias(team1_norm, event.league) if team1_norm else None
        alias2 = self._resolve_alias(team2_norm, event.league) if team2_norm else None
        summary = (
            f"best='{event.home_team.name} vs {event.away_team.name}' "
            f"({event.league} {event.start_time.date()}) "
            f"scores {ctx.team1}={s1:.0f} / {ctx.team2}={s2:.0f} "
            f"(need {BOTH_TEAMS_THRESHOLD:.0f}) "
            f"alias1={alias1 or 'none'} alias2={alias2 or 'none'} "
            f"date_gated={date_rejected}"
        )
        return summary[:NEAR_MISS_DETAIL_MAX]

    def _check_abbreviation_match(
        self,
        team1: str | None,
        team2: str | None,
        event: Event,
        code_tokens: tuple[frozenset[str], frozenset[str]] | None = None,
    ) -> tuple[MatchMethod, float] | None:
        """Check if stream teams exactly match event team abbreviations as tokens.

        Handles tournament-style streams where team codes appear as tokens:
        "SWE" matches abbreviation "SWE", "ITA (M Group B)" contains token "ita"
        matching "ITA".

        With BOTH teams extracted, 2-letter abbreviations are allowed (#472):
        requiring the two stream teams to hit DIFFERENT event abbreviations
        makes noise hits vanishingly unlikely, and MLB's official codes (SF,
        SD, KC, TB) are 2 letters — the old >=3 guard made those teams
        unmatchable by code. Single-team streams keep the >=3 guard (a lone
        2-letter token really is noise-prone). Well-known alternate codes
        (AZ for ARI, Baseball-Reference forms) resolve via
        ALTERNATE_TEAM_CODES.
        """
        home_abbr = (
            normalize_text(event.home_team.abbreviation) if event.home_team.abbreviation else ""
        )
        away_abbr = (
            normalize_text(event.away_team.abbreviation) if event.away_team.abbreviation else ""
        )

        if not home_abbr or not away_abbr or len(home_abbr) < 2 or len(away_abbr) < 2:
            return None

        t1_tokens = _code_tokens(team1) if team1 else frozenset()
        t2_tokens = _code_tokens(team2) if team2 else frozenset()
        # Only tokens the stream writes as codes may hit by code (#799): "Day 1"
        # never reaches DAY, "CCSU AT TOLEDO" still reaches CCSU. Callers that
        # pass no code set (tests, older paths) keep the case-blind behaviour.
        if code_tokens is not None:
            t1_tokens = t1_tokens & code_tokens[0]
            t2_tokens = t2_tokens & code_tokens[1]

        # Both teams must match different event teams
        if team1 and team2:

            def _valid_abbr_hit(abbr: str, tokens: frozenset[str]) -> bool:
                if not abbr:
                    return False
                if abbr in ABBREVIATION_STOPWORDS and len(tokens) > 1:
                    return False
                return abbr in tokens

            opt1 = _valid_abbr_hit(home_abbr, t1_tokens) and _valid_abbr_hit(away_abbr, t2_tokens)
            opt2 = _valid_abbr_hit(away_abbr, t1_tokens) and _valid_abbr_hit(home_abbr, t2_tokens)
            if opt1 or opt2:
                return (MatchMethod.FUZZY, 100.0)
        elif len(home_abbr) >= 3 and len(away_abbr) >= 3:
            if team1:
                if (home_abbr not in ABBREVIATION_STOPWORDS and home_abbr in t1_tokens) or (
                    away_abbr not in ABBREVIATION_STOPWORDS and away_abbr in t1_tokens
                ):
                    return (MatchMethod.FUZZY, 100.0)
            elif team2:
                if (home_abbr not in ABBREVIATION_STOPWORDS and home_abbr in t2_tokens) or (
                    away_abbr not in ABBREVIATION_STOPWORDS and away_abbr in t2_tokens
                ):
                    return (MatchMethod.FUZZY, 100.0)

        return None

    def _match_teams_to_event(
        self,
        team1: str | None,
        team2: str | None,
        event: Event,
        has_date_validation: bool = False,
        code_tokens: tuple[frozenset[str], frozenset[str]] | None = None,
    ) -> tuple[MatchMethod, float] | None:
        """Match extracted team names against event teams.

        When both teams are extracted, requires BOTH to match different event teams.
        This prevents "Marist vs Sacred Heart" from matching "Jessup vs Sacred Heart"
        just because one team name overlaps.

        Args:
            team1: First extracted team name (normalized)
            team2: Second extracted team name (normalized)
            event: Event to match against
            has_date_validation: True if stream has extracted date (lower threshold)

        Returns:
            Tuple of (method, confidence) if matched, None otherwise
        """
        # Try exact abbreviation token match (tournament/international streams)
        abbr_result = self._check_abbreviation_match(team1, team2, event, code_tokens)
        if abbr_result:
            return abbr_result

        # Try fuzzy matching with team names
        return self._score_teams_against_event(team1, team2, event, code_tokens)

    def _has_away_home_orientation(self, ctx: MatchContext, event: Event) -> bool:
        """Whether a stream's sides follow its configured venue convention.

        This is deliberately a ranking signal rather than a match requirement:
        providers commonly omit or reverse sides, but two simultaneous fixtures
        with the same teams need the declared convention to break an otherwise
        exact tie.
        """
        separator = (ctx.classified.separator_found or "").strip().lower()
        if not ctx.team1 or not ctx.team2:
            return False

        if separator in {"@", "at"}:
            first, second = event.away_team, event.home_team
        elif separator.startswith("vs"):
            home_first = matchup_home_first(event.sport, get_matchup_order(event.league))
            first, second = (
                (event.home_team, event.away_team)
                if home_first
                else (event.away_team, event.home_team)
            )
        else:
            return False

        def _side_matches(team_name: str, event_team) -> bool:
            canonical = self._resolve_alias(team_name, event.league)
            candidate = normalize_for_matching(canonical or team_name)
            return (
                _abbrev_equals(candidate, event_team.abbreviation)
                or _best_name_score(candidate, event_team) >= BOTH_TEAMS_THRESHOLD
            )

        return _side_matches(ctx.team1, first) and _side_matches(ctx.team2, second)

    @staticmethod
    def _strip_parentheticals(name: str) -> str:
        """Strip parenthetical content from team name.

        Used as fallback when matching fails with parentheticals intact.
        Example: "Ottawa (Available outside region)" → "Ottawa"
                 "Texas State (Baseball) (03.10 /4PM PT)" → "Texas State"
        """
        return re.sub(r"\s*\([^)]*\)", "", name).strip()

    def _prepare_stripped_fallback(
        self,
        raw_team1: str | None,
        raw_team2: str | None,
        norm_team1: str | None,
        norm_team2: str | None,
    ) -> tuple[str | None, str | None, bool]:
        """Pre-compute parenthetical-stripped team names for fallback matching.

        Strips parentheticals from the RAW (pre-normalization) team names, then
        normalizes the result. This is necessary because normalize_for_matching()
        removes parentheses as punctuation, flattening "(Baseball)" into extra
        tokens rather than removing the content entirely.

        Returns:
            Tuple of (stripped_t1, stripped_t2, has_fallback) where has_fallback
            is True if the stripped versions differ from the originals.
        """
        fallback_t1 = norm_team1
        fallback_t2 = norm_team2

        if raw_team1 and "(" in raw_team1:
            stripped = self._strip_parentheticals(raw_team1)
            if stripped:
                fallback_t1 = normalize_for_matching(stripped)

        if raw_team2 and "(" in raw_team2:
            stripped = self._strip_parentheticals(raw_team2)
            if stripped:
                fallback_t2 = normalize_for_matching(stripped)

        has_fallback = fallback_t1 != norm_team1 or fallback_t2 != norm_team2
        return fallback_t1, fallback_t2, has_fallback

    @staticmethod
    def _leading_pipe_segment(name: str) -> str:
        """The text before the first "|", if it is substantial enough to be a team.

        Minimum 3 chars: a pipe head this short is a channel tag, not a team.
        (extract_teams_from_separator also admits two-letter alphabetic codes
        like "TB" since #821, but a pipe head is not a separator side.)
        """
        head = name.split("|")[0].strip()
        return head if len(head) >= 3 else name

    def _prepare_pipe_fallback(
        self,
        raw_team1: str | None,
        raw_team2: str | None,
        norm_team1: str | None,
        norm_team2: str | None,
    ) -> tuple[str | None, str | None, bool]:
        """Pre-compute pipe-trimmed team names for fallback matching (#652).

        `_clean_team_name` deliberately keeps pipe content, on the stated
        expectation that "the matcher will try both sides of the pipe and pick
        the one that matches". No such code existed: this method is it. The
        counter-claim that token_set_ratio handles pipes "naturally" is false —
        the extra tokens are scored against the team, and they cost more than
        the threshold allows:

            "WAGNER | 8.29 | NEC FRONT ROW"  vs "Wagner Seahawks"  = 57.1
            "WAGNER"                         vs "Wagner Seahawks"  = 100.0

        with BOTH_TEAMS_THRESHOLD at 60. Streams that do match this shape today
        do so by luck — "UNLV | 8.29 | FOX" survives only via the abbreviation
        path, and "VIRGINIA | 8.29 | ESPN" clears the floor by 1.5 points.

        Split from the RAW names for the same reason the parenthetical fallback
        does: normalize_for_matching drops "|" as punctuation, so the boundary
        is already gone by the time we hold the normalized form.

        Only the LEADING segment is taken. By this point the classifier has
        already moved any prefix noise (league hint, sport, provider, bare
        datetime) to the back, so what remains before the first pipe is the
        team and what follows is date/time/channel metadata. Trying every
        segment instead would let a venue or network name score as a team.
        """
        fallback_t1 = norm_team1
        fallback_t2 = norm_team2

        if raw_team1 and "|" in raw_team1:
            fallback_t1 = normalize_for_matching(self._leading_pipe_segment(raw_team1))

        if raw_team2 and "|" in raw_team2:
            fallback_t2 = normalize_for_matching(self._leading_pipe_segment(raw_team2))

        has_fallback = fallback_t1 != norm_team1 or fallback_t2 != norm_team2
        return fallback_t1, fallback_t2, has_fallback

    def _score_teams_against_event(
        self,
        team1: str | None,
        team2: str | None,
        event: Event,
        code_tokens: tuple[frozenset[str], frozenset[str]] | None = None,
    ) -> tuple[MatchMethod, float] | None:
        """Score team names against event teams.

        When both teams are extracted, requires BOTH to match different event teams.

        Args:
            team1: First extracted team name
            team2: Second extracted team name
            event: Event to match against

        Returns:
            Tuple of (method, confidence) if matched, None otherwise
        """

        # Pipe-separated content is NOT handled here (#652). This function
        # scores whatever it is given; token_set_ratio charges for the extra
        # tokens rather than ignoring them ("WAGNER | 8.29 | NEC FRONT ROW"
        # scores 57.1 against "Wagner Seahawks", under the 60 floor), so a
        # short tail like "| Golden 1 Center" survives only by luck. The
        # trimming lives in _prepare_pipe_fallback, tried as the last tier of
        # the candidate loop so an intact name never reaches it.

        if team1 and team2:
            # BOTH teams extracted - require both to match different event teams
            t1_norm = normalize_text(team1)
            t2_norm = normalize_text(team2)

            # Score each stream team against each event team. Short codes
            # score by abbreviation equality ONLY (#472): token_set_ratio
            # gives a spurious 100 when a code is a literal word of an
            # unrelated name ("SEA" in "Portland Sea Dogs") and useless
            # scores for real abbreviations ("SF" vs the Giants = 9).
            coded = (code_tokens[0] | code_tokens[1]) if code_tokens else frozenset()

            def _side_score(stream_norm: str, event_team) -> float:
                # Per-side alias resolution (#480 round 2): an alias is a
                # statement about ONE team, so its canonical name scores
                # this side directly — a single-sided alias must be able to
                # carry its side while the opponent matches by fuzz/abbrev.
                # (_check_alias_match's both-sides path remains as the fast
                # path when every side is aliased.)
                alias_score = 0.0
                canonical = self._resolve_alias(stream_norm, event.league) or self._linked_name(
                    stream_norm, event.league
                )
                if canonical:
                    alias_score = _best_name_score(canonical, event_team)
                if _is_short_code(stream_norm):
                    base = 100.0 if _abbrev_equals(stream_norm, event_team.abbreviation) else 0.0
                else:
                    base = _best_name_score(stream_norm, event_team)
                    # A whole side written as a code longer than the short-code
                    # cap ("CCSU", "UAPB") scores by abbreviation equality too
                    # (#799) — additive, so a real 4-letter name ("Iowa",
                    # "Utah") keeps its name score when it is not a code.
                    if (
                        stream_norm in coded
                        and " " not in stream_norm
                        and _abbrev_equals(stream_norm, event_team.abbreviation)
                    ):
                        base = 100.0
                score = max(base, alias_score)
                if (
                    not canonical
                    and BOTH_TEAMS_THRESHOLD <= score < HIGH_CONFIDENCE_THRESHOLD
                    and not _has_shared_name_token(stream_norm, event_team)
                ):
                    return 0.0
                return score

            t1_vs_home = _side_score(t1_norm, event.home_team)
            t1_vs_away = _side_score(t1_norm, event.away_team)

            # Short-circuit: the final score can never exceed team1's best side.
            #
            #   best = max(min(t1h, t2a), min(t1a, t2h))  and  min(x, y) <= x
            #   =>   best <= max(t1h, t1a)
            #
            # so when team1 clears neither side, no value of t2 can rescue the
            # pair and the two remaining side scores are wasted. The result is
            # identical — this is the same inequality the min() already encodes,
            # just evaluated before paying for it. Most candidates in a run are
            # unrelated fixtures, so this is the common path: it halves the
            # per-pair scoring work, and with it the alias lookups, short-code
            # checks and fuzzy comparisons underneath (#742).
            if max(t1_vs_home, t1_vs_away) < BOTH_TEAMS_THRESHOLD:
                return None

            t2_vs_home = _side_score(t2_norm, event.home_team)
            t2_vs_away = _side_score(t2_norm, event.away_team)

            # Try both valid assignments (each stream team matches a different event team)
            # Option 1: team1 → home, team2 → away
            # Option 2: team1 → away, team2 → home
            # Use min() to require BOTH teams to have good matches
            option1_score = min(t1_vs_home, t2_vs_away)
            option2_score = min(t1_vs_away, t2_vs_home)

            best_score = max(option1_score, option2_score)

            # Use dedicated threshold for both-teams matching (lower because min() is strict)
            if best_score >= BOTH_TEAMS_THRESHOLD:
                return (MatchMethod.FUZZY, best_score)
            return None

        elif team1 or team2:
            # Only ONE team extracted - fall back to matching against full event name
            # Use stricter threshold since we have less confidence
            single_team = team1 or team2
            single_norm = normalize_text(single_team)

            # Per-side alias resolution (#480 round 2): the canonical name
            # scores against the combined event name like any full name.
            canonical = self._resolve_alias(single_norm, event.league)
            if canonical:
                event_norm_full = normalize_text(
                    f"{event.home_team.name} vs {event.away_team.name}"
                )
                alias_score = fuzz.token_set_ratio(canonical, event_norm_full)
                if alias_score >= HIGH_CONFIDENCE_THRESHOLD:
                    return (MatchMethod.FUZZY, alias_score)

            # Short codes never fuzzy-match a combined event name (#472):
            # abbreviation equality is the only evidence they can offer, and
            # the single-team abbreviation path deliberately requires >=3
            # chars — a lone 2-letter token is noise.
            if _is_short_code(single_norm):
                if len(single_norm) >= 3 and (
                    _abbrev_equals(single_norm, event.home_team.abbreviation)
                    or _abbrev_equals(single_norm, event.away_team.abbreviation)
                ):
                    return (MatchMethod.FUZZY, 100.0)
                return None

            event_name = f"{event.home_team.name} vs {event.away_team.name}"
            event_norm = normalize_text(event_name)

            score = fuzz.token_set_ratio(single_norm, event_norm)

            # For single-team matches, always require high confidence
            if score >= HIGH_CONFIDENCE_THRESHOLD:
                return (MatchMethod.FUZZY, score)
            return None

        return None

    def _score_single_team_against_event(
        self,
        team_norm: str,
        event: "Event",
    ) -> tuple[float, str] | tuple[None, None]:
        """Score a single team name against an event's home and away teams.

        For TEAM_ONLY streams. Returns the best score and which side matched,
        but only when the team clearly matches ONE side and not the other.
        This guards against the (practically impossible) case where the same
        team name scores high on both sides of an event.

        Args:
            team_norm: Normalized candidate team name from the stream
            event: Event to match against

        Returns:
            (score, side) where side is "home" or "away", or (None, None)
        """
        if _is_short_code(team_norm):
            # Short codes match only by abbreviation equality (#472), and a
            # lone 2-letter token stays unmatchable (noise guard).
            if len(team_norm) < 3:
                return None, None
            home_score = 100.0 if _abbrev_equals(team_norm, event.home_team.abbreviation) else 0.0
            away_score = 100.0 if _abbrev_equals(team_norm, event.away_team.abbreviation) else 0.0
        else:
            home_score = _best_name_score(team_norm, event.home_team)
            away_score = _best_name_score(team_norm, event.away_team)

        # Per-side alias resolution (#480 round 2)
        canonical = self._resolve_alias(team_norm, event.league) or self._linked_name(
            team_norm, event.league
        )
        if canonical:
            home_score = max(home_score, _best_name_score(canonical, event.home_team))
            away_score = max(away_score, _best_name_score(canonical, event.away_team))

        home_matches = home_score >= HIGH_CONFIDENCE_THRESHOLD
        away_matches = away_score >= HIGH_CONFIDENCE_THRESHOLD

        # Require exactly one side to match (not both)
        if home_matches and not away_matches:
            return home_score, "home"
        if away_matches and not home_matches:
            return away_score, "away"

        return None, None

    def _resolve_alias(self, team_name: str, league: str | None) -> str | None:
        """Resolve a team name to its canonical form via alias lookup.

        Priority:
        1. User-defined aliases (database, league-specific) — a user's
           deliberate mapping outranks shipped defaults (#480)
        2. Built-in aliases (TEAM_ALIASES constant) - league-agnostic
        3. International country name auto-resolution (e.g. "brasil" → "Brazil")

        Args:
            team_name: The team name to look up
            league: The league code for user-defined alias lookup

        Returns:
            Canonical team name if alias found, None otherwise
        """
        # Memoized per (name, league): _side_score resolves both stream sides
        # against every candidate event's league, so the same lookup repeats
        # once per candidate over a pool of at most a few leagues.
        memo_key = (team_name, league)
        cached = self._alias_resolve_cache.get(memo_key, _UNRESOLVED)
        if not isinstance(cached, _Unresolved):
            return cached
        resolved = self._resolve_alias_uncached(team_name, league)
        self._alias_resolve_cache[memo_key] = resolved
        return resolved

    def _resolve_alias_uncached(self, team_name: str, league: str | None) -> str | None:
        """Alias resolution proper — see :meth:`_resolve_alias`."""
        normalized = normalize_text(team_name)

        # User-defined aliases first — deliberate user mappings outrank
        # shipped defaults (#480)
        if league and self._user_aliases:
            user_canonical = self._lookup_user_alias(normalized, league)
            if user_canonical:
                return user_canonical

        # Then built-in aliases (league-agnostic)
        canonical = _NORMALIZED_TEAM_ALIASES.get(normalized)
        if canonical:
            return canonical

        # Finally, try automatic country name resolution for national-team sports.
        # Memoized: the same stream team names are re-checked against every
        # candidate event, so resolve + log once per unique name, not per
        # candidate (the 147x [ALIAS] spam in #256). Self-maps (e.g. an English
        # name that resolves to itself) are not logged — they carry no signal.
        if team_name not in self._country_resolve_cache:
            country_canonical = self._country_resolver.resolve(team_name)
            self._country_resolve_cache[team_name] = country_canonical
            if country_canonical and country_canonical != _normalize_country(team_name):
                logger.debug(
                    "[ALIAS] Country name resolved: %r → %r",
                    team_name,
                    country_canonical,
                )
        return self._country_resolve_cache[team_name]

    def _check_alias_match(
        self,
        team1: str | None,
        team2: str | None,
        event: Event,
    ) -> tuple[MatchMethod, float] | None:
        """Check if extracted teams match via alias lookup.

        Aliases provide 100% confidence matches for known abbreviations:
        "Man U" → "Manchester United"

        Checks both built-in aliases (constants.py) and user-defined aliases
        (database). User-defined aliases are league-specific.

        Args:
            team1: First extracted team name (normalized)
            team2: Second extracted team name (normalized)
            event: Event to match against

        Returns:
            Tuple of (ALIAS, 100.0) if both teams match via alias, None otherwise
        """
        if not team1 and not team2:
            return None

        # Get event league for user-defined alias lookup
        event_league = event.league

        # Resolve aliases BEFORE building patterns. Aliases are rare, but this
        # runs once per (stream x candidate event) pair, so generating the two
        # pattern lists first meant allocating them for every pair whose stream
        # has no alias at all — the single largest wasted allocation in the
        # match loop. Both sides must resolve when both were extracted (the
        # return conditions below), so a half-resolved pair can bail just as
        # early as an unresolved one.
        canonical1 = self._resolve_alias(team1, event_league) if team1 else None
        canonical2 = self._resolve_alias(team2, event_league) if team2 else None

        if team1 and team2:
            if not (canonical1 and canonical2):
                return None
        elif not (canonical1 or canonical2):
            return None

        # Generate patterns for alias checking
        home_patterns = self._fuzzy.generate_team_patterns(event.home_team)
        away_patterns = self._fuzzy.generate_team_patterns(event.away_team)

        def _hits(canonical: str) -> bool:
            return any(canonical in tp.pattern for tp in home_patterns) or any(
                canonical in tp.pattern for tp in away_patterns
            )

        team1_match = bool(canonical1) and _hits(canonical1)
        team2_match = bool(canonical2) and _hits(canonical2)

        # Need both teams to match via alias (if both were extracted)
        if team1 and team2:
            if team1_match and team2_match:
                return (MatchMethod.ALIAS, 100.0)
        elif team1 and team1_match:
            return (MatchMethod.ALIAS, 100.0)
        elif team2 and team2_match:
            return (MatchMethod.ALIAS, 100.0)

        return None

    def _get_identity_index(self) -> TeamIdentityIndex | None:
        """The global team identity index, shared across matchers (#609).

        Absent without a db_factory, and absent (with a warning) if team_cache
        has not been seeded yet — a fresh install matches before its first cache
        refresh, and an empty index must not veto everything.

        Building one costs ~47ms — an unfiltered scan of team_cache (11k rows on
        a real install) plus normalising every surface form. A matcher is
        constructed per event group, so that was ~16s of a run spent rebuilding
        the same index. It is now memoized per process behind a TTL, the same
        shape as _cached_team_identity in services/sports_data.py and for the
        same reason: team identity is effectively static, and the TTL bounds how
        long a mid-run cache refresh stays invisible.

        The instance flag is kept so a matcher that has already resolved the
        index does not re-check the TTL on every candidate.
        """
        if self._identity_loaded:
            return self._identity_index
        self._identity_loaded = True

        if not self._db:
            return None

        index = _shared_identity_index(self._db)
        if index is None:
            return None

        self._identity_index = index
        return index

    def _teach_candidates(self, events: Sequence[tuple[str, Event]]) -> None:
        """Teach the identity index the teams of these candidates, once (#912).

        The shared candidate tuples are memoized per batch, so identity tells
        us a tuple was already taught and every stream after the first pays
        nothing. Per-stream lists (the single-league fallback fetch) are new
        objects each time and fall through to `learn_events`, which skips
        events it has seen.
        """
        if isinstance(events, tuple):
            if any(events is seen for seen in self._taught_candidates):
                return
            self._taught_candidates.append(events)
        self.learn_events(event for _, event in events)

    def learn_events(self, events: Iterable[Event]) -> None:
        """Enter the teams of real events into the identity index (#912).

        The fixture gate asks "which leagues do both sides play in?" of
        team_cache, and team_cache is a provider's team LIST — incomplete (new
        programs have games before they have a row) and renamed under us. The
        events being matched against are the better evidence, so each one's
        two teams are taught to the index under that event's league before
        the gate reads it. See `TeamIdentityIndex.learn` for the measurements.

        Called from the one candidate loop (#660) so every source type gets
        it, and once at batch start by StreamMatcher so the lesson lands
        before the negative cache is consulted for the batch's first stream.

        When a team is taught for the first time in this process, the cached
        failures that could NAME it are dropped (#757, scoped in #1153): they
        were reached without that team, and a cached failure short-circuits
        before the logic that would now pass it. Every reason, not just
        FIXTURE_NOT_IN_LEAGUE — side refinement (#799) reads the same index,
        so a taught surface also turns a NO_EVENT_FOUND into a match (3 of 14
        recovered streams in the replay that measured this were exactly that,
        and clearing by reason left them failing). But only the rows whose
        stream name carries one of the team's surfaces: the clear used to be
        the whole table, and because this set is process memory a restart
        re-taught the entire schedule as news, while a tournament's daily draw
        did the same every day — on a real install the ~2,000 cached failures
        were wiped every two or three runs. Re-teaching the same schedule
        after an index rebuild is not news and clears nothing.

        Tennis is not taught at all: its events carry players as the two
        sides, the tennis matcher never reads this index, and every round of
        a draw would otherwise be a fresh "team".
        """
        index = self._get_identity_index()
        if index is None:
            return
        teams: set[TaughtTeam] = set()
        for event in events:
            key = (event.league, event.id)
            if key in self._taught_event_keys:
                continue
            self._taught_event_keys.add(key)
            if (event.sport or "").lower() == "tennis":
                continue
            for team in (event.home_team, event.away_team):
                if team is None or _is_placeholder_team(team):
                    continue
                taught: TaughtTeam = (
                    team.name,
                    team.short_name or None,
                    team.abbreviation or None,
                    team.location,
                    event.league,
                    team.sport or event.sport,
                )
                if team.provider and team.id:
                    taught = (*taught, team.provider, str(team.id))
                teams.add(taught)
        if not teams:
            return
        changed = index.learn(teams)
        if not changed:
            return
        with _taught_teams_lock:
            fresh = [team for team in changed if team not in _taught_teams]
            _taught_teams.update(changed)
        logger.debug(
            "[FIXTURE] Identity index learned %d team(s) from the schedule (%d new)",
            len(changed),
            len(fresh),
        )
        if fresh and self._cache is not None:
            phrases: set[str] = set()
            codes: set[str] = set()
            for team in fresh:
                team_phrases, team_codes = _team_surfaces(team)
                phrases |= team_phrases
                codes |= team_codes
                # A newly linked team is also reachable through its siblings'
                # spellings (#1408): the hockey row turns "UMass at ..." into a
                # match, so a failure cached under that name is stale too.
                phrases |= index.sibling_surfaces(team[0], team[4], team[5])
            self._cache.clear_failed_naming(phrases, codes)

    def _refine_sides(self, ctx: MatchContext) -> None:
        """Strip provider junk from both extracted sides before anything reads them (#799).

        `_clean_team_name` knows the shapes it was taught; providers keep
        inventing new ones ("B1G Football - Howard", "Big 12 Football:
        Washington St.", "TOLEDO | 9.12 | ESPN+", "West Brom @ London"), and
        every one used to be another anchored regex. Instead each side is
        refined to the longest run of tokens that is a known team surface in
        the identity index, with the guard that no team the run could name has
        a claim on the stripped tokens ("SF Giants" keeps its SF). The refined
        text is written back to the classified stream, so the scorer, the token
        index (#747), the fixture gate, the negative cache and the stored
        parsed_team fields all see the team, not the show title. A side the
        index cannot place is left exactly as it was.

        Two-sided streams only: a lone side has no separator to anchor on, and
        TEAM_ONLY scoring already tolerates a branded-channel suffix.
        """
        if not (ctx.team1 and ctx.team2):
            return
        index = self._get_identity_index()
        if index is None:
            return
        # A weekday written beside the stream's own date belongs to the date,
        # not the team (#925): "UCLA at Maryland Sun @ Sep 27".
        junk = _weekday_words(ctx.classified.normalized.extracted_date)
        # A user alias is a surface too (#1225): "NCAA Hockey - W. Michigan"
        # must lose its label so the exact-key alias lookup can fire.
        aliases = self._alias_surfaces()
        refined1 = index.refine_side(
            ctx.team1, anchor="end", junk=junk, extra_surfaces=aliases
        )
        refined2 = index.refine_side(
            ctx.team2, anchor="start", junk=junk, extra_surfaces=aliases
        )
        if refined1:
            ctx.team1 = refined1
            ctx.classified.team1 = refined1
        if refined2:
            ctx.team2 = refined2
            ctx.classified.team2 = refined2

    def _alias_surfaces(self) -> dict[tuple[str, ...], tuple[str, ...]]:
        """User alias texts as refinement surfaces: span key -> canonical names.

        Derived from ``_reverse_aliases`` and rebuilt whenever that object is
        replaced, so an alias edit counts on the next match (`reload_aliases`).
        """
        cached = getattr(self, "_alias_surface_cache", None)
        if cached is not None and cached[0] is self._reverse_aliases:
            return cached[1]
        surfaces: dict[tuple[str, ...], tuple[str, ...]] = {}
        for alias, targets in self._reverse_aliases.items():
            key = span_key(alias)
            if key:
                names = dict.fromkeys(canonical for canonical, _league in targets)
                surfaces[key] = tuple(dict.fromkeys((*surfaces.get(key, ()), *names)))
        self._alias_surface_cache = (self._reverse_aliases, surfaces)
        return surfaces

    def _fixture_leagues(self, ctx: MatchContext) -> set[str] | None:
        """Leagues where this stream's two sides could actually meet.

        Returns None when identity resolution can say nothing — an unseeded
        cache, an unresolvable name, a one-sided stream — in which case matching
        proceeds exactly as before. An empty set is a real answer, not a
        failure: both sides named real teams that share no league at all.
        """
        index = self._get_identity_index()
        if index is None:
            return None
        base = index.fixture_leagues(ctx.team1, ctx.team2)
        if base is None:
            # The index can't say, so the gate defers (#619). The set is only
            # ever used to veto, so turning None into a set would ADD vetoes
            # against every other league; an alias may only add to a set the
            # index already gave.
            return None
        return base | self._alias_fixture_leagues(index, ctx.team1, ctx.team2)

    def _alias_fixture_leagues(
        self, index: TeamIdentityIndex, team1: str | None, team2: str | None
    ) -> set[str]:
        """Leagues the user's aliases say these two sides could meet in (#1155).

        "W. Michigan" resolves loosely to a Michigan that plays no hockey, so
        the index vetoes the hockey league before the scorer ever reads the
        user's alias. Each alias is league-scoped, so the sides are re-read as
        their canonical names and only the alias's own league can be added.
        Resolved here rather than registered in the shared index, which stays
        free of per-user rows. Widen-only (#874): the caller unions this into a
        set the index already gave, never removes a league from it, and never
        calls it when the index could not say (the gate keeps deferring).
        """
        if not self._reverse_aliases or not team1 or not team2:
            return set()
        norm1, norm2 = normalize_text(team1), normalize_text(team2)
        alias1 = self._reverse_aliases.get(norm1, [])
        alias2 = self._reverse_aliases.get(norm2, [])
        if not alias1 and not alias2:
            return set()
        # (text, leagues the alias pins it to; None = the side as written)
        reads1: list[tuple[str, str | None]] = [(team1, None)]
        reads1.extend(alias1)
        reads2: list[tuple[str, str | None]] = [(team2, None)]
        reads2.extend(alias2)
        found: set[str] = set()
        for text1, league1 in reads1:
            for text2, league2 in reads2:
                if league1 is None and league2 is None:
                    continue  # nothing aliased: the index already answered
                pinned = {lg for lg in (league1, league2) if lg}
                if len(pinned) > 1:
                    continue  # the two aliases name different leagues
                leagues = index.fixture_leagues(text1, text2)
                if leagues:
                    found |= leagues & pinned
        return found

    def _identity_leagues(self, team: str | None) -> set[str] | None:
        """Leagues a team-only stream's one side is known to play in (#1108).

        Only an exact full-name identity answers; everything else is None so
        the gate defers. An exact hit still carries its partial readings
        (#619, #789), so a bare "Rangers" — Rangers FC's full name and the NHL
        side's short name — keeps both leagues and vetoes neither.
        """
        index = self._get_identity_index()
        if index is None:
            return None
        resolution = index.resolve(team)
        if not resolution or not resolution.exact:
            return None
        return resolution.leagues

    def _sport_opened_leagues(
        self,
        ctx: MatchContext,
        fixture_leagues: set[str] | None,
        events: Sequence[tuple[str, Event]],
    ) -> set[str]:
        """Leagues of ``events`` whose sport the stream declares (#1408).

        Empty unless the gate spoke, the stream carries a sport hint and no
        league hint (a league hint already opens its own leagues), and the
        stream's sides are not both exact full names.
        """
        hint = ctx.classified.sport_hint
        if fixture_leagues is None or not hint or ctx.classified.league_hint:
            return set()
        index = self._identity_index
        if index is None or index.resolved_exactly(ctx.team1, ctx.team2):
            return set()
        return {league for league, event in events if _sport_hint_matches(hint, event.sport)}

    def _linked_name(self, surface: str, league: str) -> str | None:
        """What ``surface`` names in ``league`` through a shared provider id (#1408).

        ESPN files one school under one id in every sport and spells it
        differently in each ("UMass" in football, "Massachusetts" in hockey).
        A stream writing one sport's spelling for another sport's game scores
        nothing against the event's team, so the linked team's own name stands
        in as a canonical reading, exactly as a user alias does (#1155).
        """
        index = self._identity_index
        if index is None:
            return None
        return index.linked_name(surface, league)

    def _fixture_vetoes(self, fixture_leagues: set[str] | None, league: str) -> bool:
        """Should the fixture gate refuse a candidate from ``league``?

        Only when identity resolution spoke (``fixture_leagues`` is not None),
        this league is not among the answers, AND the index actually knows the
        league's teams. A league the cache has never seen — custom, unseeded,
        added since the last refresh — cannot be judged, only deferred (#619).
        """
        if fixture_leagues is None or league in fixture_leagues:
            return False
        index = self._identity_index
        return index is not None and index.knows_league(league)

    def _load_user_aliases(self) -> UserAliasCache:
        """Load user-defined aliases from database into memory cache.

        Aliases are keyed by (alias_text, league) for efficient lookup.
        Called once at matcher initialization.

        Returns:
            Dict mapping (alias, league) -> team_name
        """
        if not self._db:
            return {}

        try:
            from teamarr.database.aliases import list_aliases

            with self._db() as conn:
                aliases = list_aliases(conn)

            cache: UserAliasCache = {}
            for alias in aliases:
                # Key by (matcher-normalized alias, lowercased league). The
                # lookup side is normalize_for_matching output — storing the
                # raw lowercased text meant any alias containing punctuation
                # ("D-backs", "St. Louis") could never fire (#480).
                key = (normalize_text(alias.alias), alias.league.lower())
                cache[key] = normalize_text(alias.team_name)

            if cache:
                logger.debug("[ALIAS] Loaded %d user-defined aliases from database", len(cache))
            return cache

        except Exception as e:
            logger.warning("[ALIAS] Failed to load user aliases from database: %s", e)
            return {}

    def _build_reverse_cache(self) -> dict[str, list[tuple[str, str]]]:
        """Build reverse alias lookup: alias_text -> [(canonical, league), ...]

        Enables finding canonical name without knowing league first.
        This is critical for multi-league groups where the classifier can't
        detect the league from the stream name.

        Returns:
            Dict mapping normalized alias to list of (canonical_name, league) tuples
        """
        reverse: dict[str, list[tuple[str, str]]] = {}
        for (alias, league), canonical in self._user_aliases.items():
            if alias not in reverse:
                reverse[alias] = []
            reverse[alias].append((canonical, league))

        if reverse:
            logger.debug(
                "[ALIAS] Built reverse cache with %d unique aliases",
                len(reverse),
            )
        return reverse

    def _reverse_resolve_alias(self, team_name: str) -> list[tuple[str, str | None]]:
        """Resolve team name to ALL canonical forms via reverse lookup.

        Returns all matching aliases across all leagues, enabling the caller
        to try matching against each candidate. This is the key to solving
        the multi-league matching problem when league_hint is None.

        Args:
            team_name: Extracted team name to check

        Returns:
            List of (canonical_name, league) tuples. League is None for built-in aliases.
            Empty list if no alias found.
        """
        if not team_name:
            return []

        results: list[tuple[str, str | None]] = []
        normalized = normalize_text(team_name)

        # Check built-in aliases first (already league-agnostic)
        canonical = _NORMALIZED_TEAM_ALIASES.get(normalized)
        if canonical:
            results.append((canonical, None))

        # Check reverse cache - returns ALL leagues where this alias exists
        if self._reverse_aliases:
            matches = self._reverse_aliases.get(normalized, [])
            results.extend(matches)

        return results

    def _try_reverse_alias_match(
        self,
        ctx: MatchContext,
        events: Sequence[tuple[str, Event]],
        enabled_leagues: list[str],
    ) -> MatchOutcome | None:
        """Try matching with reverse alias resolution.

        When initial matching fails and we don't know the league, check if either
        team name is a user-defined alias. If so, we get both the canonical name
        AND the league from the alias, then retry matching with that information.

        Args:
            ctx: Match context with team names
            events: List of (league, event) tuples to match against
            enabled_leagues: List of enabled league codes

        Returns:
            Successful MatchOutcome if reverse alias helps, None otherwise
        """
        if not ctx.team1 and not ctx.team2:
            return None

        # Try reverse alias resolution for both teams
        team1_aliases = self._reverse_resolve_alias(ctx.team1) if ctx.team1 else []
        team2_aliases = self._reverse_resolve_alias(ctx.team2) if ctx.team2 else []

        if not team1_aliases and not team2_aliases:
            return None

        # Collect candidate leagues from aliases (only those that are enabled)
        candidate_leagues: set[str] = set()
        for _canonical, league in team1_aliases + team2_aliases:
            if league and league.lower() in [lg.lower() for lg in enabled_leagues]:
                candidate_leagues.add(league.lower())

        logger.debug(
            "[REVERSE_ALIAS] team1=%s → %s, team2=%s → %s, candidates=%s",
            ctx.team1,
            team1_aliases,
            ctx.team2,
            team2_aliases,
            candidate_leagues,
        )

        if not candidate_leagues and not any(lg is None for _, lg in team1_aliases + team2_aliases):
            # No enabled leagues from aliases and no built-in aliases
            return None

        # Filter events to candidate leagues (if any league-specific aliases found)
        if candidate_leagues:
            league_events = [(lg, ev) for lg, ev in events if lg.lower() in candidate_leagues]
        else:
            league_events = events

        if not league_events:
            return None

        # Try each alias combination until one matches
        # Use original team name if no alias, otherwise try each alias
        team1_candidates = team1_aliases if team1_aliases else [(ctx.team1, None)]
        team2_candidates = team2_aliases if team2_aliases else [(ctx.team2, None)]

        for canonical1, _league1 in team1_candidates:
            for canonical2, _league2 in team2_candidates:
                # Build retry context with resolved names
                retry_ctx = MatchContext(
                    stream_name=ctx.stream_name,
                    stream_id=ctx.stream_id,
                    group_id=ctx.group_id,
                    target_date=ctx.target_date,
                    generation=ctx.generation,
                    user_tz=ctx.user_tz,
                    stream_tz=ctx.stream_tz,
                    classified=ctx.classified,
                    team1=canonical1,
                    team2=canonical2,
                    # Keep EPG timing on retry so aliases cannot bypass the
                    # replay guard (#716) or lose the live slot (#1318).
                    anchor_dt=ctx.anchor_dt,
                    anchor_end_dt=ctx.anchor_end_dt,
                    sport_durations=ctx.sport_durations,
                )

                retry_result = self._match_against_multi_league_events(retry_ctx, league_events)

                if retry_result.is_matched:
                    logger.info(
                        "[REVERSE_ALIAS_MATCH] stream_id=%d '%s/%s' → '%s/%s' in %s",
                        ctx.stream_id,
                        ctx.team1,
                        ctx.team2,
                        canonical1,
                        canonical2,
                        retry_result.detected_league,
                    )
                    # Update parsed team info to show original stream names
                    retry_result.parsed_team1 = ctx.team1
                    retry_result.parsed_team2 = ctx.team2
                    return retry_result

        return None

    def _lookup_user_alias(self, team_name: str, league: str) -> str | None:
        """Look up a team name in user-defined aliases.

        Args:
            team_name: The team name to look up (will be normalized)
            league: The league code to filter by

        Returns:
            Canonical team name if alias found, None otherwise
        """
        if not self._user_aliases:
            return None

        key = (normalize_text(team_name), league.lower())
        return self._user_aliases.get(key)

    def _disambiguate_by_time(
        self,
        events: list[Event],
        stream_time: time,
        user_tz: ZoneInfo,
    ) -> Event | None:
        """Pick event closest to stream time for doubleheaders."""
        if len(events) <= 1:
            return events[0] if events else None

        # Combine stream time with event date
        ref_date = events[0].start_time.astimezone(user_tz).date()
        stream_dt = datetime.combine(ref_date, stream_time, tzinfo=user_tz)

        return min(events, key=lambda e: abs(e.start_time.astimezone(user_tz) - stream_dt))

    def _cache_result(self, ctx: MatchContext, result: MatchOutcome) -> None:
        """Cache a successful match."""
        if not result.event:
            return

        cached_data = event_to_cache_data(result.event)

        # Store the original match method so we can show "Cache (origin: fuzzy)" etc.
        match_method_value = result.match_method.value if result.match_method else None

        self._cache.set(
            group_id=ctx.group_id,
            stream_id=ctx.stream_id,
            stream_name=ctx.stream_name,
            event_id=result.event.id,
            league=result.detected_league or result.event.league,
            cached_data=cached_data,
            generation=ctx.generation,
            match_method=match_method_value,
        )

    def _reconstruct_event(self, cached_data: dict[str, Any]) -> Event | None:
        """Reconstruct Event from cached dict."""
        try:
            # Handle datetime parsing
            start_time = cached_data.get("start_time")
            if isinstance(start_time, str):
                start_time = datetime.fromisoformat(start_time)
            if not isinstance(start_time, datetime):
                return None  # missing/invalid start_time -> treat as cache miss

            # Reconstruct teams (use `or {}` to handle explicit None values)
            home_data = cached_data.get("home_team") or {}
            away_data = cached_data.get("away_team") or {}

            home_team = Team(
                id=home_data.get("id", ""),
                provider=home_data.get("provider", ""),
                name=home_data.get("name", ""),
                short_name=home_data.get("short_name", ""),
                abbreviation=home_data.get("abbreviation", ""),
                league=home_data.get("league", ""),
                sport=home_data.get("sport", ""),
                logo_url=home_data.get("logo_url"),
                color=home_data.get("color"),
            )

            away_team = Team(
                id=away_data.get("id", ""),
                provider=away_data.get("provider", ""),
                name=away_data.get("name", ""),
                short_name=away_data.get("short_name", ""),
                abbreviation=away_data.get("abbreviation", ""),
                league=away_data.get("league", ""),
                sport=away_data.get("sport", ""),
                logo_url=away_data.get("logo_url"),
                color=away_data.get("color"),
            )

            status_data = cached_data.get("status") or {}
            status = EventStatus(
                state=status_data.get("state", "scheduled"),
                detail=status_data.get("detail"),
                period=status_data.get("period"),
                clock=status_data.get("clock"),
            )

            # Handle broadcast/broadcasts field compatibility
            broadcast_val = cached_data.get("broadcasts") or cached_data.get("broadcast")
            broadcasts = (
                broadcast_val
                if isinstance(broadcast_val, list)
                else [broadcast_val]
                if broadcast_val
                else []
            )

            # Reconstruct Venue from dict if present

            venue_data = cached_data.get("venue")
            venue = None
            if venue_data:
                if isinstance(venue_data, dict):
                    venue = Venue(
                        name=venue_data.get("name", ""),
                        city=venue_data.get("city"),
                        state=venue_data.get("state"),
                        country=venue_data.get("country"),
                    )
                else:
                    venue = venue_data  # Already a Venue

            # Reconstruct segment_times for UFC events
            # Use `or {}` to handle both missing key AND explicit None value
            segment_times_data = cached_data.get("segment_times") or {}
            segment_times = {}
            for seg_name, seg_time in segment_times_data.items():
                if isinstance(seg_time, str):
                    segment_times[seg_name] = datetime.fromisoformat(seg_time)
                elif seg_time is not None:
                    segment_times[seg_name] = seg_time

            # Parse main_card_start if present
            main_card_start = cached_data.get("main_card_start")
            if isinstance(main_card_start, str):
                main_card_start = datetime.fromisoformat(main_card_start)

            # Reconstruct racing sessions, if present

            sessions = []
            for session_data in cached_data.get("sessions") or []:
                session_start = session_data.get("start_time")
                if isinstance(session_start, str):
                    session_start = datetime.fromisoformat(session_start)
                results = [
                    RacingResult(
                        driver_name=r.get("driver_name", ""),
                        team_name=r.get("team_name"),
                        position=r.get("position"),
                        grid_position=r.get("grid_position"),
                        points=r.get("points"),
                        fastest_lap=r.get("fastest_lap", False),
                        status=r.get("status"),
                    )
                    for r in session_data.get("results") or []
                ]
                sessions.append(
                    RacingSession(
                        code=session_data.get("code", ""),
                        name=session_data.get("name", ""),
                        start_time=session_start,
                        results=results,
                    )
                )

            # Self-heal stale cache rows: every modern provider populates
            # short_name (falling back to the full name when no shorter form
            # exists), so a row with name set but short_name empty is data
            # written before the field flowed end-to-end. Treat as cache miss
            # so the matcher re-fetches and re-caches with proper data.
            for team in (home_team, away_team):
                if team.name and not team.short_name:
                    logger.debug(
                        "[MATCH_CACHE] Stale: team %r has name but no short_name; invalidating",
                        team.name,
                    )
                    return None

            return Event(
                id=cached_data.get("id", ""),
                provider=cached_data.get("provider", ""),
                name=cached_data.get("name", ""),
                short_name=cached_data.get("short_name", ""),
                start_time=start_time,
                home_team=home_team,
                away_team=away_team,
                status=status,
                league=cached_data.get("league", ""),
                sport=cached_data.get("sport", ""),
                season_type=cached_data.get("season_type"),
                venue=venue,
                broadcasts=broadcasts,
                season_year=cached_data.get("season_year"),
                neutral_site=bool(cached_data.get("neutral_site", False)),
                broadcast_markets=cached_data.get("broadcast_markets") or {},
                streaming_only_broadcast=cached_data.get("streaming_only_broadcast", False),
                odds_data=cached_data.get("odds_data"),
                game_recap=cached_data.get("game_recap", ""),
                game_event_note=cached_data.get("game_event_note", ""),
                soccer_match_note=cached_data.get("soccer_match_note", ""),
                game_preview=cached_data.get("game_preview", ""),
                **{
                    field_name: cached_data.get(
                        field_name, Event.__dataclass_fields__[field_name].default
                    )
                    for field_name in KNOCKOUT_FIELDS
                },
                **{
                    field_name: cached_data.get(
                        field_name, Event.__dataclass_fields__[field_name].default
                    )
                    for field_name in GENERATED_PREVIEW_FIELDS
                },
                segment_times=segment_times,
                main_card_start=main_card_start,
                circuit_name=cached_data.get("circuit_name"),
                sessions=sessions,
                tournament_id=cached_data.get("tournament_id"),
                tournament_name=cached_data.get("tournament_name"),
                round_name=cached_data.get("round_name"),
                court=cached_data.get("court"),
                draw_type=cached_data.get("draw_type"),
                is_major=bool(cached_data.get("is_major", False)),
            )
        except Exception as e:
            logger.warning("[MATCH_CACHE] Failed to reconstruct event from cache: %s", e)
            return None
