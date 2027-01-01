"""Stream→event matching for event-group processing.

Covers matcher construction, the scoped EPG program index, feed-team
resolution and UFC/racing segment expansion of the matched-stream list.
"""

import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from sqlite3 import Connection
from typing import TYPE_CHECKING, Any

from teamarr.consumers.event_group_processor.stream_fetcher import (
    dispatcharr_catalog_inputs,
)
from teamarr.consumers.matching import (
    MATCH_WINDOW_DAYS,
    BatchMatchResult,
    StreamCategory,
    StreamMatcher,
)
from teamarr.consumers.matching.epg_resolver import (
    BORROWED_TVG_ID_KEY,
    EpgCatalogIndex,
    build_epg_catalog_index,
)
from teamarr.consumers.matching.epg_xtream import XtreamParseCache
from teamarr.consumers.stream_match_cache import StreamMatchCache
from teamarr.database.groups import EventEPGGroup
from teamarr.database.settings import get_feed_separation_settings
from teamarr.utilities.call_metrics import carry_attempt_context
from teamarr.utilities.logging import carry_log_context
from teamarr.utilities.source_timing import carry_source_timing
from teamarr.utilities.sports import template_duration_override
from teamarr.utilities.tz import get_user_timezone, now_user, to_utc

logger = logging.getLogger(__name__)


def _separation_applies(
    event: Any,
    separation_sports: list[str] | None,
    disabled_leagues: set[str] | None = None,
) -> bool:
    """Whether feed separation splits channels for this event (#732, #862).

    An empty or missing list means every sport — separation was global before
    #732, so that is both the upgrade default and the "no opinion" answer.

    An event with no sport is never excluded by a non-empty list: the sport is
    the only thing the list can speak about, so not knowing it means the list
    has nothing to say, and the master toggle stands. Excluding here would
    silently un-split channels whenever a provider omitted the field.
    """
    if getattr(event, "league", None) in (disabled_leagues or set()):
        return False
    if not separation_sports:
        return True
    sport = getattr(event, "sport", None)
    if not sport:
        return True
    return sport in separation_sports


@dataclass(frozen=True)
class _EpgResolutionInputs:
    """Everything ``resolve_program_tvg_ids`` needs that does not vary by group.

    Built once per generation run by ``StreamMatching._epg_resolution_inputs``
    (#734). ``catalog`` is the pre-derived index over ``epg_data_list``; both
    are carried so the resolver's own back-compat path stays available.
    """

    epg_data_list: list[dict]
    stream_channels: dict
    channel_by_uuid: dict
    active_source_ids: "set[int] | None"
    own_source_id: "int | None"
    catalog: EpgCatalogIndex


