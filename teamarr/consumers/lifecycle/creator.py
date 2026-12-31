"""Channel creation path — matched-stream processing and duplicate handling.

`process_matched_streams` is the per-run driver: it walks the matched streams,
applies timing/keyword gates, dispatches duplicates to the effective mode
(consolidate/separate/ignore) via `_handle_existing_channel`, and creates new
channels via `_create_channel`.
"""

import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from sqlite3 import Connection
from typing import Any

from teamarr.core import Event
from teamarr.database.channels import ManagedChannel
from teamarr.utilities.broadcasts import has_local_broadcast
from teamarr.utilities.playoffs import event_block_season
from teamarr.utilities.sports import template_duration_override

from ._host import _LifecycleHost
from .feed_side import resolve_feed_side
from .stream_profiles import resolve_stream_profile_for_group
from .timing import (
    compute_stream_window,
    is_channel_event_live,
    is_stream_in_window,
    live_pin_enabled,
)
from .types import (
    ChannelCreationResult,
    StreamProcessResult,
    generate_event_tvg_id,
)

logger = logging.getLogger(__name__)


@dataclass
class PendingStreamPush:
    remote_streams: tuple[int, ...] | None = None
    added_streams: dict[int, str] = field(default_factory=dict)
    drifted_streams: set[int] = field(default_factory=set)


