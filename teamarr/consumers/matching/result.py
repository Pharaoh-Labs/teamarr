"""Match Result System for stream-to-event matching.

Clean result hierarchy with three discrete categories:
- FILTERED: Pre-match, didn't attempt to match (stream excluded by configuration)
- FAILED: Matching attempted but couldn't find event
- MATCHED: Successfully matched to an event
- EXCLUDED: Matched successfully but won't create channel/EPG

Each category has reason subtypes for detailed breakdown.

Refactored Jan 2026 for clean separation:
- FILTERED = pre-match filtering only (regex, not_event)
- FAILED = matching phase failures (no teams, no events)
- EXCLUDED = post-match exclusions (lifecycle timing, league mismatch)
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from teamarr.core.types import Event

# =============================================================================
# RESULT CATEGORIES
# =============================================================================


class ResultCategory(Enum):
    """Top-level result category for stream matching."""

    FILTERED = "filtered"  # Pre-match: didn't attempt to match
    FAILED = "failed"  # Matching attempted but failed
    MATCHED = "matched"  # Successfully matched to event
    EXCLUDED = "excluded"  # Matched but excluded (lifecycle/config)


# =============================================================================
# FILTERED REASONS - Pre-match filtering (didn't attempt to match)
# =============================================================================


class FilteredReason(Enum):
    """Reasons for filtering BEFORE matching is attempted.

    These are expected exclusions based on stream characteristics or
    user regex configuration. The stream never entered the matching phase.
    """

    # Stream doesn't look like an event (no vs/@/at, dates, or event patterns)
    NOT_EVENT = "not_event"

    # User regex configuration
    INCLUDE_REGEX = "include_regex"  # Didn't match user's inclusion pattern
    EXCLUDE_REGEX = "exclude_regex"  # Matched user's exclusion pattern

    # Stream's detected league not in group's search leagues (pre-match)
    LEAGUE_NOT_INCLUDED = "league_not_included"

    # Stream marked as stale in Dispatcharr (no longer in M3U source)
    STALE = "stale"

    # Stream's detected sport is not supported (swimming, diving, gymnastics, etc.)
    SPORT_NOT_SUPPORTED = "sport_not_supported"

    # User explicitly chose "Skip Stream" in the match correction modal.
    USER_SKIPPED = "user_skipped"


# =============================================================================
# FAILED REASONS - Matching attempted but couldn't complete
# =============================================================================


class FailedReason(Enum):
    """Reasons for match FAILURE - matching was attempted but couldn't complete.

    These represent genuine failures during the matching phase:
    - Data issues (teams not in provider)
    - Detection limitations (ambiguous streams)
    - Scheduling gaps (no event found)
    """

    # Team parsing failures
    TEAMS_NOT_PARSED = "teams_not_parsed"  # Couldn't extract team names from stream

    # Team lookup failures
    TEAM1_NOT_FOUND = "team1_not_found"  # First team not found in any league
    TEAM2_NOT_FOUND = "team2_not_found"  # Second team not found in any league
    BOTH_TEAMS_NOT_FOUND = "both_teams_not_found"  # Neither team found
    NO_COMMON_LEAGUE = "no_common_league"  # Teams exist but in different leagues
    # Both stream sides resolved to real teams (epic goax), and the league being
    # matched is not one where those two could meet — an NHL stream offered to an
    # MLB source. Distinct from NO_EVENT_FOUND: the game exists, just not here.
    FIXTURE_NOT_IN_LEAGUE = "fixture_not_in_league"
    # The two sides DO share leagues — the fixture can exist — but every one of
    # them is outside this install's subscription, so its events are never
    # fetched (#791). Not a matcher defect: subscribing the league is the fix.
    # Reported as a refinement of FIXTURE_NOT_IN_LEAGUE, never instead of a
    # more specific verdict.
    FIXTURE_LEAGUE_NOT_SUBSCRIBED = "fixture_league_not_subscribed"

    # League detection failures (multi-sport groups)
    NO_LEAGUE_DETECTED = "no_league_detected"  # Teams matched but can't determine league
    AMBIGUOUS_LEAGUE = "ambiguous_league"  # Multiple possible leagues, can't decide

    # Event lookup failures
    NO_EVENT_FOUND = "no_event_found"  # Teams matched, league detected, no game scheduled
    # Candidates existed but every one was skipped before scoring — outside the
    # search window, past the EPG anchor tolerance, or a sport-hint mismatch —
    # so nothing was ever compared (#662). Distinct from NO_EVENT_FOUND, where
    # candidates were scored and none cleared the floor; the near-miss detail
    # used to show 100/100 for an event the loop never looked at.
    CANDIDATES_GATED = "candidates_gated"
    # The stream carries its own trusted date, and that date sits beyond
    # event_match_days_ahead — no candidate for it can be in the pool yet
    # (#791). It will match as the event enters the fetch window; reporting
    # NO_EVENT_FOUND sent triage after scheduling gaps that don't exist.
    EVENT_BEYOND_WINDOW = "event_beyond_window"

    # Event card failures (UFC, boxing)
    NO_EVENT_CARD_MATCH = "no_event_card_match"  # Could not match to event card

    # Racing event failures (F1, NASCAR, etc.)
    NO_RACING_MATCH = "no_racing_match"  # Could not match to a racing event

    # Tennis match failures (ATP, WTA)
    NO_TENNIS_MATCH = "no_tennis_match"  # Could not match to a tennis match
    # Both players resolved, but the stream names a different tournament than the
    # candidate (tennis fixture gate, #283) — veto-only, mirrors FIXTURE_NOT_IN_LEAGUE.
    TENNIS_TOURNAMENT_MISMATCH = "tennis_tournament_mismatch"
    # EPG programme is tennis but its fields give no tournament + (player pair or
    # court) — the matchup cannot be known, so nothing is bound (mf7.9).
    TENNIS_MATCHUP_UNKNOWN = "tennis_matchup_unknown"

    # EPG path (#683): the guide channel had programmes in the window and the
    # matcher attempted them, but none bound to an event. Carries a programme
    # summary in detail so a miss is diagnosable from the failure row — the
    # rows that used to land as the bare "unmatched" catch-all.
    NO_EPG_PROGRAM_MATCH = "no_epg_program_match"
    # EPG path found no guide to read for the stream at all (#877): no tvg-id,
    # or one that resolved to no programmes. Distinct from the above, where a
    # guide was read and nothing in it bound. Without it the row kept the name
    # path's skip ("team_streams_disabled"), which sends the user to a setting
    # that has nothing to do with it.
    NO_EPG_CHANNEL = "no_epg_channel"
    # EPG path could not read the guide at all this run (#1029): no Dispatcharr
    # connection, the catalog fetch failed, or the build has no programme
    # search. Distinct from NO_EPG_CHANNEL, where the guide was read and held
    # nothing for this stream. Without it every linear stream in the source
    # kept the name path's skip, and a run with a broken guide looked exactly
    # like a provider that writes no matchups.
    EPG_UNAVAILABLE = "epg_unavailable"

    # Date validation failures (stream has date that doesn't match any event)
    DATE_MISMATCH = "date_mismatch"  # Stream date != event date


# =============================================================================
# MATCH METHOD - How the match was made
# =============================================================================


class MatchMethod(Enum):
    """Method used to achieve a successful match.

    Different methods have different confidence levels.
    """

    # Cache lookups (fastest)
    CACHE = "cache"  # Hit existing algorithmic cache entry
    USER_CORRECTED = "user_corrected"  # User-corrected match (pinned)

    # Alias matching (high confidence)
    ALIAS = "alias"  # Matched via user-defined alias

    # Pattern matching (high confidence)
    PATTERN = "pattern"  # Matched via team name pattern from events

    # Fuzzy matching (varies by score)
    FUZZY = "fuzzy"  # Matched via fuzzy string matching

    # Keyword matching (for event cards)
    KEYWORD = "keyword"  # Matched via keyword (UFC, boxing)

    # Direct assignment (single-league groups)
    DIRECT = "direct"  # Group has single assigned league

    # EPG program-data matching (linear/static-named channels)
    EPG = "epg"  # Matched via Dispatcharr EPG program title/sub_title


# =============================================================================
# EXCLUDED REASONS - Matched but excluded by lifecycle timing
# =============================================================================


class ExcludedReason(Enum):
    """Reasons for EXCLUSION - stream matched successfully but won't create channel.

    These are NOT failures - the match was correct, but the stream/event is
    excluded due to configuration or lifecycle timing. Users can see
    "this matched correctly, just excluded because...".
    """

    # Matcher-level exclusions (during matching phase, after successful match)
    LEAGUE_NOT_INCLUDED = "league_not_included"  # Matched but league not in group's leagues[]
    STREAMING_ONLY_TEAM_FEED = "streaming_only_team_feed"

    # Lifecycle-level exclusions (after matching, during channel creation)
    EVENT_FINAL = "event_final"  # Event status is final
    EVENT_PAST = "event_past"  # Event already ended (past delete threshold)
    BEFORE_WINDOW = "before_window"  # Too early to create channel
    EVENT_POSTPONED = "event_postponed"  # Postponed, and postponed channels are off (#948)
    # No event template covers the league or sport: event channels were not
    # asked for here. The match still feeds managed team channels (#1061).
    NO_EVENT_TEMPLATE = "no_event_template"


# =============================================================================
# MATCH OUTCOME - Unified result object
# =============================================================================


@dataclass
class MatchOutcome:
    """Unified result object for stream matching.

    Use the factory methods to create instances:
        MatchOutcome.filtered(FilteredReason.NOT_EVENT)
        MatchOutcome.failed(FailedReason.NO_EVENT_FOUND, detail="...")
        MatchOutcome.matched(MatchMethod.FUZZY, event=event, confidence=0.85)
    """

    category: ResultCategory

    # For FILTERED results
    filtered_reason: FilteredReason | None = None

    # For FAILED results
    failed_reason: FailedReason | None = None

    # For EXCLUDED results (matched but excluded by lifecycle)
    excluded_reason: ExcludedReason | None = None

    # For MATCHED and EXCLUDED results
    match_method: MatchMethod | None = None
    event: Event | None = None
    detected_league: str | None = None
    confidence: float = 0.0  # 0.0 to 1.0, relevant for fuzzy matches
    origin_match_method: str | None = None  # For CACHE hits: original method (e.g., "fuzzy")

    # For EPG matches: the broadcast slot from the EPG program that produced the
    # match. The lifecycle layer (183.5) uses these as the precise attach/detach
    # window for time-shared linear streams. None for non-EPG matches.
    epg_program_start: "datetime | None" = None
    epg_program_end: "datetime | None" = None
    # The matched programme's cleaned title|sub_title (#829) — exception
    # keywords are checked against it, since a linear stream's own name
    # ("ESPN 2") never carries the feed evidence.
    epg_program_title: str | None = None

    # Common fields
    stream_name: str | None = None
    stream_id: int | None = None
    detail: str | None = None

    # Parsed team info (for debugging/display)
    parsed_team1: str | None = None
    parsed_team2: str | None = None

    # For TEAM_ONLY matches (#489): which side of the event the stream's team
    # is ("home"/"away"). The lifecycle resolves it to that side's team id and
    # persists it per-stream so team_feed/not_team_feed ordering rules can
    # match team-branded streams. None for TEAM_VS_TEAM/other categories.
    matched_side: str | None = None

    # Racing only (#1158): the match rests on the stream's timestamp landing in
    # a session of the one covering event, with no event-name score behind it.
    # Internal to choosing between racing leagues that both accept a stream —
    # never persisted.
    time_only: bool = False

    # For EXCLUDED/LEAGUE_NOT_INCLUDED - the league that was found (for display)
    found_league: str | None = None
    found_league_name: str | None = None

    @classmethod
    def filtered(
        cls,
        reason: FilteredReason,
        *,
        stream_name: str | None = None,
        stream_id: int | None = None,
        detail: str | None = None,
    ) -> "MatchOutcome":
        """Create a FILTERED result."""
        return cls(
            category=ResultCategory.FILTERED,
            filtered_reason=reason,
            stream_name=stream_name,
            stream_id=stream_id,
            detail=detail,
        )

    @classmethod
    def failed(
        cls,
        reason: FailedReason | None,
        *,
        stream_name: str | None = None,
        stream_id: int | None = None,
        detail: str | None = None,
        parsed_team1: str | None = None,
        parsed_team2: str | None = None,
    ) -> "MatchOutcome":
        """Create a FAILED result."""
        return cls(
            category=ResultCategory.FAILED,
            failed_reason=reason,
            stream_name=stream_name,
            stream_id=stream_id,
            detail=detail,
            parsed_team1=parsed_team1,
            parsed_team2=parsed_team2,
        )

    @classmethod
    def matched(
        cls,
        method: MatchMethod,
        event: Event,
        *,
        detected_league: str | None = None,
        confidence: float = 1.0,
        stream_name: str | None = None,
        stream_id: int | None = None,
        parsed_team1: str | None = None,
        parsed_team2: str | None = None,
        origin_match_method: str | None = None,
        epg_program_start: datetime | None = None,
        epg_program_end: datetime | None = None,
        matched_side: str | None = None,
    ) -> "MatchOutcome":
        """Create a MATCHED result.

        Args:
            method: How the match was made (CACHE, FUZZY, ALIAS, etc.)
            event: The matched event
            detected_league: League code
            confidence: Match confidence (0.0 to 1.0)
            stream_name: Original stream name
            stream_id: Stream ID
            parsed_team1: First parsed team name
            parsed_team2: Second parsed team name
            origin_match_method: For CACHE hits, the original method used (e.g., "fuzzy")
            epg_program_start: For EPG matches, the program's broadcast start
            epg_program_end: For EPG matches, the program's broadcast end
            matched_side: For TEAM_ONLY matches, which event side the team is (#489)
        """
        return cls(
            category=ResultCategory.MATCHED,
            match_method=method,
            event=event,
            detected_league=detected_league or event.league,
            confidence=confidence,
            stream_name=stream_name,
            stream_id=stream_id,
            parsed_team1=parsed_team1,
            parsed_team2=parsed_team2,
            origin_match_method=origin_match_method,
            epg_program_start=epg_program_start,
            epg_program_end=epg_program_end,
            matched_side=matched_side,
        )

    @classmethod
    def excluded(
        cls,
        reason: ExcludedReason,
        matched_outcome: "MatchOutcome",
        *,
        found_league: str | None = None,
        found_league_name: str | None = None,
    ) -> "MatchOutcome":
        """Create an EXCLUDED result from a matched outcome.

        Converts a successful match to an excluded result, preserving the
        original match information for visibility.

        Args:
            reason: Why the match was excluded (EVENT_PAST, EVENT_FINAL, etc.)
            matched_outcome: The original successful match outcome
            found_league: For LEAGUE_NOT_INCLUDED - the league code that was found
            found_league_name: For LEAGUE_NOT_INCLUDED - the league display name
        """
        return cls(
            category=ResultCategory.EXCLUDED,
            excluded_reason=reason,
            match_method=matched_outcome.match_method,
            event=matched_outcome.event,
            detected_league=matched_outcome.detected_league,
            confidence=matched_outcome.confidence,
            stream_name=matched_outcome.stream_name,
            stream_id=matched_outcome.stream_id,
            parsed_team1=matched_outcome.parsed_team1,
            parsed_team2=matched_outcome.parsed_team2,
            origin_match_method=matched_outcome.origin_match_method,
            found_league=found_league,
            found_league_name=found_league_name,
        )

    @property
    def is_filtered(self) -> bool:
        """Check if this is a FILTERED result."""
        return self.category == ResultCategory.FILTERED

    @property
    def is_failed(self) -> bool:
        """Check if this is a FAILED result."""
        return self.category == ResultCategory.FAILED

    @property
    def is_matched(self) -> bool:
        """Check if this is a MATCHED result."""
        return self.category == ResultCategory.MATCHED

    @property
    def is_excluded(self) -> bool:
        """Check if this is an EXCLUDED result (matched but excluded by lifecycle)."""
        return self.category == ResultCategory.EXCLUDED

    @property
    def reason(self) -> FilteredReason | FailedReason | ExcludedReason | None:
        """Get the reason enum (for FILTERED, FAILED, or EXCLUDED results)."""
        if self.filtered_reason:
            return self.filtered_reason
        if self.failed_reason:
            return self.failed_reason
        if self.excluded_reason:
            return self.excluded_reason
        return None

    @property
    def reason_value(self) -> str | None:
        """Get the string value of the reason."""
        reason = self.reason
        return reason.value if reason else None

    def should_record_as_failure(self) -> bool:
        """Check if this outcome should be recorded in the failed matches table.

        Only actual failures are recorded - filtered streams are expected exclusions.
        """
        return self.is_failed

    def affects_match_rate(self) -> bool:
        """Check if this outcome counts toward match rate calculation.

        Returns True for outcomes where we TRIED to match:
        - MATCHED: Successfully matched
        - FAILED: Attempted but couldn't match
        - EXCLUDED: Matched but excluded (still counts as a match attempt)

        Returns False for FILTERED streams that never entered matching.
        """
        return self.is_matched or self.is_failed or self.is_excluded


# =============================================================================
# DISPLAY TEXT - Human-readable descriptions
# =============================================================================

FILTERED_DISPLAY: dict[FilteredReason | None, str] = {
    FilteredReason.NOT_EVENT: "Not an event stream",
    FilteredReason.INCLUDE_REGEX: "Didn't match include regex",
    FilteredReason.EXCLUDE_REGEX: "Matched exclude regex",
    FilteredReason.LEAGUE_NOT_INCLUDED: "League not in group",
    FilteredReason.STALE: "Stale stream",
    FilteredReason.SPORT_NOT_SUPPORTED: "Sport not supported",
    FilteredReason.USER_SKIPPED: "Skipped by user",
}

FAILED_DISPLAY: dict[FailedReason | None, str] = {
    FailedReason.TEAMS_NOT_PARSED: "Could not parse team names",
    FailedReason.TEAM1_NOT_FOUND: "First team not found",
    FailedReason.TEAM2_NOT_FOUND: "Second team not found",
    FailedReason.BOTH_TEAMS_NOT_FOUND: "Neither team found",
    FailedReason.NO_COMMON_LEAGUE: "Teams have no common league",
    FailedReason.NO_LEAGUE_DETECTED: "Could not detect league",
    FailedReason.AMBIGUOUS_LEAGUE: "Multiple leagues possible",
    FailedReason.NO_EVENT_FOUND: "No scheduled event found",
    FailedReason.NO_EVENT_CARD_MATCH: "No matching event card",
    FailedReason.NO_RACING_MATCH: "No matching racing event",
    FailedReason.NO_TENNIS_MATCH: "No matching tennis match",
    FailedReason.TENNIS_TOURNAMENT_MISMATCH: "Stream names a different tournament",
    FailedReason.TENNIS_MATCHUP_UNKNOWN: "Tennis matchup not known",
    FailedReason.NO_EPG_PROGRAM_MATCH: "No guide programme matched",
    FailedReason.NO_EPG_CHANNEL: "No guide found for this stream",
    FailedReason.EPG_UNAVAILABLE: "Guide could not be read",
    FailedReason.DATE_MISMATCH: "Stream date doesn't match event",
}

METHOD_DISPLAY: dict[MatchMethod | None, str] = {
    MatchMethod.CACHE: "Cache hit",
    MatchMethod.USER_CORRECTED: "User corrected",
    MatchMethod.ALIAS: "Alias match",
    MatchMethod.PATTERN: "Pattern match",
    MatchMethod.FUZZY: "Fuzzy match",
    MatchMethod.KEYWORD: "Keyword match",
    MatchMethod.DIRECT: "Direct assignment",
}

EXCLUDED_DISPLAY: dict[ExcludedReason | None, str] = {
    ExcludedReason.LEAGUE_NOT_INCLUDED: "League not in group",
    ExcludedReason.STREAMING_ONLY_TEAM_FEED: "Team feed skipped for a streaming-only game",
    ExcludedReason.EVENT_FINAL: "Event is final",
    ExcludedReason.EVENT_PAST: "Event already ended",
    ExcludedReason.BEFORE_WINDOW: "Before create window",
    ExcludedReason.EVENT_POSTPONED: "Event is postponed",
    ExcludedReason.NO_EVENT_TEMPLATE: "No event template for this league",
}


def get_display_text(outcome: MatchOutcome) -> str:
    """Get human-readable display text for a match result.

    Args:
        outcome: MatchOutcome object

    Returns:
        Human-readable description
    """
    if outcome.is_matched:
        method_text = METHOD_DISPLAY.get(outcome.match_method, str(outcome.match_method))
        if outcome.match_method == MatchMethod.FUZZY and outcome.confidence < 1.0:
            return f"{method_text} ({outcome.confidence:.0%})"
        return method_text

    elif outcome.is_excluded:
        reason_text = EXCLUDED_DISPLAY.get(outcome.excluded_reason, str(outcome.excluded_reason))
        method_text = METHOD_DISPLAY.get(outcome.match_method, "")
        # Add league context for LEAGUE_NOT_INCLUDED
        if (
            outcome.excluded_reason == ExcludedReason.LEAGUE_NOT_INCLUDED
            and outcome.found_league_name
        ):
            return f"Found in {outcome.found_league_name} (not in group)"
        if method_text:
            return f"{reason_text} (matched via {method_text})"
        return reason_text

    elif outcome.is_failed:
        return FAILED_DISPLAY.get(outcome.failed_reason, str(outcome.failed_reason))

    elif outcome.is_filtered:
        return FILTERED_DISPLAY.get(outcome.filtered_reason, str(outcome.filtered_reason))

    return str(outcome)


# =============================================================================
# LOGGING UTILITIES
# =============================================================================


def log_result(
    logger: logging.Logger,
    outcome: MatchOutcome,
    max_stream_len: int = 60,
) -> None:
    """Log a match result with consistent formatting.

    Format:
        [FILTERED:reason] stream_name | detail
        [FAILED:reason] stream_name | detail
        [METHOD] stream_name -> LEAGUE | event_name

    Args:
        logger: Logger instance
        outcome: MatchOutcome to log
        max_stream_len: Max length before truncating stream name
    """
    stream_name = outcome.stream_name or ""
    display_name = stream_name[:max_stream_len]
    if len(stream_name) > max_stream_len:
        display_name += "..."

    if outcome.is_matched:
        method = outcome.match_method.value if outcome.match_method else "?"
        league = (outcome.detected_league or "").upper()
        event_name = ""
        if outcome.event:
            event_name = outcome.event.short_name or outcome.event.name

        conf = " (%.0f%%)" % (outcome.confidence * 100) if outcome.confidence < 1.0 else ""
        logger.info("[%s%s] %s -> %s | %s", method.upper(), conf, display_name, league, event_name)

    elif outcome.is_excluded:
        reason = outcome.excluded_reason.value if outcome.excluded_reason else "unknown"
        method = outcome.match_method.value if outcome.match_method else "?"
        league = (outcome.detected_league or "").upper()
        event_name = ""
        if outcome.event:
            event_name = outcome.event.short_name or outcome.event.name

        logger.info(
            "[EXCLUDED:%s] %s -> %s | %s (via %s)", reason, display_name, league, event_name, method
        )

    elif outcome.is_failed:
        reason = outcome.failed_reason.value if outcome.failed_reason else "unknown"
        detail = outcome.detail or ""

        if detail:
            logger.info("[FAILED:%s] %s | %s", reason, display_name, detail)
        else:
            logger.info("[FAILED:%s] %s", reason, display_name)

    elif outcome.is_filtered:
        reason = outcome.filtered_reason.value if outcome.filtered_reason else "unknown"
        # All filtered reasons are debug-level (expected high volume, pre-match)
        logger.debug("[FILTERED:%s] %s", reason, display_name)


def format_result_summary(
    filtered_count: int = 0,
    failed_count: int = 0,
    matched_count: int = 0,
    excluded_count: int = 0,
    by_filtered_reason: dict[FilteredReason, int] | None = None,
    by_failed_reason: dict[FailedReason, int] | None = None,
    by_excluded_reason: dict[ExcludedReason, int] | None = None,
    by_method: dict[MatchMethod, int] | None = None,
) -> str:
    """Format a summary of match results for logging.

    Returns:
        Multi-line summary string
    """
    lines = []
    total = filtered_count + failed_count + matched_count + excluded_count
    rate = f"{matched_count / total:.0%}" if total > 0 else "N/A"

    lines.append(
        f"Match Results: {matched_count} matched, {excluded_count} excluded, "
        f"{failed_count} failed, {filtered_count} filtered (rate: {rate})"
    )

    if by_method:
        method_parts = [f"{m.value}:{c}" for m, c in sorted(by_method.items(), key=lambda x: -x[1])]
        lines.append(f"  By method: {', '.join(method_parts)}")

    if by_excluded_reason:
        excl_parts = [f"{r.value}:{c}" for r, c in by_excluded_reason.items()]
        lines.append(f"  Excluded: {', '.join(excl_parts)}")

    if by_failed_reason:
        fail_parts = [f"{r.value}:{c}" for r, c in by_failed_reason.items()]
        lines.append(f"  Failed: {', '.join(fail_parts)}")

    if by_filtered_reason:
        filt_parts = [f"{r.value}:{c}" for r, c in by_filtered_reason.items()]
        lines.append(f"  Filtered: {', '.join(filt_parts)}")

    return "\n".join(lines)


# =============================================================================
# RESULT AGGREGATOR
# =============================================================================


@dataclass
class ResultAggregator:
    """Aggregates match results for statistics.

    Usage:
        agg = ResultAggregator()
        for outcome in outcomes:
            agg.add(outcome)
        logger.info(agg.summary())
    """

    matched: int = 0
    excluded: int = 0
    failed: int = 0
    filtered: int = 0

    by_method: dict[MatchMethod, int] = field(default_factory=dict)
    by_excluded_reason: dict[ExcludedReason, int] = field(default_factory=dict)
    by_failed_reason: dict[FailedReason, int] = field(default_factory=dict)
    by_filtered_reason: dict[FilteredReason, int] = field(default_factory=dict)

    # For match rate calculation (excludes pre-filtered streams)
    eligible: int = 0

    def add(self, outcome: MatchOutcome) -> None:
        """Add an outcome to the aggregation."""
        if outcome.is_matched:
            self.matched += 1
            if outcome.match_method:
                self.by_method[outcome.match_method] = (
                    self.by_method.get(outcome.match_method, 0) + 1
                )
        elif outcome.is_excluded:
            self.excluded += 1
            if outcome.excluded_reason:
                self.by_excluded_reason[outcome.excluded_reason] = (
                    self.by_excluded_reason.get(outcome.excluded_reason, 0) + 1
                )
            # Also track by method for excluded streams (they matched successfully)
            if outcome.match_method:
                self.by_method[outcome.match_method] = (
                    self.by_method.get(outcome.match_method, 0) + 1
                )
        elif outcome.is_failed:
            self.failed += 1
            if outcome.failed_reason:
                self.by_failed_reason[outcome.failed_reason] = (
                    self.by_failed_reason.get(outcome.failed_reason, 0) + 1
                )
        elif outcome.is_filtered:
            self.filtered += 1
            if outcome.filtered_reason:
                self.by_filtered_reason[outcome.filtered_reason] = (
                    self.by_filtered_reason.get(outcome.filtered_reason, 0) + 1
                )

        if outcome.affects_match_rate():
            self.eligible += 1

    @property
    def total(self) -> int:
        """Total outcomes processed."""
        return self.matched + self.excluded + self.failed + self.filtered

    @property
    def match_rate(self) -> float:
        """Match rate as a fraction (0.0 to 1.0)."""
        if self.eligible == 0:
            return 0.0
        return self.matched / self.eligible

    def summary(self) -> str:
        """Get formatted summary string."""
        return format_result_summary(
            filtered_count=self.filtered,
            failed_count=self.failed,
            matched_count=self.matched,
            excluded_count=self.excluded,
            by_filtered_reason=self.by_filtered_reason if self.by_filtered_reason else None,
            by_failed_reason=self.by_failed_reason if self.by_failed_reason else None,
            by_excluded_reason=self.by_excluded_reason if self.by_excluded_reason else None,
            by_method=self.by_method if self.by_method else None,
        )

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for API response."""
        return {
            "matched": self.matched,
            "excluded": self.excluded,
            "failed": self.failed,
            "filtered": self.filtered,
            "total": self.total,
            "eligible": self.eligible,
            "match_rate": self.match_rate,
            "by_method": {m.value: c for m, c in self.by_method.items()},
            "by_excluded_reason": {r.value: c for r, c in self.by_excluded_reason.items()},
            "by_failed_reason": {r.value: c for r, c in self.by_failed_reason.items()},
            "by_filtered_reason": {r.value: c for r, c in self.by_filtered_reason.items()},
        }