class StreamMatching:
    """Matches streams to events and shapes the matched-stream list.

    Mixin for EventGroupProcessor — relies on the coordinator's
    ``_db_factory``, ``_dispatcharr_client``, ``_service``,
    ``_shared_events`` and ``_generation`` attributes.
    """

    if TYPE_CHECKING:
        # Provided by the EventGroupProcessor coordinator / sibling mixins.
        # Declared for type-checkers only — no runtime effect.
        _db_factory: Any
        _dispatcharr_client: Any
        _service: Any
        _shared_events: Any
        _get_all_known_leagues: Any
        _load_sport_durations: Any
        _get_lifecycle_service: Any
        # Run-scoped memo for _epg_resolution_inputs (#734) and per-tvg_id
        # programme fetches (#1263).
        _epg_inputs_cache: Any
        _epg_program_cache: Any

    def _match_streams(
        self,
        streams: list[dict],
        group: EventEPGGroup,
        target_date: date,
        stream_progress_callback: Callable | None = None,
        status_callback: Callable[[str], None] | None = None,
        resolved_leagues: list[str] | None = None,
        cache: StreamMatchCache | None = None,
    ) -> BatchMatchResult:
        """Match streams to events using StreamMatcher.

        Uses fingerprint cache - streams only need to be matched once
        unless stream name changes.

        All groups use subscription leagues for both search and include scope.

        Args:
            streams: List of stream dicts
            group: Event EPG group (contains leagues, custom regex, etc.)
            target_date: Date to match events for
            stream_progress_callback: Optional callback(current, total, stream_name, matched)
            status_callback: Optional callback(status_message) for status updates
            resolved_leagues: Pre-resolved leagues (subscription leagues)
            cache: Match cache to use instead of the real one — source
                discovery passes one that remembers nothing (#997)
        """
        # Load settings for event filtering
        with self._db_factory() as conn:
            row = conn.execute(
                "SELECT epg_xtream_fallback_enabled, epg_xtream_cache_hours, "
                "event_match_days_ahead, "
                "tennis_majors_only "
                "FROM settings WHERE id = 1"
            ).fetchone()
            xtream_fallback = bool(row["epg_xtream_fallback_enabled"]) if row else False
            xtream_cache_hours = (row["epg_xtream_cache_hours"] if row else 24) or 24
            match_days_ahead = (row["event_match_days_ahead"] if row else 3) or 3
            tennis_majors_only = bool(row["tennis_majors_only"]) if row else False

            # Load feed separation settings. Terms always reach the matcher:
            # feed identification is unconditional (#527) — the
            # feed_separation.enabled toggle gates only channel splitting
            # (see _resolve_feed_teams / processor Step 4a).
            feed_settings = get_feed_separation_settings(conn)
            feed_home_terms = feed_settings.home_terms
            feed_away_terms = feed_settings.away_terms

        sport_durations = self._load_sport_durations_cached()

        # EPG program-data matching (epic 183.6): build a scoped program index
        # ONLY when this group opted in (group.epg_match_enabled). Default off →
        # epg_index is None → matcher behaves exactly as before.
        epg_index = self._build_epg_index(
            group,
            streams,
            target_date,
            match_days_ahead,
            xtream_fallback,
            xtream_cache_hours,
        )

        # Search all known leagues (broad match), include only subscribed.
        # This preserves legacy multi-league behavior: streams are matched
        # against all events (catches team-name-only streams), then filtered
        # to only include events from subscribed leagues.
        # Union league_cache with subscription to guarantee subscribed leagues
        # are always searched even if cache hasn't been refreshed yet.
        include_leagues = resolved_leagues if resolved_leagues else group.leagues
        search_leagues = list(set(self._get_all_known_leagues()) | set(include_leagues))

        matcher = StreamMatcher(
            service=self._service,
            db_factory=self._db_factory,
            group_id=group.id,
            search_leagues=search_leagues,
            include_leagues=include_leagues,
            # Final events are always included: the user toggle was removed in
            # v2.10.0 and the settings column is vestigial. Reading it here kept
            # the old default alive — the lifecycle kept the channel while the
            # matcher dropped its event, leaving an empty guide (#977).
            include_final_events=True,
            sport_durations=sport_durations,
            generation=getattr(self, "_generation", None),  # Use shared generation if set
            custom_regex_teams=group.custom_regex_teams,
            custom_regex_teams_enabled=group.custom_regex_teams_enabled,
            custom_regex_date=group.custom_regex_date,
            custom_regex_date_enabled=group.custom_regex_date_enabled,
            custom_regex_month=group.custom_regex_month,
            custom_regex_month_enabled=group.custom_regex_month_enabled,
            custom_regex_day=group.custom_regex_day,
            custom_regex_day_enabled=group.custom_regex_day_enabled,
            custom_regex_time=group.custom_regex_time,
            custom_regex_time_enabled=group.custom_regex_time_enabled,
            custom_regex_league=group.custom_regex_league,
            custom_regex_league_enabled=group.custom_regex_league_enabled,
            custom_regex_fighters=group.custom_regex_fighters,
            custom_regex_fighters_enabled=group.custom_regex_fighters_enabled,
            custom_regex_event_name=group.custom_regex_event_name,
            custom_regex_event_name_enabled=group.custom_regex_event_name_enabled,
            shared_events=self._shared_events,  # Reuse events across groups in same run
            stream_timezone=group.stream_timezone,  # TZ for interpreting stream dates
            feed_home_terms=feed_home_terms,
            feed_away_terms=feed_away_terms,
            name_match_enabled=group.name_match_enabled,
            tennis_majors_only=tennis_majors_only,
            team_streams_enabled=group.team_streams_enabled,
            skip_streaming_only_team_feeds=group.skip_streaming_only_team_feeds,
            slash_dates_day_first=getattr(group, "slash_dates_day_first", None),
            epg_index=epg_index,
            cache=cache,
        )

        result = matcher.match_all(
            streams,
            target_date,
            progress_callback=stream_progress_callback,
            status_callback=status_callback,
        )

        # Purge stale cache entries at end of match
        matcher.purge_stale()

        return result

    def _build_epg_index(
        self,
        group,
        streams: list[dict],
        target_date: date,
        match_days_ahead: int,
        xtream_fallback: bool = False,
        xtream_cache_hours: int = 24,
    ):
        """Build a scoped EPGProgramIndex for EPG matching, or None if disabled.

        Gated on the per-group opt-in. For an opted-in group the result is never
        None (#1029): an index that could not be built carries ``unavailable``
        (no Dispatcharr connection, catalog fetch failed) so every linear stream
        is recorded as "guide could not be read" instead of falling back to the
        name path's skip; an index that was built and holds nothing is returned
        empty so each stream gets ``no_epg_channel`` (#877) as it would if any
        other stream had programmes.

        A raw M3U stream's tvg_id is usually a different namespace from EPG
        program tvg_ids, so we resolve each candidate stream to its EPG-source
        tvg_id via a cascade (direct tvg_id -> curated channel epg_data_id ->
        strict name match; see epg_resolver). This does NOT require the stream to
        be pre-built into an EPG-linked Dispatcharr channel. Programs are fetched
        by the resolved tvg_id but indexed by the stream tvg_id for matcher
        lookup.

        A stream with no tvg_id at all still goes through the channel and name
        steps (#1215): the resolver gives it the guide id they find as its key
        for this run, in place, so there is no early exit for a source whose
        streams carry none.
        """
        if not group.epg_match_enabled:
            return None

        from teamarr.consumers.matching.epg_index import EPGProgramIndex

        if not self._dispatcharr_client:
            return EPGProgramIndex({}, unavailable="no Dispatcharr connection")

        from datetime import datetime, time

        from teamarr.consumers.matching.epg_resolver import resolve_program_tvg_ids

        # Resolve stream tvg_ids -> EPG-source tvg_ids. Needs the EPGData catalog
        # (for direct + name matching) and the stream->channel map (for the
        # curated channel fallback). Fetched and indexed once per RUN, not per
        # group (#734).
        inputs = self._epg_resolution_inputs()
        if inputs is None:
            return EPGProgramIndex(
                {}, unavailable="the Dispatcharr guide catalog could not be read"
            )

        resolution, _stats = resolve_program_tvg_ids(
            streams,
            inputs.epg_data_list,
            inputs.stream_channels,
            active_source_ids=inputs.active_source_ids,
            channel_by_uuid=inputs.channel_by_uuid,
            own_source_id=inputs.own_source_id,
            catalog=inputs.catalog,
        )

        # Window mirrors the event match window so programs overlapping any
        # candidate event are indexed. The back edge is the same MATCH_WINDOW_DAYS
        # the name matcher uses (#744): one lookback for every match method,
        # hidden and hardcoded by design — this used to read the retired
        # event_match_days_back column and silently disagreed (7 vs 30).
        # Localize to the user's timezone before converting to UTC (to_utc
        # rejects naive datetimes).
        day_start = datetime.combine(target_date, time.min, tzinfo=get_user_timezone())
        window_start = to_utc(day_start - timedelta(days=MATCH_WINDOW_DAYS))
        window_end = to_utc(day_start + timedelta(days=match_days_ahead + 1))

        try:
            index = (
                EPGProgramIndex.build(
                    self._dispatcharr_client.epg,
                    resolution,
                    window_start,
                    window_end,
                    program_cache=getattr(self, "_epg_program_cache", None),
                )
                if resolution
                else EPGProgramIndex({})
            )
        except Exception as e:
            logger.warning("[EPG-MATCH] Failed to build EPG index for group %s: %s", group.id, e)
            index = EPGProgramIndex({}, unavailable=f"guide fetch failed: {e}")

        # Cascade layer 4 (epic crs): for streams the curated DP guide produced
        # NO programs for (unresolved, or resolved to an empty mirror channel),
        # fall back to the provider's OWN xmltv when the group's M3U account is
        # Xtream. Source-matched, so the stream tvg_id IS the guide channel id.
        # Opt-in via the global epg_xtream_fallback_enabled setting.
        if xtream_fallback:
            self._add_xtream_epg_fallback(
                index, group, streams, window_start, window_end, xtream_cache_hours
            )

        if not index:
            logger.info("[EPG-MATCH] group=%s no programs indexed (DP guide + xtream)", group.id)
            return index
        logger.info(
            "[EPG-MATCH] group=%s indexed %d programs across %d tvg_ids",
            group.id,
            index.program_count(),
            len(index.tvg_ids()),
        )
        return index

    def _epg_resolution_inputs(self) -> "_EpgResolutionInputs | None":
        """The run-invariant inputs to ``resolve_program_tvg_ids``, fetched once (#734).

        None when the Dispatcharr fetches fail — the caller then skips EPG
        matching for the group, exactly as it did when the fetch was inline.

        None of these depend on the group, but ``_build_epg_index`` runs per
        group, so every EPG-enabled source used to re-pay for all of them. On a
        real install that was ~2.6s of duplicate HTTP per group per run:
        ``get_epg_data_list`` is a single unpaginated response of every EPGData
        row Dispatcharr holds (50k+ on the profiled install, 1.5s), and
        ``get_channel_maps`` walks the whole channel list again (1.0s).

        Cached for the life of the processor, which is one generation run —
        ``process_all_groups`` clears it alongside ``_shared_events`` so a
        second run on the same instance re-fetches. A failure is NOT cached:
        one transient Dispatcharr blip must not disable EPG matching for every
        remaining group in the run.
        """
        cached = getattr(self, "_epg_inputs_cache", None)
        if cached is not None:
            return cached

        try:
            shared = dispatcharr_catalog_inputs(self)
            epg_data_list = shared.epg_data_list
            stream_channels = shared.stream_channels
            channel_by_uuid = shared.channel_by_uuid
        except Exception as e:
            logger.warning("[EPG-MATCH] Failed to load EPG resolution data: %s", e)
            return None

        # Direct/name matching must only use the ACTIVE imported EPG (curated
        # channel links are trusted regardless). _Teamarr (our own output) is
        # excluded so we never resolve a stream to our generated guide.
        active_source_ids = self._active_epg_source_ids()
        inputs = _EpgResolutionInputs(
            epg_data_list=epg_data_list,
            stream_channels=stream_channels,
            channel_by_uuid=channel_by_uuid,
            active_source_ids=active_source_ids,
            own_source_id=self._own_epg_source_id(),
            catalog=build_epg_catalog_index(epg_data_list, active_source_ids),
        )
        logger.info(
            "[EPG-MATCH] Loaded EPG resolution inputs for this run: "
            "%d EPGData rows, %d stream->channel entries",
            len(epg_data_list),
            len(stream_channels),
        )
        self._epg_inputs_cache = inputs
        return inputs

    def clear_epg_resolution_cache(self) -> None:
        """Release the shared catalogs, resolution inputs and programme caches."""
        self._epg_inputs_cache = None
        self._dispatcharr_catalog_cache = None
        self._epg_program_cache = None
        self._xtream_parse_cache = None

    @contextmanager
    def _epg_cache_scope(self) -> Iterator[None]:
        """Share EPG reads within one batch or preview, including on error paths."""
        self.clear_epg_resolution_cache()
        self._epg_program_cache = {}
        self._xtream_parse_cache = XtreamParseCache()
        try:
            yield
        finally:
            self.clear_epg_resolution_cache()

    def _own_epg_source_id(self) -> "int | None":
        """The app's OWN configured EPG-source id (``dispatcharr_epg_id`` setting).

        Resolved at runtime rather than assumed: name checks ("_Teamarr")
        silently miss installs whose source was renamed.
        """
        try:
            from teamarr.database.channels.settings_helpers import get_dispatcharr_settings

            with self._db_factory() as conn:
                return get_dispatcharr_settings(conn).get("epg_id")
        except Exception as e:
            logger.debug("[EPG-MATCH] could not resolve own epg_id setting: %s", e)
            return None

    def _active_epg_source_ids(self) -> set[int] | None:
        """Enabled EPG-source ids for name/direct matching (excludes _Teamarr).

        Returns None on failure so the resolver falls back to the full catalog
        rather than matching nothing.
        """
        try:
            sources = self._dispatcharr_client.client.paginated_get(
                "/api/epg/sources/", error_context="epg sources"
            )
        except Exception as e:
            logger.debug("[EPG-MATCH] active-source lookup failed: %s", e)
            return None
        active = {
            s["id"]
            for s in sources
            if s.get("id") is not None and s.get("is_active") and s.get("name") != "_Teamarr"
        }
        return active or None

    def _add_xtream_epg_fallback(
        self, index, group, streams, window_start, window_end, cache_hours: int = 24
    ) -> None:
        """Fill EPG-index gaps from the group's Xtream provider's own xmltv (crs).

        No-op unless the group's M3U account is an Xtream panel. Fetches the
        provider's xmltv.php (cached) only for stream tvg_ids the DP guide left
        without programs, and merges them in (the curated guide keeps priority).
        Best-effort: any failure leaves the DP-built index untouched.
        """
        from teamarr.consumers.matching.epg_xtream import (
            fetch_xtream_programs,
            is_xtream_account,
            xmltv_url,
        )

        account_id = getattr(group, "m3u_account_id", None)
        if not account_id:
            return
        try:
            resp = self._dispatcharr_client.client.get(f"/api/m3u/accounts/{account_id}/")
            account = resp.json() if resp is not None and resp.status_code == 200 else None
        except Exception as e:
            logger.debug("[XTREAM-EPG] group=%s account fetch failed: %s", group.id, e)
            return
        if account is None or not is_xtream_account(account):
            return

        already = set(index.tvg_ids())
        # A borrowed id (#1215) is the Dispatcharr guide's, not the provider's:
        # this fallback matches on the provider's own ids only.
        wanted = {
            s.get("tvg_id") for s in streams if s.get("tvg_id") and not s.get(BORROWED_TVG_ID_KEY)
        } - already
        if not wanted:
            return

        url = xmltv_url(account)
        if url is None:
            # Unreachable in practice — account already passed is_xtream_account,
            # which is xmltv_url's own precondition. Guard keeps the type sound.
            return
        programs = fetch_xtream_programs(
            url,
            cache_key=f"acct{account_id}",
            wanted_tvg_ids=wanted,
            window_start=window_start,
            window_end=window_end,
            ttl_seconds=max(1, cache_hours) * 3600,
            parse_cache=getattr(self, "_xtream_parse_cache", None),
        )
        if programs:
            added = index.merge(programs)
            logger.info(
                "[XTREAM-EPG] group=%s account=%s filled %d tvg_ids (%d programs) "
                "from provider xmltv for %d DP-unmatched streams",
                group.id,
                account_id,
                len(programs),
                added,
                len(wanted),
            )

    def _load_sport_durations_cached(self) -> dict[str, float]:
        """Load sport durations (cached for reuse within a run)."""
        if not hasattr(self, "_sport_durations_cache"):
            with self._db_factory() as conn:
                self._sport_durations_cache = self._load_sport_durations(conn)
        return self._sport_durations_cache

    def _build_matched_stream_list(
        self,
        streams: list[dict],
        match_result: BatchMatchResult,
        stream_timezone: str | None = None,
    ) -> list[dict]:
        """Build list of matched streams with their events.

        Returns list of dicts with 'stream' and 'event' keys.
        Also applies UFC segment expansion to create separate channels per segment.

        Args:
            streams: List of stream dicts
            match_result: Result from matcher
            stream_timezone: Group-configured timezone for stream time interpretation
        """
        # Look up by stream ID first: identically named streams (same provider,
        # multiple M3U logins) collapse in a name-keyed dict, silently dropping
        # all but one stream per name (#264). Name lookup is only a fallback.
        stream_by_id = {s["id"]: s for s in streams if s.get("id") is not None}
        stream_by_name = {s["name"]: s for s in streams}

        matched = []
        for result in match_result.results:
            if result.matched and result.included and result.event:
                stream = stream_by_id.get(result.stream_id) or stream_by_name.get(
                    result.stream_name
                )
                if stream:
                    matched.append(
                        {
                            "stream": stream,
                            "event": result.event,
                            "card_segment": result.card_segment,  # UFC segment from classifier
                            "feed_hint": result.feed_hint,  # "home", "away", or None
                            # TEAM_ONLY (#489): which event side the branded team
                            # is — persisted per-stream as feed_team_id so
                            # team_feed ordering rules see team streams.
                            "matched_side": result.matched_side,
                            "match_type": (
                                "team" if result.category == StreamCategory.TEAM_ONLY else "event"
                            ),
                            # How the stream matched ('epg', 'fuzzy', …) for the
                            # epg_match stream-ordering rule.
                            "match_method": (
                                result.match_method.value if result.match_method else None
                            ),
                            # EPG time-windowing (183.5): program broadcast slot for
                            # MatchMethod.EPG matches; None for name matches (full-life).
                            "epg_program_start": result.epg_program_start,
                            "epg_program_end": result.epg_program_end,
                            # Programme title|sub_title: exception keywords are
                            # checked against it after the stream name (#829).
                            "epg_program_title": result.epg_program_title,
                            # The stream's own date/time/tz as the classifier
                            # read them (#245): racing session binding falls
                            # back to the timestamp when the name carries no
                            # session word.
                            "stream_date": result.extracted_date,
                            "stream_time": result.extracted_time,
                            "stream_tz": result.extracted_tz,
                        }
                    )

        # Apply UFC segment expansion
        # This splits UFC streams into separate segment channels
        matched = self._expand_mma_segments(matched, stream_timezone)

        # Apply racing session expansion
        # This splits racing streams into separate per-session channels
        matched = self._expand_racing_segments(matched, stream_timezone)

        return matched

    def _resolve_feed_teams(
        self,
        matched_streams: list[dict],
        detect_team_names: bool,
        separation_enabled: bool,
        separation_sports: list[str] | None = None,
        disabled_leagues: set[str] | None = None,
        broadcaster_rules: list | None = None,
    ) -> list[dict]:
        """Resolve feed hints to actual teams (Phase 2 feed separation).

        For each matched stream, in precedence order:
        - feed_hint="home"/"away" (explicit HOME/AWAY term) → that side's team
        - matched_side + detect_team_names → that side's team. Set only by
          TEAM_ONLY matches (#489), where the stream name IS a team name —
          the match itself is the feed signal, no rescanning needed (#559).
        - No hint → the user's broadcaster teams (#1172): a channel text
          mapped to a team that is one of this game's two sides. For a
          network the provider's list leaves out and whose name carries no
          team ('Space City Home Network' on a Rockets road game), and
          ahead of that list because a row is the user's own statement
        - Still nothing → match the stream's identifiers against the event's
          home/away-market broadcast names (ESPN broadcasts[].market:
          'Brewers.TV' → away, 'YES' → home) — catches team-branded and
          regional channels no term list or team name covers (#343)
        - Still nothing + detect_team_names → scan the identifiers for team
          name/short_name in a feed-specific context
        - No match → feed_team = None (normal channel)

        Identifiers checked, in order: stream name, tvg-id, tvg-name (#489) —
        a stream whose tvg-id is 'Brewers.TV' is the Brewers feed even when
        the display name alone gives no signal.

        Identification is decoupled from feed separation (#527): resolution
        always runs and the result always lands in 'stream_feed_team' (per-
        stream feed_team_id → team_feed/not_team_feed ordering rules). The
        channel-level 'feed_team' key — which splits channels per feed and
        keys tvg_ids/naming — is populated only when separation_enabled.

        Args:
            matched_streams: List of matched stream dicts with 'event', 'stream', 'feed_hint'
            detect_team_names: Whether to scan stream names for team name patterns
            separation_enabled: Whether resolved teams also create feed-separated
                channels (feed_separation.enabled master toggle)
            separation_sports: Sport codes the split applies to (#732). Empty or
                None means every sport — the pre-#732 behavior, and what
                existing installs upgrade to. Narrows the master toggle only;
                it can never turn separation on where the toggle is off.
            disabled_leagues: League codes whose per-league override disables
                separation (#862).
            broadcaster_rules: ``load_broadcaster_rules`` output (#1172); None
                or empty skips that step.
        """
        for entry in matched_streams:
            event = entry.get("event")
            feed_hint = entry.get("feed_hint")
            matched_side = entry.get("matched_side")
            feed_team = None
            source = feed_hint

            if event and feed_hint == "home":
                feed_team = event.home_team
            elif event and feed_hint == "away":
                feed_team = event.away_team
            elif event and detect_team_names and matched_side == "home":
                feed_team = event.home_team
                source = "matched_side"
            elif event and detect_team_names and matched_side == "away":
                feed_team = event.away_team
                source = "matched_side"
            elif event and not feed_hint:
                stream = entry["stream"]
                candidates: list[str] = []
                for key in ("name", "tvg_id", "tvg_name"):
                    value = stream.get(key)
                    if value and value.lower() not in candidates:
                        candidates.append(value.lower())
                # The user's own statement is asked before the provider's
                # listing (#1172). The listing is matched loosely by name and
                # can point the wrong way: "Sportsnet", Toronto's home
                # broadcaster, is found inside "Detroit SportsNet", which
                # marked the Tigers' network as the Blue Jays' home feed on
                # every Tigers visit. A row binds only when its team is a
                # side of this event, so it cannot outvote the listing in a
                # game it knows nothing about.
                if broadcaster_rules:
                    feed_team = self._detect_feed_from_broadcaster_teams(
                        candidates, event, broadcaster_rules
                    )
                    if feed_team:
                        source = "broadcaster_team"
                if feed_team is None:
                    for text in candidates:
                        feed_team = self._detect_feed_from_broadcast_markets(text, event)
                        if feed_team:
                            source = "broadcast_market"
                            break
                if feed_team is None and detect_team_names:
                    for text in candidates:
                        feed_team = self._detect_team_in_stream_name(
                            text, event.home_team, event.away_team
                        )
                        if feed_team:
                            source = "team_name_detect"
                            break

            splits = separation_enabled and _separation_applies(
                event, separation_sports, disabled_leagues
            )

            entry["stream_feed_team"] = feed_team
            entry["feed_team"] = feed_team if splits else None

            if feed_team:
                # Per stream, so DEBUG (#1344): INFO is per run and per source.
                logger.debug(
                    "[FEED] Stream '%s' → feed_team=%s (hint=%s, separation=%s)",
                    entry["stream"]["name"][:50],
                    feed_team.name,
                    source,
                    "on" if splits else "off",
                )

        return matched_streams

    @staticmethod
    def _entry_event_id(entry: dict) -> str | None:
        """Channel-identity event id for a matched entry (segment-aware)."""
        event = entry.get("event")
        if event is None or not hasattr(event, "id"):
            return None
        segment = entry.get("segment")
        return f"{event.id}-{segment}" if segment else str(event.id)

    def _drop_unlabelled_feed_streams(
        self,
        matched_streams: list[dict],
        conn: Connection,
        separation_sports: list[str] | None,
        disabled_leagues: set[str] | None,
    ) -> tuple[list[dict], list[dict], set[str]]:
        """Apply the 'ignore' policy for streams of unknown feed side (#828).

        With feed separation on, a game whose provider labels some streams
        home/away and leaves others bare ends up as three channels: the two
        feeds and a third holding everything unlabelled. Under 'ignore' the
        unlabelled streams are skipped for any game that has a separated feed.

        A game "has a separated feed" when a stream in this batch resolved to
        a feed team, or a feed channel for it already exists — from any source
        group, since a game's feeds and its bare streams often come from
        different sources. A game with no feed anywhere is untouched, so the
        policy can never leave a game without a channel. Nothing is assigned
        to a side: unknown stays unknown.

        Returns (kept, dropped, labelled_event_ids).
        """
        from teamarr.database.channels.crud import get_feed_separated_event_ids

        labelled = {
            eid
            for entry in matched_streams
            if entry.get("feed_team") is not None and (eid := self._entry_event_id(entry))
        }
        labelled |= get_feed_separated_event_ids(conn)
        if not labelled:
            return matched_streams, [], labelled

        kept: list[dict] = []
        dropped: list[dict] = []
        for entry in matched_streams:
            if (
                entry.get("feed_team") is None
                and self._entry_event_id(entry) in labelled
                and _separation_applies(entry.get("event"), separation_sports, disabled_leagues)
            ):
                dropped.append(entry)
            else:
                kept.append(entry)
        return kept, dropped, labelled

    def _cleanup_unlabelled_feed_channels(
        self, group: EventEPGGroup, conn: Connection, labelled_event_ids: set[str]
    ) -> int:
        """Remove this group's unlabelled channel for games that have feeds (#828).

        The streams it held are skipped under 'ignore', but cleanup only
        detaches streams that are missing or rotated, so without this the
        third channel would sit there until its event ended.
        """
        from teamarr.database.channels import get_managed_channels_for_group

        if not labelled_event_ids:
            return 0
        stale = [
            ch
            for ch in get_managed_channels_for_group(conn, group.id)
            if not getattr(ch, "feed_team_id", None) and ch.event_id in labelled_event_ids
        ]
        if not stale:
            return 0
        lifecycle_service = self._get_lifecycle_service()
        deleted = 0
        for channel in stale:
            if lifecycle_service.delete_managed_channel(
                conn, channel.id, reason="unlabelled_feed_ignored"
            ):
                deleted += 1
                logger.info(
                    "[FEED] Removed unlabelled channel '%s' (event_id=%s) — the game has "
                    "separated feeds and unlabelled streams are set to be ignored",
                    channel.channel_name,
                    channel.event_id,
                )
        return deleted

    def _cleanup_feed_separated_channels(
        self,
        group: EventEPGGroup,
        conn: Connection,
        passed_event_ids: set[str],
        separated_event_ids: set[str] | None = None,
    ) -> int:
        """Reclaim feed-separated channels that are no longer eligible to be split (#672).

        Ineligibility has two causes and one symptom. Turning off
        ``feed_separation.enabled``, or dropping an event's sport from
        ``feed_separation.sports`` (#732), both make ``_resolve_feed_teams``
        stop populating ``feed_team``, so every lookup for that event carries
        ``feed_team_id=None``. ``find_existing_channel`` then constrains on
        ``feed_team_id IS NULL`` and matches (or creates) the base channel —
        the rows already carrying a feed team are never returned, so they are
        never synced, never renamed and never deleted. They sat beside a
        freshly created duplicate base channel until their scheduled deletion,
        consuming the numbers of their feed block the whole time.

        Narrowing the sport list is therefore the same bug as #672 in a
        different disguise, which is why this runs every pass on the events
        that lost eligibility rather than only when the master toggle is off.

        Scoped to events that survived the team filter this run, so every
        deleted feed channel has a base channel to land on in the same pass —
        feed channels for events not matched today keep their normal
        end-of-event deletion rather than being dropped mid-broadcast.

        Args:
            group: The event group being processed
            conn: Database connection
            passed_event_ids: Segment-aware event IDs that passed team filtering
            separated_event_ids: Of those, the IDs still eligible for splitting
                this run. None or empty means none are — the master toggle is
                off, which is the original #672 case.

        Returns:
            Number of channels deleted.
        """
        from teamarr.database.channels import get_managed_channels_for_group

        if not passed_event_ids:
            return 0

        still_separated = separated_event_ids or set()
        reclaimable = [
            ch
            for ch in get_managed_channels_for_group(conn, group.id)
            if getattr(ch, "feed_team_id", None)
            and ch.event_id in passed_event_ids
            and ch.event_id not in still_separated
        ]
        if not reclaimable:
            return 0

        # Built lazily: constructing the lifecycle service scans Dispatcharr for
        # externally occupied numbers, which is wasted work on the overwhelmingly
        # common run where the toggle is off and no feed channels are left.
        lifecycle_service = self._get_lifecycle_service()

        deleted = 0
        for channel in reclaimable:
            if lifecycle_service.delete_managed_channel(
                conn, channel.id, reason="feed_separation_disabled"
            ):
                deleted += 1
                logger.info(
                    "[FEED] Reclaimed feed channel '%s' (event_id=%s, feed_team_id=%s) "
                    "— feed separation no longer applies",
                    channel.channel_name,
                    channel.event_id,
                    channel.feed_team_id,
                )

        return deleted

    @staticmethod
    def _broadcast_name_in_stream(name_norm: str, stream_norm: str) -> bool:
        """Fuzzy-tolerant presence check for a normalized broadcast name in
        a normalized stream name (#343). Stream names rarely quote the ESPN
        listing verbatim, so three tiers:

        1. Exact normalized phrase (word-boundary) — punctuation/case
           variants ('Brewers.TV' ↔ 'BREWERS TV'); the ONLY tier for short
           single-token names ('YES'), which fuzzier tiers would over-match.
        2. Collapsed substring (≥5 chars) — run-together forms ('BrewersTV').
        3. Token window for multi-word names — each name token must match
           the aligned stream token exactly, by prefix ('WI' ↔ 'Wisconsin'),
           or fuzzily (rapidfuzz ratio ≥ 80 for tokens ≥ 4 chars): covers
           abbreviated/near-miss forms ('Bally Sports WI').
        """
        import re

        if not name_norm:
            return False
        if re.search(rf"\b{re.escape(name_norm)}\b", stream_norm):
            return True
        collapsed = name_norm.replace(" ", "")
        if len(collapsed) >= 5 and collapsed in stream_norm.replace(" ", ""):
            return True

        name_tokens = name_norm.split()
        if len(name_tokens) < 2:
            return False
        stream_tokens = stream_norm.split()
        n = len(name_tokens)
        return any(
            all(
                StreamMatching._broadcast_tokens_match(nt, st)
                for nt, st in zip(name_tokens, stream_tokens[i : i + n], strict=True)
            )
            for i in range(len(stream_tokens) - n + 1)
        )

    @staticmethod
    def _broadcast_tokens_match(a: str, b: str) -> bool:
        """Single-token equivalence for the broadcast token window."""
        from rapidfuzz import fuzz

        if a == b:
            return True
        if len(a) >= 2 and len(b) >= 2 and (a.startswith(b) or b.startswith(a)):
            return True
        return len(a) >= 4 and len(b) >= 4 and fuzz.ratio(a, b) >= 80

    @staticmethod
    def _detect_feed_from_broadcast_markets(stream_name_lower: str, event):
        """Match the stream name against the event's home/away-market
        broadcast names (ESPN broadcasts[].market, #343).

        Matching is fuzzy-tolerant (see _broadcast_name_in_stream) since
        stream names rarely quote the listing verbatim. 'national' names
        never make a team feed; a stream matching BOTH sides' names is
        ambiguous and stays a normal channel. Names shorter than 3
        characters are skipped (false-positive guard, same threshold as
        team abbreviations).
        """
        from teamarr.utilities.fuzzy_match import normalize_text

        markets = getattr(event, "broadcast_markets", None) or {}
        if not markets:
            return None
        stream_norm = normalize_text(stream_name_lower)
        # A broadcaster named like its team is the matchup word once
        # normalised ("Jazz+" -> "jazz", #1144): the fuzzy tiers found it in
        # "Grizzlies vs Jazz" and claimed BOTH sides' In-Arena streams for the
        # Jazz. Such a name is evidence only when the stream spells it
        # verbatim, distinguishing mark included. Measured over 80 home/away
        # broadcaster names across four leagues: 3 collide, all "Jazz+".
        team_surfaces = {
            normalize_text(surface)
            for team in (event.home_team, event.away_team)
            for surface in (
                getattr(team, "name", None),
                getattr(team, "short_name", None),
                getattr(team, "location", None),
                getattr(team, "abbreviation", None),
            )
            if surface
        }
        matched_sides: set[str] = set()
        for name, market in markets.items():
            if market not in ("home", "away"):
                continue
            name_norm = normalize_text(name)
            if len(name_norm) < 3:
                continue
            if name_norm in team_surfaces:
                raw = name.lower()
                if raw != name_norm and raw in stream_name_lower:
                    matched_sides.add(market)
                continue
            if StreamMatching._broadcast_name_in_stream(name_norm, stream_norm):
                matched_sides.add(market)

        if matched_sides == {"home"}:
            return event.home_team
        if matched_sides == {"away"}:
            return event.away_team
        return None

    @staticmethod
    def _detect_feed_from_broadcaster_teams(candidates: list[str], event, rules: list):
        """Name the feed from the user's broadcaster teams (#1172).

        A rule speaks when its text is found in one of the stream's
        identifiers (name, tvg-id, tvg-name; the same tolerant comparison
        the provider's broadcaster names get) AND one of its teams is a
        side of this event. The second half is what keeps the table from
        deciding anything about which game a stream carries: a Rockets
        channel on a game the Rockets are not in says nothing.

        Both sides named — one network mapped to both teams, or two rules
        pointing opposite ways — is ambiguous and stays a normal stream,
        as with the provider's list.
        """
        from teamarr.utilities.fuzzy_match import normalize_text

        home, away = getattr(event, "home_team", None), getattr(event, "away_team", None)
        sport = getattr(event, "sport", None)
        provider = getattr(event, "provider", None)
        normalized = [normalize_text(text) for text in candidates]
        sides: set[str] = set()
        for rule in rules:
            if not any(
                StreamMatching._broadcast_name_in_stream(rule.text_norm, text)
                for text in normalized
            ):
                continue
            if home is not None and rule.selects(provider, sport, getattr(home, "id", None)):
                sides.add("home")
            if away is not None and rule.selects(provider, sport, getattr(away, "id", None)):
                sides.add("away")
        if sides == {"home"}:
            return home
        if sides == {"away"}:
            return away
        return None

    @staticmethod
    def _detect_team_in_stream_name(stream_name_lower: str, home_team, away_team):
        """Detect team-specific feed by looking for feed indicator patterns.

        Only matches when a team name appears in a feed-specific context:
        - In parentheses: "Game Title (Penguins)", "(Penguins Feed)" or
          "(Penguins In-Arena)" (#1128)
        - With feed keyword: "Penguins Feed", "Penguins Broadcast",
          "Penguins In-Arena"
        - With home/away: "Penguins Home", "Home Penguins"
        - Team-branded channel token: "Penguins.TV", "Penguins.US" (#343)

        Does NOT match team names that just appear in a matchup title like
        "Penguins vs Jets" — that's a shared feed, not team-specific.
        """
        import re

        def _get_candidates(t) -> list[str]:
            c = [t.name.lower()]
            if t.short_name and t.short_name.lower() != t.name.lower():
                c.append(t.short_name.lower())
            if t.abbreviation and len(t.abbreviation) >= 3:
                c.append(t.abbreviation.lower())
            return c

        home_candidates = _get_candidates(home_team)
        away_candidates = _get_candidates(away_team)

        for team, candidates, other_candidates in [
            (home_team, home_candidates, away_candidates),
            (away_team, away_candidates, home_candidates),
        ]:
            for candidate in candidates:
                esc = re.escape(candidate)
                # Team in parentheses: "(Penguins)", "(Penguins Feed)" or
                # "(Penguins In-Arena)" (#1128)
                if re.search(rf"\(\s*{esc}(?:\s+(?:feed|in[-\s]?arena))?\s*\)", stream_name_lower):
                    return team

                patterns = [
                    rf"\b{esc}\s+(?:feed|broadcast|in[-\s]?arena)\b",
                    rf"\b(?:feed|broadcast|in[-\s]?arena)[:\s]+{esc}\b",
                    rf"\b{esc}\s+(?:home|away)\b",
                    rf"\b(?:home|away)\s+{esc}\b",
                    # Team-branded channel token: "Brewers.TV" / "Brewers TV"
                    # / "BrewersTV" (#343)
                    rf"\b{esc}[.\s]?tv\b",
                    # Domain-style token: "Brewers.US", "Brewers.Live". DOT
                    # form with whitelisted TLDs only — a spaced variant
                    # would false-positive on matchup connectors ("Brewers
                    # vs Cubs") and an open [a-z]+ suffix on dot-separated
                    # stream names ("MLB.Brewers.Cubs.720p").
                    rf"\b{esc}\.(?:us|com|net|org|live|io|app|stream)\b",
                ]

                for pattern in patterns:
                    for match in re.finditer(pattern, stream_name_lower):
                        remainder = stream_name_lower[match.end() :]

                        # Skip when the opposing team is named *after* the feed
                        # keyword — that's a shared matchup feed ("4K FEED A B"),
                        # not a team-specific feed.
                        other_team_after = any(
                            re.search(rf"\b{re.escape(other)}\b", remainder)
                            for other in other_candidates
                        )

                        if not other_team_after:
                            return team

        return None

    def _expand_mma_segments(
        self, matched_streams: list[dict], stream_timezone: str | None = None
    ) -> list[dict]:
        """Expand UFC streams into segment-based channels.

        Groups UFC streams by detected segment (early_prelims, prelims, main_card)
        and creates separate channel entries for each. Non-UFC streams pass through.

        Args:
            matched_streams: List of {'stream': ..., 'event': ...} dicts
            stream_timezone: Group-configured timezone for stream time interpretation

        Returns:
            Expanded list with UFC streams grouped by segment
        """
        from teamarr.consumers.mma_segments import expand_mma_segments

        sport_durations = self._load_sport_durations_cached()
        return expand_mma_segments(matched_streams, sport_durations, stream_timezone)

    def _expand_racing_segments(
        self, matched_streams: list[dict], stream_timezone: str | None = None
    ) -> list[dict]:
        """Expand racing streams into session-based channels.

        Splits each matched racing stream into one entry per race-weekend
        session (Practice 1, Qualifying, Race, ...) using ESPN session data.
        Non-racing streams pass through.

        Args:
            matched_streams: List of {'stream': ..., 'event': ...} dicts

        Returns:
            Expanded list with racing streams split by session
        """
        from teamarr.consumers.racing_segments import expand_racing_segments

        sport_durations = self._load_sport_durations_cached()
        return expand_racing_segments(matched_streams, sport_durations, stream_timezone)

    def _enrich_matched_events(self, matched_streams: list[dict], conn: Connection) -> list[dict]:
        """Refresh events in the lifecycle window or with a still-open channel.

        Fetches fresh event data from summary endpoint for each matched event.
        This ensures lifecycle filtering uses current final status, not stale
        cached status from scoreboard/schedule.

        Args:
            matched_streams: List of {'stream': ..., 'event': ...} dicts

        Returns:
            Same list with events replaced by enriched versions
        """
        if not matched_streams:
            return matched_streams

        # Refresh each unique event once, in parallel. The service coalesces
        # repeated refreshes of the same event within a run (single-flight in
        # get_event), so this is safe across threads — the dedupe here just
        # avoids queueing redundant no-op calls.
        from concurrent.futures import ThreadPoolExecutor

        lifecycle = self._get_lifecycle_service()
        now = now_user()
        open_events = None
        unique_events = {}
        checked = set()
        for match in matched_streams:
            event = match.get("event")
            if not event:
                continue
            key = (event.league, event.id)
            segment = match.get("segment")
            if key in unique_events or (key, segment) in checked:
                continue
            checked.add((key, segment))
            template = lifecycle._resolve_event_template(conn, event, None)
            if lifecycle._timing_manager.window_exclusion(
                event, template_duration_override(template), segment, now
            ):
                if open_events is None:
                    # Open channels may originate in another group. Strip only
                    # a known segment suffix; provider event ids can contain '-'.
                    open_events = {
                        (provider, eid.removesuffix(f"-{seg}") if seg else eid)
                        for provider, eid, seg in conn.execute(
                            "SELECT event_provider, event_id, segment FROM managed_channels "
                            "WHERE deleted_at IS NULL"
                        )
                    }
                if (event.provider, event.id) not in open_events and (
                    not segment or (event.provider, f"{event.id}-{segment}") not in open_events
                ):
                    continue
            unique_events[key] = event

        refreshed_by_key = {}
        if unique_events:
            workers = min(10, len(unique_events))
            refresh_event = carry_attempt_context(
                carry_log_context(carry_source_timing(self._service.refresh_event_status))
            )
            with ThreadPoolExecutor(max_workers=workers) as executor:
                for key, refreshed in zip(
                    unique_events.keys(),
                    executor.map(refresh_event, unique_events.values()),
                    strict=True,
                ):
                    old = unique_events[key]
                    old_status = old.status.state if old.status else "N/A"
                    new_status = refreshed.status.state if refreshed.status else "N/A"
                    if old_status != new_status:
                        logger.debug(
                            "[ENRICH] event=%s status changed: %s → %s",
                            old.id,
                            old_status,
                            new_status,
                        )
                    refreshed_by_key[key] = refreshed

        enriched = []
        for match in matched_streams:
            event = match.get("event")
            if event:
                # Preserve all keys (including segment info for UFC)
                enriched_match = dict(match)
                enriched_match["event"] = refreshed_by_key.get((event.league, event.id), event)
                enriched.append(enriched_match)
            else:
                enriched.append(match)

        logger.debug("[EVENT_EPG] Enriched %d unique events", len(unique_events))
        return enriched

    def _sort_matched_streams(
        self,
        matched_streams: list[dict],
        sort_order: str = "sport_league_time",
    ) -> list[dict]:
        """Sort matched streams by sport → league → time → event_id.

        Fixed sort order in v59 — always sport_league_time.
        The sort_order parameter is kept for API compatibility but ignored.

        Args:
            matched_streams: List of {'stream': ..., 'event': ...} dicts
            sort_order: Ignored (always sport_league_time)

        Returns:
            Sorted list of matched streams
        """
        if not matched_streams:
            return matched_streams

        max_time = datetime.max.replace(tzinfo=None)

        def sort_key(m: dict):
            event = m.get("event")
            if not event:
                return ("zzz", "zzz", max_time, "")
            sport = event.sport.lower() if event.sport else "zzz"
            league = event.league.lower() if event.league else "zzz"
            start = event.start_time
            if start and start.tzinfo:
                start = start.replace(tzinfo=None)
            event_id = str(getattr(event, "id", ""))
            return (sport, league, start or max_time, event_id)

        return sorted(matched_streams, key=sort_key)