class ChannelCreator(_LifecycleHost):
    """Creates channels from matched streams and handles duplicate modes.

    Mixin for ChannelLifecycleService — relies on the coordinator's managers,
    lock, timing manager, dynamic resolver and helper methods.
    """

    _settings_synced_ids: set[int]
    _pending_stream_pushes: dict[int, PendingStreamPush]

    def process_matched_streams(
        self,
        matched_streams: list[dict],
        group_config: dict,
        template: dict | None = None,
    ) -> StreamProcessResult:
        """Process matched streams and create/update channels as needed.

        Handles all three duplicate modes:
        - consolidate: All streams for same event → one channel
        - separate: Each stream → its own channel
        - ignore: First stream wins, skip duplicates

        Args:
            matched_streams: List of dicts with 'stream', 'event' keys
            group_config: Event EPG group configuration
            template: Optional template for channel naming

        Returns:
            StreamProcessResult with created, existing, skipped, errors
        """
        from teamarr.database.channels import (
            find_existing_channel,
            log_channel_history,
        )

        result = StreamProcessResult()
        failures_before = self._dispatcharr_failure_count
        drift_before = self._stream_drift_fix_count

        # Clear logo cache at start of batch to avoid stale references
        # Logos may have been deleted/changed in Dispatcharr since last run
        if self._logo_manager:
            self._logo_manager.clear_cache()

        try:
            with self._db_factory() as conn:
                # Initialize dynamic resolver for this batch
                self._dynamic_resolver.initialize(self._db_factory, conn)

                # Global consolidation mode (v59) replaces per-group duplicate_event_handling
                from teamarr.database.channel_numbers import get_global_consolidation_mode

                duplicate_mode = get_global_consolidation_mode(conn)

                from teamarr.database.channels import keyword_display_value

                # Profile IDs from global settings (per-league overrides below)
                from teamarr.database.settings import (
                    get_dispatcharr_settings,
                    get_feed_separation_settings,
                )

                dispatcharr_settings = get_dispatcharr_settings(conn)

                # EPG stream time-windowing buffers (183.5) — global pre-attach /
                # post-detach minutes applied to a matched EPG program slot.
                _buf_row = conn.execute(
                    "SELECT epg_stream_pre_buffer_minutes, epg_stream_post_buffer_minutes "
                    "FROM settings WHERE id = 1"
                ).fetchone()
                epg_pre_buffer = _buf_row["epg_stream_pre_buffer_minutes"] if _buf_row else 60
                epg_post_buffer = _buf_row["epg_stream_post_buffer_minutes"] if _buf_row else 60

                # Feed separation settings for channel naming
                feed_settings = get_feed_separation_settings(conn)
                feed_label_style = feed_settings.label_style if feed_settings.enabled else None

                # Channel group defaults from global settings (per-league overrides in event loop)
                static_channel_group_id = dispatcharr_settings.default_channel_group_id
                channel_group_mode = dispatcharr_settings.default_channel_group_mode or "static"
                raw_profile_ids = dispatcharr_settings.default_channel_profile_ids
                untagged_keyword_label = dispatcharr_settings.untagged_keyword_label

                # Load per-league subscription configs for override
                from teamarr.database.subscription import get_league_configs

                league_configs = {lc.league_code: lc for lc in get_league_configs(conn)}
                self._league_configs = league_configs

                # Pinned blocks, for the channel group a block may carry (#950)
                from teamarr.database.channel_numbers import _default_lane
                from teamarr.database.numbering_exceptions import LaneResolver

                self._lane_resolver = LaneResolver.load(conn, _default_lane(conn))

                default_stream_profile_id = dispatcharr_settings.default_stream_profile_id

                ordering_cache: dict = {}
                for matched in matched_streams:
                    try:
                        stream = matched.get("stream", {})
                        event = matched.get("event")

                        if not event:
                            result.errors.append(
                                {
                                    "stream": stream.get("name", "Unknown"),
                                    "error": "No event data",
                                }
                            )
                            continue

                        event_id = event.id
                        event_provider = getattr(event, "provider", "espn")
                        stream_name = stream.get("name", "")
                        stream_id = stream.get("id")
                        stream_profile_id = resolve_stream_profile_for_group(
                            conn, default_stream_profile_id, stream.get("dp_channel_group_id")
                        )

                        # UFC segment support: extract segment info if present
                        segment = matched.get("segment")  # e.g., "prelims", "main_card"
                        segment_display = matched.get("segment_display", "")
                        segment_start = matched.get("segment_start")  # Segment-specific start time
                        # For channel lookup/creation, use segment-aware event_id
                        # This treats each segment as a separate "sub-event"
                        effective_event_id = f"{event_id}-{segment}" if segment else event_id

                        # Feed team separation: extract resolved feed team
                        feed_team = matched.get("feed_team")
                        feed_team_id = feed_team.id if feed_team else None

                        # Per-stream resolved team (#489/#527) for team_feed/
                        # not_team_feed ordering rules. Reads stream_feed_team —
                        # populated even when feed separation is off; for
                        # TEAM_ONLY streams fall back to the matched side's
                        # team. Distinct from feed_team_id above: this is only
                        # persisted on the stream row and never creates
                        # feed-separated channels.
                        stream_feed_team = matched.get("stream_feed_team")
                        stream_feed_team_id = stream_feed_team.id if stream_feed_team else None
                        if stream_feed_team_id is None:
                            side = matched.get("matched_side")
                            if side == "home" and event.home_team:
                                stream_feed_team_id = event.home_team.id
                            elif side == "away" and event.away_team:
                                stream_feed_team_id = event.away_team.id

                        # Which side that feed is (#533). Tri-state: 'home',
                        # 'away', or None = UNKNOWN. Resolved here because the
                        # event is in scope; persisted so ordering rules read
                        # it as a lookup instead of re-deriving. None is never
                        # written — an unknown row stays NULL.
                        stream_feed_side = resolve_feed_side(
                            event,
                            feed_hint=matched.get("feed_hint"),
                            matched_side=matched.get("matched_side"),
                            feed_team_id=stream_feed_team_id,
                        )

                        # Stream type tag ('event' or 'team') for ordering rules
                        match_type = matched.get("match_type", "event")
                        # How the stream matched ('epg', 'fuzzy', …) for the
                        # epg_match ordering rule.
                        match_method = matched.get("match_method")
                        # EPG matches: the programme's title|sub_title, which
                        # exception keywords also read (#829).
                        epg_program_title = matched.get("epg_program_title")

                        # Time-windowed membership (183.5): for EPG-matched linear
                        # streams, derive attach/detach from the program slot +/-
                        # buffers. None for name matches → full-life membership.
                        attach_at, detach_at = compute_stream_window(
                            matched.get("epg_program_start"),
                            matched.get("epg_program_end"),
                            epg_pre_buffer,
                            epg_post_buffer,
                        )
                        if attach_at is not None:
                            # Diagnostic for time-shared EPG streams: the window
                            # that gates whether this stream is live right now.
                            logger.debug(
                                "[EPG_WINDOW] stream='%s' event=%s window=[%s .. %s] "
                                "(pre=%dm post=%dm)",
                                stream_name[:32],
                                event_id,
                                attach_at,
                                detach_at,
                                epg_pre_buffer,
                                epg_post_buffer,
                            )

                        # Check if event should be excluded based on timing
                        logger.debug(
                            "[LIFECYCLE] Checking stream '%s' for event %s (status=%s)",
                            stream_name[:40],
                            event_id,
                            event.status.state if event.status else "N/A",
                        )
                        # Resolve the event's template BEFORE the timing gate:
                        # its custom duration (#946) widens the delete
                        # threshold, so without it an endurance race with an
                        # 11h template is judged "past" at the 2:45 mark.
                        event_template = self._resolve_event_template(conn, event, template)
                        if event_template is None:
                            # No event template covers this league or sport, so
                            # event channels were not asked for here (#1061).
                            # The match has already fed the managed team
                            # channels upstream; nothing to build on this side.
                            from teamarr.consumers.matching.result import (
                                EXCLUDED_DISPLAY,
                                ExcludedReason,
                            )

                            result.excluded.append(
                                {
                                    "stream": stream_name,
                                    "stream_id": stream_id,
                                    "event_id": event_id,
                                    "effective_event_id": effective_event_id,
                                    "event_name": event.short_name or event.name,
                                    "reason": ExcludedReason.NO_EVENT_TEMPLATE.value,
                                    "reason_display": EXCLUDED_DISPLAY[
                                        ExcludedReason.NO_EVENT_TEMPLATE
                                    ],
                                }
                            )
                            continue
                        duration_override = template_duration_override(event_template)
                        excluded_reason = self._timing_manager.categorize_event_timing(
                            event, duration_override, segment
                        )
                        if excluded_reason:
                            if excluded_reason.value == "event_postponed":
                                # A channel created before the postponement
                                # would otherwise sit there, programme-less,
                                # until its delete time (#948).
                                self._delete_postponed_event_channels(
                                    conn, effective_event_id, event_provider, result
                                )
                            result.excluded.append(
                                {
                                    "stream": stream_name,
                                    "stream_id": stream_id,
                                    "event_id": event_id,
                                    # Per session/day (#1117): a Test's past day 1
                                    # must not take day 2's programmes with it.
                                    "effective_event_id": effective_event_id,
                                    "event_name": event.short_name or event.name,
                                    "reason": excluded_reason.value,
                                    "reason_display": {
                                        "event_past": "Event already ended",
                                        "event_final": "Event is final",
                                        "before_create_window": "Before create window",
                                        "event_postponed": "Event is postponed",
                                    }.get(excluded_reason.value, excluded_reason.value),
                                }
                            )
                            continue

                        # Check exception keyword
                        matched_keyword, keyword_behavior = self._check_exception_keyword(
                            stream_name,
                            conn,
                            event,
                            epg_program_title,
                            stream=stream,
                            event_group_id=group_config.get("id"),
                        )

                        # V1 Parity: If behavior is 'ignore', skip stream entirely
                        # This must happen BEFORE any channel lookup/creation
                        if keyword_behavior == "ignore":
                            logger.debug(
                                f"Skipping stream '{stream_name}': "
                                f"keyword '{matched_keyword}' set to ignore"
                            )
                            result.skipped.append(
                                {
                                    "stream": stream_name,
                                    "stream_id": stream_id,
                                    "event_id": event_id,
                                    "reason": f"Exception keyword '{matched_keyword}' "
                                    "set to ignore",
                                }
                            )
                            continue

                        # Determine effective duplicate mode
                        effective_mode = keyword_behavior if keyword_behavior else duplicate_mode

                        # Find existing channel by event identity (event-scoped)
                        # Searches across ALL groups — channels owned by events
                        existing = find_existing_channel(
                            conn=conn,
                            event_id=effective_event_id,
                            event_provider=event_provider,
                            exception_keyword=matched_keyword,
                            stream_id=stream_id,
                            mode=effective_mode,
                            feed_team_id=feed_team_id,
                        )

                        if existing:
                            # Handle based on effective mode
                            channel_result = self._handle_existing_channel(
                                conn=conn,
                                existing=existing,
                                stream=stream,
                                event=event,
                                effective_mode=effective_mode,
                                matched_keyword=matched_keyword,
                                group_config=group_config,
                                template=event_template,
                                segment=segment,
                                match_type=match_type,
                                match_method=match_method,
                                epg_program_title=epg_program_title,
                                stream_feed_team_id=stream_feed_team_id,
                                stream_feed_side=stream_feed_side,
                                attach_at=attach_at,
                                detach_at=detach_at,
                                ordering_cache=ordering_cache,
                            )
                            # None means Dispatcharr channel missing - fall through to create new
                            if channel_result is not None:
                                result.merge(channel_result)
                                continue

                        # Check if we should create based on timing
                        decision = self._timing_manager.should_create_channel(
                            event,
                            stream_exists=True,
                            segment_start=segment_start,
                            duration_override=duration_override,
                            segment=segment,
                        )

                        if not decision.should_act:
                            logger.debug(
                                f"Skipping channel creation for '{stream_name}': {decision.reason}"
                            )
                            result.skipped.append(
                                {
                                    "stream": stream_name,
                                    "event_id": event_id,
                                    "reason": decision.reason,
                                }
                            )
                            continue

                        # Resolve dynamic channel group and profiles for this event
                        event_sport = getattr(event, "sport", None)
                        event_league = getattr(event, "league", None)

                        # Per-league subscription config overrides
                        effective_profile_ids = raw_profile_ids
                        effective_group_id = static_channel_group_id
                        effective_group_mode = channel_group_mode
                        if event_league and event_league in league_configs:
                            lc = league_configs[event_league]
                            if lc.channel_profile_ids is not None:
                                effective_profile_ids = lc.channel_profile_ids
                            if lc.channel_group_id is not None:
                                effective_group_id = lc.channel_group_id
                            if lc.channel_group_mode is not None:
                                effective_group_mode = lc.channel_group_mode
                        # A pinned block's own group outranks both (#950), so the
                        # number range and the group stay in step.
                        block_group = self._pinned_block_group(event, segment, matched_keyword)
                        if block_group is not None:
                            if block_group[0] is not None:
                                effective_group_id = block_group[0]
                            effective_group_mode = block_group[1]

                        resolved_channel_group_id = self._dynamic_resolver.resolve_channel_group(
                            mode=effective_group_mode,
                            static_group_id=effective_group_id,
                            event_sport=event_sport,
                            event_league=event_league,
                            event=event,
                            exception_keyword=keyword_display_value(
                                matched_keyword, untagged_keyword_label
                            ),
                        )

                        resolved_channel_profile_ids = self._resolve_profiles_for_event(
                            effective_profile_ids,
                            event_sport,
                            event_league,
                            keyword_display_value(matched_keyword, untagged_keyword_label),
                        )

                        # Create new channel
                        channel_result = self._create_channel(
                            conn=conn,
                            event=event,
                            stream=stream,
                            group_config=group_config,
                            template=event_template,
                            matched_keyword=matched_keyword,
                            channel_group_id=resolved_channel_group_id,
                            channel_profile_ids=resolved_channel_profile_ids,
                            stream_profile_id=stream_profile_id,
                            segment=segment,
                            segment_display=segment_display,
                            segment_start=segment_start,
                            feed_team_id=feed_team_id,
                            feed_team=feed_team,
                            feed_label_style=feed_label_style,
                            untagged_label=untagged_keyword_label,
                            match_type=match_type,
                            match_method=match_method,
                            epg_program_title=epg_program_title,
                            stream_feed_team_id=stream_feed_team_id,
                            stream_feed_side=stream_feed_side,
                            attach_at=attach_at,
                            detach_at=detach_at,
                        )

                        if channel_result.success:
                            logger.info(
                                "[CHANNEL_CREATE] id=%s (#%s) stream='%s' event=%s status=%s",
                                channel_result.dispatcharr_channel_id,
                                channel_result.channel_number,
                                stream_name[:40],
                                event_id,
                                event.status.state if event.status else "N/A",
                            )
                            result.created.append(
                                {
                                    "stream": stream_name,
                                    "event_id": event_id,
                                    "channel_id": channel_result.channel_id,
                                    "dispatcharr_channel_id": channel_result.dispatcharr_channel_id,
                                    "channel_number": channel_result.channel_number,
                                    "tvg_id": channel_result.tvg_id,
                                }
                            )

                            # Log history — a successful create always yields a
                            # local managed-channel id (invariant of _create_channel).
                            assert channel_result.channel_id is not None
                            log_channel_history(
                                conn=conn,
                                managed_channel_id=channel_result.channel_id,
                                change_type="created",
                                change_source="epg_generation",
                                notes=f"Created from stream '{stream_name}'",
                            )
                            conn.commit()
                        else:
                            logger.warning(
                                f"Failed to create channel for '{stream_name}': "
                                f"{channel_result.error}"
                            )
                            result.errors.append(
                                {
                                    "stream": stream_name,
                                    "event_id": event_id,
                                    "error": channel_result.error,
                                }
                            )

                    except Exception as stream_err:
                        conn.rollback()
                        event_id = matched.get("event")
                        if event_id is not None and hasattr(event_id, "id"):
                            event_id = event_id.id
                        stream_name = matched.get("stream", {}).get("name", "Unknown")
                        logger.error(
                            "[LIFECYCLE] Error processing stream '%s' for event %s: %s",
                            stream_name,
                            event_id,
                            stream_err,
                        )
                        result.errors.append(
                            {
                                "stream": stream_name,
                                "event": str(event_id),
                                "error": str(stream_err),
                            }
                        )
                        continue

                self._flush_pending_stream_pushes(conn, result)

                # Apply all pending profile changes in bulk
                self._apply_pending_profile_changes(conn)

        except Exception as e:
            logger.exception("Error in matched streams setup")
            result.errors.append({"error": str(e)})
            # Still try to apply pending profile changes even on error
            try:
                self._apply_pending_profile_changes()
            except Exception as profile_err:
                logger.debug(
                    "[LIFECYCLE] Failed to apply pending profile changes after error: %s",
                    profile_err,
                )

        # Populate observability counters
        failures = self._dispatcharr_failure_count - failures_before
        drifts = self._stream_drift_fix_count - drift_before
        result.dispatcharr_failures += failures
        result.stream_drift_fixes += drifts

        # Summary log for generation run visibility
        if failures or drifts:
            logger.warning(
                "[LIFECYCLE] Generation: %d Dispatcharr API failure(s), %d stream drift fix(es)",
                failures,
                drifts,
            )

        return result

    def _delete_postponed_event_channels(
        self,
        conn: Connection,
        event_id: str,
        event_provider: str,
        result: StreamProcessResult,
    ) -> None:
        """Delete every channel of a postponed event (#948).

        Event-scoped like channel identity itself: main, keyword and
        per-feed channels across all source groups.
        """
        from teamarr.database.channels import find_any_channel_for_event

        seen: set[int] = set()
        while True:
            channel = find_any_channel_for_event(conn, event_id, event_provider, any_keyword=True)
            if channel is None or channel.id in seen:
                return
            seen.add(channel.id)
            if not self.delete_managed_channel(conn, channel.id, reason="event postponed"):
                return
            logger.info(
                "[LIFECYCLE] Deleted channel '%s': event %s is postponed",
                channel.channel_name,
                event_id,
            )
            result.deleted.append(
                {
                    "channel_id": channel.id,
                    "channel_name": channel.channel_name,
                    "tvg_id": channel.tvg_id,
                }
            )

    def _purge_phantom_streams(
        self,
        conn: Connection,
        existing: Any,
        ordered_streams: list[int],
        on_channel: set[int],
    ) -> list[int]:
        """Soft-remove streams Dispatcharr's catalog no longer holds (#1097).

        A stream in our DB but absent from the channel's Dispatcharr stream
        list is only a *candidate*: the channel list is not the catalog. Two
        kinds of candidate are real and must stay:

        - A time-windowed stream (``attach_at`` set — EPG channel-source
          time-sharing) whose window has just opened. The ordering phase's
          window sync pushes it later in the same run, so in the first run
          after the window opens the channel list does not have it yet. On a
          real install every "phantom" purged over eight days was one of
          these (444 removals, 22 channels, 0 real phantoms); the stream was
          re-added on the next run and nothing was ever logged for the user.
        - Any other stream the catalog still knows: the list was stale, and
          the push below restores it.

        Only an id the stream catalog does not know is purged, each with a
        ``stream_removed`` history entry. Without a catalog answer (lookup
        failed, or no M3U manager) nothing is purged — a phantom costs one
        more rejected push, a purge costs the user a stream.
        """
        from teamarr.database.channels import (
            get_channel_streams,
            log_channel_history,
            remove_stream_from_channel,
        )

        candidates = [s for s in ordered_streams if s not in on_channel]
        if not candidates:
            return []

        windowed = {
            row.dispatcharr_stream_id
            for row in get_channel_streams(conn, existing.id)
            if row.attach_at is not None
        }
        held_back = [s for s in candidates if s in windowed]
        candidates = [s for s in candidates if s not in windowed]
        if held_back:
            logger.info(
                "[STREAM_AUDIT] ch='%s' (db_id=%d): %d windowed stream(s) not yet on "
                "the channel are pending window sync, not phantoms: %s",
                existing.channel_name,
                existing.id,
                len(held_back),
                held_back,
            )
        if not candidates:
            return []

        known = self._m3u_manager.known_stream_ids(candidates) if self._m3u_manager else None
        if known is None:
            logger.warning(
                "[STREAM_AUDIT] ch='%s' (db_id=%d): could not verify %d stream(s) "
                "against the Dispatcharr catalog; purging nothing: %s",
                existing.channel_name,
                existing.id,
                len(candidates),
                candidates,
            )
            return []

        phantoms = [s for s in candidates if s not in known]
        stale_list = [s for s in candidates if s in known]
        if stale_list:
            logger.info(
                "[STREAM_AUDIT] ch='%s' (db_id=%d): %d stream(s) missing from the "
                "channel still exist in Dispatcharr; re-pushing: %s",
                existing.channel_name,
                existing.id,
                len(stale_list),
                stale_list,
            )
        for pid in phantoms:
            remove_stream_from_channel(
                conn,
                existing.id,
                pid,
                reason="phantom: not in Dispatcharr",
            )
            log_channel_history(
                conn=conn,
                managed_channel_id=existing.id,
                change_type="stream_removed",
                change_source="lifecycle",
                notes=f"Stream {pid} purged: no longer exists in Dispatcharr",
            )
        if phantoms:
            logger.warning(
                "[STREAM_AUDIT] purged %d phantom stream(s) from ch='%s' (db_id=%d): %s",
                len(phantoms),
                existing.channel_name,
                existing.id,
                phantoms,
            )
        return phantoms

    def _sync_settings_once(
        self, conn: Connection, existing: ManagedChannel, **kwargs
    ) -> StreamProcessResult:
        if existing.id in self._settings_synced_ids:
            return StreamProcessResult()
        self._settings_synced_ids.add(existing.id)
        return self._sync_channel_settings(conn=conn, existing=existing, **kwargs)

    def _queue_stream_push(self, channel: ManagedChannel, remote_channel: Any) -> PendingStreamPush:
        if channel.id not in self._pending_stream_pushes:
            self._pending_stream_pushes[channel.id] = PendingStreamPush()
        pending = self._pending_stream_pushes[channel.id]
        if pending.remote_streams is None and remote_channel:
            pending.remote_streams = tuple(remote_channel.streams)
        return pending

    def _record_stream_add(
        self, conn: Connection, result: StreamProcessResult, channel: ManagedChannel, name: str
    ) -> None:
        from teamarr.database.channels import log_channel_history

        log_channel_history(
            conn=conn,
            managed_channel_id=channel.id,
            change_type="stream_added",
            change_source="epg_generation",
            notes=f"Added stream '{name}' (consolidate mode)",
        )
        result.streams_added.append(
            {
                "stream": name,
                "channel_id": channel.dispatcharr_channel_id,
                "channel_name": channel.channel_name,
            }
        )

    def _flush_pending_stream_pushes(self, conn: Connection, result: StreamProcessResult) -> None:
        """Push every queued channel's stream list, one channel at a time.

        Each channel is isolated (#1278): the queue is emptied up front and
        the added rows are already committed, so an exception escaping one
        channel used to leave every later channel's streams in the DB, never
        sent. A channel that raises is rolled back like a rejected PATCH and
        the loop carries on.
        """
        pending, self._pending_stream_pushes = self._pending_stream_pushes, {}
        for channel_id, record in pending.items():
            added_before = len(result.streams_added)
            try:
                self._flush_channel_stream_push(conn, result, channel_id, record)
            except Exception as exc:
                logger.warning(
                    "[LIFECYCLE] Stream push failed for channel db_id=%d: %s; "
                    "rolling back its added streams and continuing",
                    channel_id,
                    exc,
                )
                # Nothing this channel reported as added survives the rollback.
                del result.streams_added[added_before:]
                error = f"Stream push failed: {exc}"
                try:
                    # Drop the partial transaction (uncommitted history rows)
                    # so the compensation and the next channel start clean.
                    conn.rollback()
                    self._rollback_stream_push(
                        conn, result, channel_id, record.added_streams, error
                    )
                except Exception as rollback_err:
                    # The rows stay; the ordering pass / drift repair converges.
                    logger.warning(
                        "[LIFECYCLE] Could not roll back added streams for channel "
                        "db_id=%d: %s; leaving them for the ordering pass",
                        channel_id,
                        rollback_err,
                    )
                    result.errors.append({"channel_id": channel_id, "error": error})
                    try:
                        conn.rollback()
                    except Exception as final_err:
                        logger.debug(
                            "[LIFECYCLE] Rollback after failed stream push failed: %s", final_err
                        )

    def _rollback_stream_push(
        self,
        conn: Connection,
        result: StreamProcessResult,
        channel_id: int,
        added_stream_ids: Iterable[int],
        error: str,
    ) -> None:
        """Undo a channel's just-added streams after a push that did not land."""
        from teamarr.database.channels import remove_stream_from_channel

        for stream_id in added_stream_ids:
            remove_stream_from_channel(conn, channel_id, stream_id)
        conn.commit()
        result.errors.append({"channel_id": channel_id, "error": error})

    def _flush_channel_stream_push(
        self,
        conn: Connection,
        result: StreamProcessResult,
        channel_id: int,
        record: PendingStreamPush,
    ) -> None:
        from teamarr.database.channels import (
            get_channel_streams,
            get_managed_channel,
            get_ordered_stream_ids,
        )
        from teamarr.database.channels.streams import (
            keep_remote_order,
            known_stream_ids,
            stream_ordering_enabled,
        )

        channel = get_managed_channel(conn, channel_id)
        if not channel or channel.deleted_at:
            return

        added_streams = {
            row.dispatcharr_stream_id: record.added_streams[row.dispatcharr_stream_id]
            for row in get_channel_streams(conn, channel.id)
            if row.dispatcharr_stream_id in record.added_streams
        }
        remote = record.remote_streams
        ordering_on = stream_ordering_enabled(conn)
        if not ordering_on:
            # Ordering off (#1321): the list is built on Dispatcharr's order,
            # and the one captured when the stream was queued is as old as the
            # run's start. Read the channel again now.
            fresh = None
            if self._channel_manager and channel.dispatcharr_channel_id:
                with self._dispatcharr_lock:
                    fresh = self._channel_manager.get_channel(
                        channel.dispatcharr_channel_id, use_cache=False
                    )
            remote = tuple(fresh.streams or ()) if fresh is not None else None
            if remote is None:
                # Nothing to add the streams to without ordering the channel.
                # Same end state as a refused update: the rows go, and the
                # next run adds them again.
                if added_streams:
                    self._rollback_stream_push(
                        conn, result, channel.id, added_streams, "Channel could not be read"
                    )
                return
        # The feed viewers are watching (slot 1 of a live channel) is outside
        # the stream limit (#1170), so the limit never takes it off here.
        live_pinned = (
            remote[0]
            if remote
            and live_pin_enabled(conn)
            and is_channel_event_live(channel.event_date, channel.scheduled_delete_at)
            else None
        )
        ordered = get_ordered_stream_ids(conn, channel.id, keep=live_pinned)
        if remote is not None and not added_streams:
            # Drift repair adds missing known members to the live list.
            ordered = list(remote) + [sid for sid in ordered if sid in record.drifted_streams]
        elif remote is not None:
            phantoms = self._purge_phantom_streams(
                conn, channel, ordered, set(remote) | added_streams.keys()
            )
            if phantoms:
                ordered = [stream_id for stream_id in ordered if stream_id not in phantoms]
            if not ordering_on:
                # Ordering off (#1321): the new streams go at the end of the
                # order Dispatcharr holds; nothing already there moves.
                ordered = keep_remote_order(remote, ordered, known_stream_ids(conn, channel.id))

        # Keep the feed viewers are watching in slot 1 during a live event.
        if live_pinned is not None and live_pinned in ordered:
            ordered.remove(live_pinned)
            ordered.insert(0, live_pinned)

        # A confirmed phantom purge is durable independently of the PATCH.
        conn.commit()
        if ordered and tuple(ordered) != remote:
            with self._dispatcharr_lock:
                success = self._safe_update_channel(
                    channel.dispatcharr_channel_id, {"streams": ordered}, "consolidate streams"
                )
            if not success:
                self._rollback_stream_push(
                    conn, result, channel.id, added_streams, "Stream update failed"
                )
                return
            self._stream_drift_fix_count += len(record.drifted_streams.intersection(ordered))

        for name in added_streams.values():
            self._record_stream_add(conn, result, channel, name)
        conn.commit()

    def _handle_existing_channel(
        self,
        conn: Connection,
        existing: Any,
        stream: dict,
        event: Event,
        effective_mode: str,
        matched_keyword: str | None,
        group_config: dict,
        template: dict | None,
        segment: str | None = None,
        match_type: str = "event",
        match_method: str | None = None,
        epg_program_title: str | None = None,
        stream_feed_team_id: str | None = None,
        stream_feed_side: str | None = None,
        attach_at: str | None = None,
        detach_at: str | None = None,
        *,
        ordering_cache: dict | None = None,
    ) -> StreamProcessResult | None:
        """Handle an existing channel based on duplicate mode.

        Returns:
            StreamProcessResult if channel was handled successfully
            None if Dispatcharr channel is missing and caller should create new
        """
        from teamarr.database.channels import (
            add_stream_to_channel,
            compute_stream_priority_from_rules,
            get_next_stream_priority,
            log_channel_history,
            mark_channel_deleted,
            stream_exists_on_channel,
            stream_removed_by_user,
            update_stream_account_name,
            update_stream_channel_source_group,
            update_stream_feed_side,
            update_stream_feed_team,
            update_stream_m3u_group,
            update_stream_program_title,
            update_stream_window,
        )

        result = StreamProcessResult()
        stream_name = stream.get("name", "")
        stream_id = stream.get("id")
        # A matched Dispatcharr stream always carries an integer id.
        assert stream_id is not None
        disp_channel = None  # Dispatcharr's view of this channel (for phantom detection)

        # Verify channel exists in Dispatcharr.
        # Only a CONFIRMED 404 means the channel is really gone; a transient blip
        # (timeout, 5xx, auth/network error) must NOT trigger delete + recreate,
        # or we abandon the live channel and create a duplicate (which in gap/
        # strict modes lands far away in the range). On an inconclusive result we
        # leave the channel intact and re-verify next run (DB is source of truth).
        if self._channel_manager and existing.dispatcharr_channel_id:
            with self._dispatcharr_lock:
                disp_channel, confirmed_absent = self._channel_manager.get_channel_existence(
                    existing.dispatcharr_channel_id
                )
                if disp_channel is None and confirmed_absent:
                    # Channel confirmed missing from Dispatcharr - mark old record
                    # deleted and return None so the caller creates a new one.
                    logger.warning(
                        f"Channel {existing.dispatcharr_channel_id} missing from "
                        f"Dispatcharr, marking deleted and will create new: {existing.channel_name}"
                    )
                    mark_channel_deleted(
                        conn,
                        existing.id,
                        reason=f"Missing from Dispatcharr (ID {existing.dispatcharr_channel_id})",
                    )
                    log_channel_history(
                        conn=conn,
                        managed_channel_id=existing.id,
                        change_type="deleted",
                        change_source="lifecycle",
                        notes="Channel missing from Dispatcharr, marked for cleanup",
                    )
                    conn.commit()
                    # Return None to signal caller to create new channel
                    return None
                if disp_channel is None:
                    # Inconclusive — could not verify. Keep the channel as-is and
                    # skip phantom-stream purge (disp_channel stays None).
                    logger.warning(
                        "Could not verify channel %s in Dispatcharr (transient error); "
                        "leaving intact, will re-verify next run: %s",
                        existing.dispatcharr_channel_id,
                        existing.channel_name,
                    )

        if effective_mode == "ignore":
            # Skip - don't add stream, but still sync settings
            result.existing.append(
                {
                    "stream": stream_name,
                    "channel_id": existing.dispatcharr_channel_id,
                    "channel_number": existing.channel_number,
                    "action": "ignored",
                }
            )
            # Still sync channel settings even for ignored duplicates
            settings_result = self._sync_settings_once(
                conn=conn,
                existing=existing,
                stream=stream,
                event=event,
                group_config=group_config,
                template=template,
                segment=segment,
                stream_windowed=attach_at is not None,
            )
            result.merge(settings_result)
            return result

        if effective_mode == "consolidate" and stream_removed_by_user(conn, existing.id, stream_id):
            # The user took this stream off this channel (#1173): it stays
            # off until they undo it or the channel retires.
            result.existing.append(
                {
                    "stream": stream_name,
                    "channel_id": existing.dispatcharr_channel_id,
                    "channel_number": existing.channel_number,
                    "action": "removed_by_user",
                }
            )
        elif effective_mode == "consolidate":
            # Add stream to existing channel if not already present
            if not stream_exists_on_channel(conn, existing.id, stream_id):
                # Compute priority from ordering rules (or use sequential if no rules)
                m3u_account_name = stream.get("m3u_account_name") or group_config.get(
                    "m3u_account_name"
                )
                source_group_id = group_config.get("id")
                priority = compute_stream_priority_from_rules(
                    conn,
                    stream_name,
                    m3u_account_name,
                    source_group_id,
                    match_type=match_type,
                    match_method=match_method,
                    dispatcharr_channel_group=stream.get("dp_channel_group"),
                    feed_team_id=stream_feed_team_id,
                    feed_side=stream_feed_side,
                    sport=event.sport,
                    league=event.league,
                    dispatcharr_source_channel_id=stream.get("dp_channel_id"),
                    season_type=getattr(event, "season_type", None),
                    has_local_broadcast=has_local_broadcast(event),
                    ordering_cache=ordering_cache,
                )
                if priority is None:
                    priority = get_next_stream_priority(conn, existing.id)

                # Add to DB
                add_stream_to_channel(
                    conn=conn,
                    managed_channel_id=existing.id,
                    dispatcharr_stream_id=stream_id,
                    stream_name=stream_name,
                    priority=priority,
                    exception_keyword=matched_keyword,
                    m3u_account_id=stream.get("m3u_account_id"),
                    m3u_account_name=m3u_account_name,
                    source_group_id=source_group_id,
                    match_type=match_type,
                    match_method=match_method,
                    epg_program_title=epg_program_title,
                    feed_team_id=stream_feed_team_id,
                    feed_side=stream_feed_side,
                    dispatcharr_channel_group=stream.get("dp_channel_group"),
                    dispatcharr_channel_group_id=stream.get("dp_channel_group_id"),
                    dispatcharr_source_channel_id=stream.get("dp_channel_id"),
                    m3u_group_id=stream.get("m3u_group_id"),
                    m3u_group_name=stream.get("m3u_group_name"),
                    attach_at=attach_at,
                    detach_at=detach_at,
                )

                if self._channel_manager and existing.dispatcharr_channel_id:
                    pending = self._queue_stream_push(existing, disp_channel)
                    pending.added_streams[stream_id] = stream_name
                else:
                    self._record_stream_add(conn, result, existing, stream_name)
            else:
                if disp_channel and attach_at is None and stream_id not in disp_channel.streams:
                    pending = self._queue_stream_push(existing, disp_channel)
                    if stream_id not in pending.added_streams:
                        pending.drifted_streams.add(stream_id)

                # Stream already attached: self-heal the stored M3U account name
                # (#297) — rows attached before per-stream account resolution carry
                # the group's single account name, mislabeling multi-login streams.
                # Guarded on a resolved name: don't null on a transient
                # list-accounts failure.
                resolved_account = stream.get("m3u_account_name")
                if resolved_account:
                    update_stream_account_name(
                        conn,
                        existing.id,
                        stream_id,
                        resolved_account,
                        stream.get("m3u_account_id"),
                    )
                if attach_at is not None and detach_at is not None:
                    # Recompute the EPG time-window from the fresh program slot +
                    # current buffers (183.5 / bead 095) so a buffer-setting change
                    # takes effect on the next run, not only at first attach.
                    # Guarded on a non-None window: don't clobber a full-life/
                    # name-matched stream (None,None) or wipe a window on a
                    # transient EPG miss. Reconciliation re-pushes if membership
                    # changed — no manual Dispatcharr update needed here.
                    update_stream_window(conn, existing.id, stream_id, attach_at, detach_at)
                if epg_program_title:
                    # Keyword enforcement re-reads the stored programme text
                    # (#829); keep it on the guide's current programme. Guarded
                    # like the window: a name-matched run never blanks it.
                    update_stream_program_title(conn, existing.id, stream_id, epg_program_title)
                if stream_feed_team_id:
                    # Backfill the resolved feed team (#489) so rows attached
                    # before the column existed feed the team_feed ordering
                    # rules on the next reorder pass, not only at re-attach.
                    update_stream_feed_team(conn, existing.id, stream_id, stream_feed_team_id)
                if stream_feed_side:
                    # Same for the resolved side (#533). Guarded on a value:
                    # an unknown side leaves the row NULL rather than writing
                    # over a side resolved on an earlier, better-informed run.
                    update_stream_feed_side(conn, existing.id, stream_id, stream_feed_side)
                if stream.get("m3u_group_id") is not None:
                    # Backfill the M3U group (#893) so keyword enforcement can
                    # re-check group sources on rows attached before the
                    # column existed. Guarded like the fields above.
                    update_stream_m3u_group(
                        conn,
                        existing.id,
                        stream_id,
                        stream["m3u_group_id"],
                        stream.get("m3u_group_name"),
                    )
            result.existing.append(
                {
                    "stream": stream_name,
                    "channel_id": existing.dispatcharr_channel_id,
                    "channel_number": existing.channel_number,
                    "action": "consolidated",
                }
            )

        else:  # separate mode - channel found for this stream
            result.existing.append(
                {
                    "stream": stream_name,
                    "channel_id": existing.dispatcharr_channel_id,
                    "channel_number": existing.channel_number,
                    "action": "separate_exists",
                }
            )

        dp_channel_group_id = stream.get("dp_channel_group_id")
        if dp_channel_group_id is not None:
            update_stream_channel_source_group(
                conn, existing.id, stream_id, dp_channel_group_id, stream.get("dp_channel_id")
            )

        # Persist membership and metadata before settings resolution can do HTTP.
        conn.commit()

        # Sync channel settings
        settings_result = self._sync_settings_once(
            conn=conn,
            existing=existing,
            stream=stream,
            event=event,
            group_config=group_config,
            template=template,
            segment=segment,
            stream_windowed=attach_at is not None,
            sync_stream=effective_mode != "consolidate",
        )
        result.merge(settings_result)

        return result

    def _resolve_profiles_for_event(
        self,
        profile_ids: list[int | str] | None,
        event_sport: str | None,
        event_league: str | None,
        exception_keyword: str | None = None,
    ) -> list[int] | None:
        """Resolve configured channel profile IDs for channel creation.

        None (not configured) must be preserved — _create_channel maps it to
        the [0] all-profiles sentinel. Passing None through the dynamic
        resolver would collapse it to [] (NO profiles), silently creating
        channels without any profile (issue #267).
        """
        if profile_ids is None:
            return None
        resolved = self._dynamic_resolver.resolve_channel_profiles(
            profile_ids=profile_ids,
            event_sport=event_sport,
            event_league=event_league,
            exception_keyword=exception_keyword,
        )
        return self._validate_profile_ids(resolved)

    def _validate_profile_ids(self, resolved: list[int]) -> list[int]:
        """Drop configured profile ids Dispatcharr no longer knows (#565).

        A stale id (profile deleted/recreated in Dispatcharr) makes every
        create fail with "Channel profiles with IDs [N] not found" — and
        Dispatcharr partially creates the channel first, so the failure
        loops into duplicate channels every run. Validation is against the
        per-run profile catalog; an unavailable catalog passes ids through
        unverified rather than guessing.

        The catalog is cached for the run, but the dynamic resolver creates
        ``{sport}``/``{league}`` profiles mid-run (#894). An id missing from
        the cache is therefore re-checked against a fresh catalog once before
        it is called stale — otherwise every profile created after the first
        catalog read was dropped and the channel fell back to ALL profiles.

        A non-empty selection whose every id is stale falls back to the
        [0] all-profiles sentinel: visible-everywhere beats a create loop
        that fails forever. [] (explicitly NO profiles) is respected as-is.
        """
        if not resolved or resolved == [0]:
            return resolved
        catalog = self._all_profile_ids()
        if catalog is None:
            return resolved
        unknown = [p for p in resolved if p != 0 and p not in catalog]
        if any(p not in self._stale_profile_ids_warned for p in unknown):
            # _stale_profile_ids_warned doubles as "confirmed stale after a
            # refresh", so each unknown id costs at most one catalog fetch.
            self._all_profile_ids_cache = None
            catalog = self._all_profile_ids()
            if catalog is None:
                return resolved
        valid = [p for p in resolved if p == 0 or p in catalog]
        stale = [p for p in resolved if p != 0 and p not in catalog]
        newly_warned = False
        for pid in stale:
            if pid not in self._stale_profile_ids_warned:
                self._stale_profile_ids_warned.add(pid)
                newly_warned = True
                logger.warning(
                    "[LIFECYCLE] Configured channel profile id %d does not exist "
                    "in Dispatcharr (deleted or recreated?) — ignoring it. "
                    "Re-select channel profiles in Teamarr settings.",
                    pid,
                )
        if not valid:
            if newly_warned:
                logger.warning(
                    "[LIFECYCLE] No configured channel profile exists in "
                    "Dispatcharr — falling back to ALL profiles ([0]) so "
                    "channel creation can proceed."
                )
            return [0]
        return valid

    def _create_channel(
        self,
        conn: Connection,
        event: Event,
        stream: dict,
        group_config: dict,
        template: dict | None,
        matched_keyword: str | None,
        channel_group_id: int | None,
        channel_profile_ids: list[int] | None,
        stream_profile_id: int | None = None,
        segment: str | None = None,
        segment_display: str = "",
        segment_start: datetime | None = None,
        feed_team_id: str | None = None,
        feed_team=None,
        feed_label_style: str | None = None,
        untagged_label: str | None = None,
        match_type: str = "event",
        match_method: str | None = None,
        epg_program_title: str | None = None,
        stream_feed_team_id: str | None = None,
        stream_feed_side: str | None = None,
        attach_at: str | None = None,
        detach_at: str | None = None,
    ) -> ChannelCreationResult:
        """Create a new channel in DB and Dispatcharr.

        Args:
            segment: UFC card segment code (e.g., "prelims", "main_card")
            segment_display: Display name for segment (e.g., "Prelims")
            segment_start: Segment-specific start time (for UFC segments)
            feed_team_id: Provider team ID for feed separation (HOME/AWAY channels)
            feed_team: Team object for feed label generation
            feed_label_style: Label style ('team_name', 'short_name', 'home_away')
            untagged_label: {exception_keyword} value for a channel with no keyword
            stream_feed_team_id: Resolved feed/matched team persisted on the
                stream row for team_feed ordering rules (#489) — includes the
                TEAM_ONLY matched-side fallback, so it can be set when
                feed_team_id is None and never creates feed-separated channels
            stream_feed_side: Which side that feed is — 'home', 'away', or None
                meaning UNKNOWN (#533). None is written as NULL, never coerced
                to a side; drives home_feed/away_feed ordering rules
        """
        from teamarr.database.channels import (
            add_stream_to_channel,
            create_managed_channel,
        )

        event_id = event.id
        event_provider = getattr(event, "provider", "espn")
        stream_name = stream.get("name", "")
        stream_id = stream.get("id")
        # A matched Dispatcharr stream always carries an integer id.
        assert stream_id is not None
        group_id = group_config.get("id")

        # For segments, use segment-aware event_id for DB storage
        effective_event_id = f"{event_id}-{segment}" if segment else event_id

        # Generate tvg_id with segment, exception keyword, and feed-team suffixes.
        # feed_team_id is required to prevent tvg_id collisions across feed-separated
        # channels for the same event (HOME/AWAY/National all need distinct EPG channels).
        tvg_id = generate_event_tvg_id(
            event_id, event_provider, segment, matched_keyword, feed_team_id
        )

        # Generate channel name (segment resolved via {card_segment_display} template variable)
        channel_name = self._generate_channel_name(
            event,
            template,
            matched_keyword,
            segment,
            feed_team=feed_team,
            feed_label_style=feed_label_style,
            untagged_label=untagged_label,
        )

        # Get channel number from the event's numbering lane (pinned block or default range)
        event_league = getattr(event, "league", None)
        channel_number = self._get_next_channel_number(
            conn,
            event_league,
            sport=getattr(event, "sport", None),
            home_team=event.home_team.name if getattr(event, "home_team", None) else None,
            away_team=event.away_team.name if getattr(event, "away_team", None) else None,
            # The season as a block condition reads it (#1412): a playoff game
            # must land in a playoff-only block from the first number.
            season_type=event_block_season(event),
            segment=segment,
            exception_keyword=matched_keyword,
            event_id=effective_event_id,
            feed_team_id=feed_team_id,
        )
        if not channel_number:
            return ChannelCreationResult(
                success=False,
                error="Could not allocate channel number",
            )

        # Calculate delete time, and persist the session-aware event end it was
        # derived from (#522). The per-run recalc can only see DB columns, so
        # without this it re-derives the end as event_date + sport duration —
        # session-blind, and for a multi-day race weekend that lands after
        # Friday practice instead of Sunday's race. The template's custom
        # duration (#946) participates: an 11h template on a 10h endurance
        # race must produce an 11h estimate, not the league sprint fallback.
        duration_override = template_duration_override(template)
        delete_time = self._timing_manager.calculate_delete_time(event, duration_override, segment)
        # No start time → the end is genuinely unknown, so leave the column
        # NULL rather than inventing one. The recalc treats NULL as "derive it
        # the old way", and its loop already skips channels with no event_date.
        event_end_estimate = (
            self._timing_manager.get_event_end_time(event, duration_override, segment)
            if event.start_time
            else None
        )

        # Resolve logo URL from template (supports template variables including {exception_keyword})
        logo_url = self._resolve_logo_url(
            event,
            template,
            matched_keyword,
            segment,
            feed_team=feed_team,
            untagged_label=untagged_label,
        )

        # Dispatcharr profile semantics (as of commit 6b873be):
        #   [] = NO profiles (explicit)
        #   [0] = ALL profiles (sentinel)
        #   [1, 2, ...] = specific profile IDs
        #
        # Logic:
        #   None = not configured → default to [0] (all profiles, backwards compat)
        #   [] = explicitly no profiles → send [] (no profiles)
        #   [1, 2, ...] = specific profiles → send those
        #
        # Persisted to the local DB as-is so the profile drift sync compares
        # against the same value that was pushed to Dispatcharr.
        effective_profile_ids = channel_profile_ids if channel_profile_ids is not None else [0]

        # Create in Dispatcharr
        dispatcharr_channel_id = None
        dispatcharr_uuid = None
        dispatcharr_logo_id = None

        if self._channel_manager:
            with self._dispatcharr_lock:
                # Upload logo if specified
                if logo_url and self._logo_manager:
                    logo_result = self._logo_manager.upload(
                        name=f"{channel_name} Logo",
                        url=logo_url,
                    )
                    if logo_result.success and logo_result.logo:
                        dispatcharr_logo_id = logo_result.logo.get("id")

                logger.debug(
                    f"Channel '{channel_name}' profile assignment: "
                    f"configured={channel_profile_ids}, effective={effective_profile_ids}"
                )
                logger.debug(
                    "[LIFECYCLE] Creating channel '%s' with stream_profile_id=%s",
                    channel_name,
                    stream_profile_id,
                )
                # Window-gate the INITIAL stream membership (bead teamarr-uye).
                # An EPG-matched linear stream carries an attach_at/detach_at slot;
                # channel creation is event-anchored (create_threshold) and usually
                # fires hours before the attach window opens. Pushing the stream
                # live now would ignore the "Attach before" buffer — most visibly
                # when this is the channel's ONLY source. Create with no streams
                # when out-of-window; the per-run window sync attaches it once the
                # window opens. Full-life (name-matched) streams have attach_at=None
                # and are always included.
                initial_stream_ids = (
                    [stream_id] if is_stream_in_window(attach_at, detach_at) else []
                )
                if not initial_stream_ids:
                    logger.info(
                        "[EPG_WINDOW] ch='%s' event=%s: sole stream %s out of window "
                        "[%s .. %s] at create — deferring attach until window opens",
                        channel_name,
                        event_id,
                        stream_id,
                        attach_at,
                        detach_at,
                    )
                create_result = self._channel_manager.create_channel(
                    name=channel_name,
                    channel_number=channel_number,
                    stream_ids=initial_stream_ids,
                    tvg_id=tvg_id,
                    channel_group_id=channel_group_id,
                    logo_id=dispatcharr_logo_id,
                    channel_profile_ids=effective_profile_ids,
                    stream_profile_id=stream_profile_id,
                )

                if not create_result.success:
                    return ChannelCreationResult(
                        success=False,
                        error=create_result.error or "Failed to create channel in Dispatcharr",
                    )

                if create_result.channel:
                    dispatcharr_channel_id = create_result.channel.get("id")
                    dispatcharr_uuid = create_result.channel.get("uuid")

        # Create in DB - with rollback protection for Dispatcharr orphans
        try:
            managed_channel_id = create_managed_channel(
                conn=conn,
                event_epg_group_id=group_id,
                event_id=effective_event_id,  # Segment-aware event ID for UFC segments
                event_provider=event_provider,
                tvg_id=tvg_id,
                channel_name=channel_name,
                channel_number=channel_number,
                logo_url=logo_url,
                dispatcharr_channel_id=dispatcharr_channel_id,
                dispatcharr_uuid=dispatcharr_uuid,
                dispatcharr_logo_id=dispatcharr_logo_id,
                channel_group_id=channel_group_id,
                channel_profile_ids=effective_profile_ids,
                primary_stream_id=stream_id,
                exception_keyword=matched_keyword,
                feed_team_id=feed_team_id,
                home_team=event.home_team.name if event.home_team else None,
                home_team_abbrev=event.home_team.abbreviation if event.home_team else None,
                away_team=event.away_team.name if event.away_team else None,
                away_team_abbrev=event.away_team.abbreviation if event.away_team else None,
                # Use segment-specific start time for UFC segments, otherwise event start
                event_date=(segment_start or event.start_time).isoformat()
                if (segment_start or event.start_time)
                else None,
                event_name=event.name,
                season_type=getattr(event, "season_type", None),
                tournament_id=getattr(event, "tournament_id", None),
                segment=segment.lower() if segment else None,
                has_local_broadcast=has_local_broadcast(event),
                league=event.league,
                sport=event.sport,
                # V1 Parity: Include venue and broadcast
                venue=event.venue.name if event.venue else None,
                broadcast=", ".join(event.broadcasts) if event.broadcasts else None,
                event_end_estimate=(event_end_estimate.isoformat() if event_end_estimate else None),
                scheduled_delete_at=delete_time.isoformat() if delete_time else None,
                sync_status="in_sync" if dispatcharr_channel_id else "pending",
            )

            # Add stream to managed_channel_streams
            # Use default priority - final ordering happens after all matching complete
            add_stream_to_channel(
                conn=conn,
                managed_channel_id=managed_channel_id,
                dispatcharr_stream_id=stream_id,
                stream_name=stream_name,
                priority=0,
                exception_keyword=matched_keyword,
                m3u_account_id=stream.get("m3u_account_id"),
                # Per-stream account name first (#297): the group-config fallback
                # mislabels multi-login streams with one account for the whole group.
                m3u_account_name=stream.get("m3u_account_name")
                or group_config.get("m3u_account_name"),
                source_group_id=group_id,
                match_type=match_type,
                match_method=match_method,
                epg_program_title=epg_program_title,
                feed_team_id=stream_feed_team_id,
                feed_side=stream_feed_side,
                dispatcharr_channel_group=stream.get("dp_channel_group"),
                dispatcharr_channel_group_id=stream.get("dp_channel_group_id"),
                dispatcharr_source_channel_id=stream.get("dp_channel_id"),
                m3u_group_id=stream.get("m3u_group_id"),
                m3u_group_name=stream.get("m3u_group_name"),
                attach_at=attach_at,
                detach_at=detach_at,
            )

            # Commit immediately so next channel number query sees this channel
            conn.commit()

        except Exception as e:
            conn.rollback()
            # DB insert failed - clean up the Dispatcharr channel to prevent orphans
            logger.error("[LIFECYCLE] DB insert failed for channel '%s': %s", channel_name, e)
            if dispatcharr_channel_id and self._channel_manager:
                try:
                    with self._dispatcharr_lock:
                        self._channel_manager.delete_channel(dispatcharr_channel_id)
                    logger.info(
                        f"Cleaned up Dispatcharr channel {dispatcharr_channel_id} after DB failure"
                    )
                except Exception as cleanup_err:
                    logger.warning(
                        "[LIFECYCLE] Failed to cleanup Dispatcharr channel: %s", cleanup_err
                    )

            return ChannelCreationResult(
                success=False,
                error=f"DB insert failed: {e}",
            )

        return ChannelCreationResult(
            success=True,
            channel_id=managed_channel_id,
            dispatcharr_channel_id=dispatcharr_channel_id,
            channel_number=channel_number,
            tvg_id=tvg_id,
        )

    def _get_next_channel_number(
        self,
        conn: Connection,
        event_league: str | None = None,
        *,
        sport: str | None = None,
        home_team: str | None = None,
        away_team: str | None = None,
        season_type: str | None = None,
        segment: str | None = None,
        exception_keyword: str | None = None,
        event_id: str | None = None,
        feed_team_id: str | None = None,
    ) -> int | str | None:
        """Get next available channel number.

        A keyword channel placed as a sub-channel (#1290) gets its main
        channel's number plus a decimal, as text.

        Resolves the event's numbering lane (a pinned block for its team /
        league / sport, else the global range — #333).
        Passes external Dispatcharr channel numbers to avoid collisions (#146).

        Args:
            conn: Database connection
            event_league: League code for the event
            sport / home_team / away_team / season_type / segment /
                exception_keyword: lane resolution keys

        Returns:
            Next available channel number as int, or None if range exhausted
        """
        from teamarr.database.channel_numbers import get_next_channel_number

        next_num = get_next_channel_number(
            conn,
            league=event_league,
            external_occupied=self._external_occupied,
            sport=sport,
            home_team=home_team,
            away_team=away_team,
            season_type=season_type,
            segment=segment,
            exception_keyword=exception_keyword,
            event_id=event_id,
            feed_team_id=feed_team_id,
        )
        if next_num is None:
            logger.warning(
                "[LIFECYCLE] Could not allocate channel (league=%s)",
                event_league,
            )
            return None
        return next_num
