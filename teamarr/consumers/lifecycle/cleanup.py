"""Channel/stream cleanup paths — deletions and stale-source sweeps.

Owns scheduled deletions (with delete-time recalculation), missing/rotated
stream cleanup, orphan Dispatcharr channels and disabled-group cleanup.
"""

import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from sqlite3 import Connection
from typing import Any

from teamarr.database.channels.types import ManagedChannel
from teamarr.utilities.sports import get_sport_duration
from teamarr.utilities.time_blocks import crosses_midnight
from teamarr.utilities.tz import to_user_tz

from ._host import _LifecycleHost
from .types import StreamProcessResult

logger = logging.getLogger(__name__)


class ChannelCleanup(_LifecycleHost):
    """Deletes expired/stale channels and detaches dead streams.

    Mixin for ChannelLifecycleService — relies on the coordinator's managers,
    lock and timing manager.
    """

    def _remove_stream_from_dispatcharr_channel(
        self,
        dispatcharr_channel_id: int,
        stream_id: int,
    ) -> bool:
        """Remove a stream from a Dispatcharr channel's stream list.

        Args:
            dispatcharr_channel_id: The Dispatcharr channel ID
            stream_id: The stream ID to remove

        Returns:
            True if the stream was removed, False otherwise
        """
        if not self._channel_manager:
            return False

        from teamarr.database.channels.streams import channel_for_stream_edit, ordering_on_for

        ordering_on = ordering_on_for(self._db_factory)
        with self._dispatcharr_lock:
            current = channel_for_stream_edit(
                self._channel_manager, dispatcharr_channel_id, ordering_on
            )
            if not current:
                return False

            # streams is tuple[int, ...] of IDs
            current_ids = list(current.streams) if current.streams else []
            if stream_id not in current_ids:
                return False

            current_ids.remove(stream_id)
            return self._safe_update_channel(
                dispatcharr_channel_id,
                {"streams": current_ids},
                "stream removal",
            )

    def delete_managed_channel(
        self,
        conn: Connection,
        managed_channel_id: int,
        reason: str = "scheduled",
        *,
        change_source: str = "lifecycle",
    ) -> bool:
        """Delete a managed channel from Dispatcharr and mark as deleted in DB.

        Note: Logos are cleaned up by Dispatcharr's bulk cleanup API if the
        cleanup_unused_logos setting is enabled, not per-channel.

        Args:
            conn: Database connection
            managed_channel_id: Managed channel ID
            reason: Deletion reason

        Returns:
            True if deleted successfully
        """
        from teamarr.database.channels import get_managed_channel

        channel = get_managed_channel(conn, managed_channel_id)
        if not channel:
            return False

        # Callers may have changed scheduling before deciding to delete.
        conn.commit()
        with self._dispatcharr_lock:
            if not self._confirm_dispatcharr_deletion(channel.dispatcharr_channel_id):
                return False

        return self._record_channel_deletion(conn, channel, reason, change_source)

    def _confirm_dispatcharr_deletion(self, dispatcharr_channel_id: int | None) -> bool:
        """Return whether the channel is absent or has no remote mapping to delete."""
        if not self._channel_manager or not dispatcharr_channel_id:
            return True

        try:
            result = self._channel_manager.delete_channel(dispatcharr_channel_id)
        except Exception:
            logger.exception("Failed to delete Dispatcharr channel %s", dispatcharr_channel_id)
            return False

        # The channel manager reports HTTP 404 with this exact error.
        if result.success or result.error == "Channel not found":
            return True
        logger.warning(
            "Failed to delete Dispatcharr channel %s: %s", dispatcharr_channel_id, result.error
        )
        return False

    def _record_channel_deletion(
        self, conn: Connection, channel: ManagedChannel, reason: str, change_source: str
    ) -> bool:
        from teamarr.database.channels import log_channel_history, mark_channel_deleted

        managed_channel_id = channel.id
        if not mark_channel_deleted(conn, managed_channel_id, reason, expected_channel=channel):
            conn.commit()
            return False

        try:
            log_channel_history(
                conn=conn,
                managed_channel_id=managed_channel_id,
                change_type="deleted",
                change_source=change_source,
                notes=f"Deleted: {reason}",
            )
        except Exception:
            # Dispatcharr already confirmed deletion. Keep local ownership in sync
            # even if the history write fails (#1065).
            logger.exception("Channel %s deleted but history not recorded", managed_channel_id)

        conn.commit()
        logger.info("[LIFECYCLE] Deleted channel '%s' (%s)", channel.channel_name, reason)
        return True

    def process_scheduled_deletions(self) -> StreamProcessResult:
        """Process all channels past their scheduled delete time.

        First recalculates scheduled_delete_at for all active channels based on
        current settings (handles settings changes), then deletes any that are past due.

        Returns:
            StreamProcessResult with deleted channels
        """
        from teamarr.database.channels import get_channels_pending_deletion

        result = StreamProcessResult()

        try:
            with self._db_factory() as conn:
                self._recalculate_deletion_times(conn)
                channels = get_channels_pending_deletion(conn)

            # Commit the schedule and release SQLite before issuing DELETEs.
            remote_ids = list(
                dict.fromkeys(
                    channel.dispatcharr_channel_id
                    for channel in channels
                    if self._channel_manager and channel.dispatcharr_channel_id
                )
            )
            confirmed: dict[int, bool] = {}
            if remote_ids:
                # The manager locks its cache updates internally. Holding the
                # lifecycle lock here excludes other operations on this service
                # while independent DELETEs run in the pool.
                with (
                    self._dispatcharr_lock,
                    ThreadPoolExecutor(
                        max_workers=8, thread_name_prefix="scheduled-delete"
                    ) as pool,
                ):
                    outcomes = pool.map(self._confirm_dispatcharr_deletion, remote_ids)
                    confirmed = dict(zip(remote_ids, outcomes, strict=True))

            if not channels:
                return result

            with self._db_factory() as conn:
                for channel in channels:
                    dispatcharr_id = channel.dispatcharr_channel_id
                    if dispatcharr_id is not None and not confirmed.get(dispatcharr_id, True):
                        result.errors.append(
                            {
                                "channel_id": channel.id,
                                "channel_name": channel.channel_name,
                                "error": "Failed to delete",
                            }
                        )
                    elif self._record_channel_deletion(
                        conn, channel, "scheduled_delete", "lifecycle"
                    ):
                        result.deleted.append(
                            {
                                "channel_id": channel.id,
                                "channel_name": channel.channel_name,
                                "tvg_id": channel.tvg_id,
                            }
                        )

        except Exception as e:
            logger.exception("Error processing scheduled deletions")
            result.errors.append({"error": str(e)})

        if result.deleted:
            logger.info("[LIFECYCLE] Deleted %d expired channels", len(result.deleted))

        return result

    def _recalculate_deletion_times(self, conn) -> int:
        """Recalculate scheduled_delete_at for all active channels.

        This handles settings changes by recalculating deletion times based
        on current settings (same_day vs after_event with buffer minutes).

        Args:
            conn: Database connection

        Returns:
            Number of channels updated
        """
        from datetime import datetime, timedelta

        from dateutil import parser

        from teamarr.database.channels import get_all_managed_channels, update_managed_channel

        channels = get_all_managed_channels(conn, include_deleted=False, core_only=True)
        updated_count = 0

        # Get timing settings
        delete_timing = self._timing_manager.delete_timing
        post_buffer_minutes = self._timing_manager.post_buffer_minutes
        sport_durations = self._timing_manager.sport_durations
        default_duration = self._timing_manager.default_duration_hours

        for channel in channels:
            # Skip channels without event_date (can't calculate delete time)
            if not channel.event_date:
                continue

            try:
                # Parse event date
                event_start = parser.parse(str(channel.event_date))
                event_start = to_user_tz(event_start)

                # Event end: prefer the estimate persisted at creation (#522).
                # That one is session-aware; re-deriving it here from
                # event_date + sport duration is not, because sessions aren't
                # on the channel row. For a multi-day race weekend the naive
                # derivation lands after Friday practice, and since this loop
                # OVERWRITES scheduled_delete_at it would delete the channel
                # before the race. NULL (pre-column rows) falls back to the
                # naive derivation — unchanged behaviour, not a guess dressed
                # up as an answer.
                if channel.event_end_estimate:
                    event_end = to_user_tz(parser.parse(str(channel.event_end_estimate)))
                else:
                    sport = channel.sport or "other"
                    duration_hours = get_sport_duration(sport, sport_durations, default_duration)
                    event_end = event_start + timedelta(hours=duration_hours)

                # Calculate delete threshold based on timing setting
                if delete_timing == "after_event":
                    expected_delete_time = event_end + timedelta(minutes=post_buffer_minutes)
                else:
                    # same_day mode
                    if crosses_midnight(event_start, event_end):
                        # Midnight crossover: use event_end + buffer
                        expected_delete_time = event_end + timedelta(minutes=post_buffer_minutes)
                    else:
                        # Normal: end of day 23:59:59
                        expected_delete_time = datetime.combine(
                            event_end.date(),
                            datetime.max.time(),
                        ).replace(tzinfo=event_end.tzinfo)

                expected_delete_str = expected_delete_time.isoformat()
                stored_delete_str = (
                    str(channel.scheduled_delete_at) if channel.scheduled_delete_at else None
                )

                # Update if different
                if expected_delete_str != stored_delete_str:
                    update_managed_channel(
                        conn, channel.id, {"scheduled_delete_at": expected_delete_str}
                    )
                    updated_count += 1
                    logger.debug(
                        f"Updated scheduled_delete_at for '{channel.channel_name}': "
                        f"{stored_delete_str} -> {expected_delete_str}"
                    )

            except Exception as e:
                logger.debug(
                    "[LIFECYCLE] Error recalculating delete time for channel %d: %s", channel.id, e
                )
                continue

        if updated_count > 0:
            logger.info(
                "[LIFECYCLE] Recalculated scheduled_delete_at for %d channels", updated_count
            )

        return updated_count

    @staticmethod
    def _user_skipped_fingerprints(conn: Connection) -> set[str]:
        """Fingerprints of every stream a user marked "no event" (#1160).

        All source groups at once: a channel carries streams from other
        groups too, and each is keyed on the group that attached it. Rows
        written by older versions carry a NULL event id; both forms count.
        """
        from teamarr.consumers.stream_match_cache import USER_SKIPPED_EVENT_ID

        try:
            rows = conn.execute(
                """SELECT fingerprint FROM stream_match_cache
                   WHERE user_corrected = 1 AND (event_id IS NULL OR event_id = ?)""",
                (USER_SKIPPED_EVENT_ID,),
            ).fetchall()
        except sqlite3.Error as e:
            logger.warning("[LIFECYCLE] Could not read user-skipped streams: %s", e)
            return set()
        return {row[0] for row in rows}

    def _event_in_progress(
        self,
        channel: Any,
        event_states: dict[str, str],
        now: datetime,
    ) -> bool:
        """Whether the channel's event has started and is not over (#1174).

        The provider's status for this run is the authority when the run saw
        the event: ``live`` is in progress; ``final``/``cancelled``/``postponed``
        is not, whatever the clock says. A ``scheduled`` event is in progress
        only when the clock says it has started — some providers flip to live
        late. When the run did not see the event at all (status unknown), the
        fallback is the clock alone: started, and before the end estimate the
        channel was created with (session-aware, #522) or, lacking that, start
        plus the sport's configured duration. This is deliberately NOT the
        #232 live-window (``event_date``..``scheduled_delete_at``): that
        window includes the post-game buffer, and a finished game must release
        its re-slotted stream during the buffer, not hold it.
        """
        from .timing import _parse_channel_dt

        start = _parse_channel_dt(getattr(channel, "event_date", None))
        if start is None:
            return False
        if now < start:
            return False

        event_id = getattr(channel, "event_id", None)
        state = None
        if event_id:
            eid = str(event_id)
            state = event_states.get(eid)
            if state is None and "-" in eid:
                # Segment channels carry "<event>-<segment>" (#514).
                state = event_states.get(eid.rsplit("-", 1)[0])
        if state == "live":
            return True
        if state in ("final", "cancelled", "postponed"):
            return False

        end = _parse_channel_dt(getattr(channel, "event_end_estimate", None))
        if end is None:
            sport = getattr(channel, "sport", None)
            timing = getattr(self, "_timing_manager", None)
            durations = getattr(timing, "sport_durations", None) or {}
            default_hours = getattr(timing, "default_duration_hours", None) or 3.0
            hours = get_sport_duration(sport, durations, default_hours) if sport else default_hours
            end = start + timedelta(hours=hours)
        return now < end

    @staticmethod
    def _stream_verdict(
        s: Any,
        *,
        stream_id: int,
        group_id: int,
        channel_event_id: str | None,
        current_streams: dict[int, dict],
        current_ids_set: set[int],
        filtered_out: dict[int, str],
        stream_event_map: dict[int, set[str]],
        is_channel_source: bool,
        changed_only: bool,
    ) -> tuple[str, Any]:
        """Classify one attached stream against this run's pool.

        Returns ``("valid", None)``, ``("renamed", new_name)``,
        ``("missing", None)`` or ``("changed", {...})`` where the dict carries
        ``reason`` in {event_rotated, content_changed, filtered}. Pure: the
        caller decides what to do with the verdict (a live event defers it).
        """
        from teamarr.consumers.stream_match_cache import compute_fingerprint

        stored_name = getattr(s, "stream_name", None)

        def _changed(reason: str, new_name: str) -> tuple[str, dict]:
            return (
                "changed",
                {"stream": s, "old_name": stored_name, "new_name": new_name, "reason": reason},
            )

        def _rotated_elsewhere() -> set[str] | None:
            if stream_event_map and channel_event_id:
                matched_events = stream_event_map.get(stream_id)
                if matched_events and channel_event_id not in matched_events:
                    return matched_events
            return None

        # Cross-group stream: not in this group's M3U pool
        is_cross_group = s.source_group_id is not None and s.source_group_id != group_id
        if is_cross_group or is_channel_source:
            # No authoritative M3U pool for this stream (other group's stream,
            # or channel-source derived pool): skip the "missing from M3U"
            # check. But still check event rotation if we have match data.
            rotated = _rotated_elsewhere()
            if rotated:
                return _changed("event_rotated", f"rotated: {sorted(rotated)[0]}")
            return ("valid", None)

        if stream_id not in current_ids_set:
            if changed_only:
                # Absence is not evidence on the zero-match path.
                return ("valid", None)
            return ("missing", None)

        # Stream exists in M3U — check for event rotation or name change
        current_stream = current_streams.get(stream_id, {})
        current_name = current_stream.get("name", "")

        # Still in the M3U but failing this group's filters (#1174). On the
        # normal path that is an explicit removal (a user's exclude regex, a
        # stale flag); on the zero-match path only a changed name counts.
        filter_reason = filtered_out.get(stream_id)
        if filter_reason is not None:
            if not changed_only:
                return _changed("filtered", filter_reason)
            if stored_name and current_name and stored_name != current_name:
                stored_fp = compute_fingerprint(group_id, stream_id, stored_name)
                current_fp = compute_fingerprint(group_id, stream_id, current_name)
                if stored_fp != current_fp:
                    return _changed("content_changed", current_name)
            return ("valid", None)

        # Event-aware validation (when match data available). Rotation = the
        # stream's current match set no longer CONTAINS this channel's event
        # (fanned feeds match many).
        rotated = _rotated_elsewhere()
        if rotated:
            logger.debug(
                "[LIFECYCLE] Stream %d rotated: channel event=%s, now matched to=%s",
                stream_id,
                channel_event_id,
                sorted(rotated),
            )
            return _changed("event_rotated", current_name)

        # Name change detection
        if stored_name and current_name and stored_name != current_name:
            # Name changed — check if it's still the same event
            if stream_event_map:
                matched_events = stream_event_map.get(stream_id)
                if matched_events and (not channel_event_id or channel_event_id in matched_events):
                    return ("renamed", current_name)

            # Fingerprint-based fallback (no match data or unmatched stream)
            stored_fp = compute_fingerprint(group_id, stream_id, stored_name)
            current_fp = compute_fingerprint(group_id, stream_id, current_name)
            if stored_fp != current_fp:
                return _changed("content_changed", current_name)

        return ("valid", None)

    def cleanup_deleted_streams(
        self,
        group_id: int,
        current_streams: dict[int, dict],
        matched_streams: list[dict] | None = None,
        *,
        is_channel_source: bool = False,
        changed_only: bool = False,
        filtered_out: dict[int, str] | None = None,
        event_states: dict[str, str] | None = None,
        streaming_only_exclusions: set[tuple[str, str, int]] | None = None,
    ) -> StreamProcessResult:
        """Clean up channels for streams that no longer exist, changed content, or rotated events.

        Runs regardless of delete_timing because missing/rotated streams should
        trigger immediate removal.

        When matched_streams is provided, performs event-aware validation:
        - Streams matched to a different event than the channel → removed (content rotated)
        - Streams with changed names but same event → name updated, kept
        - Streams with changed names and no event match data → removed (suspicious)

        When matched_streams is None, falls back to fingerprint-only behavior.

        Args:
            group_id: Event EPG group ID
            current_streams: Dict mapping stream_id -> stream_data with 'name' field
            matched_streams: Optional list of matched stream dicts with event data
            is_channel_source: True for the hidden Dispatcharr-channels source
                group. Its "pool" is DERIVED from the stream->channel map, not
                an M3U listing, so absence from it must never be read as
                "removed from source" (#512) — a pool-construction gap would
                cascade into channel deletion. Rotation checks still apply;
                stale channels fall to their scheduled event-end deletion.
            changed_only: Only act on streams that are PRESENT in
                ``current_streams`` with different content; never read absence
                from the pool as "removed from source". This is the zero-match
                mode (#907): a group whose run matched nothing still has to
                detach a rotated stream — a provider that reuses a Dispatcharr
                stream id for the next event (WorldSBK → snooker) leaves the
                old attachment on the old channel forever otherwise, because
                nothing about that state ever changes between runs. But a
                zero-match pool is also exactly what a pattern mis-bind or a
                half-refreshed M3U looks like (#450), so on this path the
                pool is evidence of what a stream IS, never of what is gone.
            filtered_out: stream_id -> filter reason for streams that ARE in
                ``current_streams`` (the unfiltered M3U list, #1174) but did
                not pass this group's filters. On the normal path such a
                stream is detached with an explicit ``filtered`` reason — a
                user's exclude regex must still take effect — which is what
                its absence from the old, filtered pool used to do by
                accident. On the ``changed_only`` path a filter verdict alone
                is never evidence; only a changed name (content) is.
            event_states: event id -> provider status state for this run's
                events. A channel whose event is in progress keeps every
                stream it has (#1174): a provider that re-slots its numbered
                streams for tomorrow while tonight's game is still on renames
                the stream, but the stream keeps carrying tonight's game until
                it ends. Detachment happens on the first run after the event.
            streaming_only_exclusions: Explicit (provider, event id, stream id)
                exclusions from this source's team-name matching.

        Returns:
            StreamProcessResult with deleted channels and errors
        """
        from teamarr.consumers.stream_match_cache import compute_fingerprint
        from teamarr.database.channel_numbers import get_global_consolidation_mode
        from teamarr.database.channels import (
            get_all_channel_streams,
            get_managed_channels_for_group,
            get_user_removed_stream_ids,
            log_channel_history,
            remove_stream_from_channel,
            update_stream_name,
        )

        result = StreamProcessResult()
        current_ids_set = set(current_streams.keys())
        filtered_out = filtered_out or {}
        event_states = event_states or {}
        streaming_only_exclusions = streaming_only_exclusions or set()
        now = datetime.now(UTC)

        # Reverse index: stream_id → event_ids (from current match results).
        # Multi-valued (#316): a fanned stream (tennis court/round feed, EPG
        # time-share) legitimately matches MANY events per run — a single-value
        # map kept only the last one, so every other channel it fed looked
        # "rotated" and was deleted and recreated each generation.
        stream_event_map: dict[int, set[str]] = {}
        # And the other way round, event_id → stream ids matched to it this
        # run: a channel about to lose every stream is kept when one of these
        # is on its way in (#955).
        event_stream_map: dict[str, set[int]] = {}
        if matched_streams:
            for ms in matched_streams:
                stream_info = ms.get("stream", {})
                sid = stream_info.get("id") if isinstance(stream_info, dict) else None
                event = ms.get("event")
                # Key must mirror channel identity (_effective_event_id):
                # segment expansion writes the canonical "segment" key (#514) —
                # "card_segment" is the raw classifier field and is absent for
                # racing, which made every segmented channel look rotated.
                segment = ms.get("segment")
                if sid and event:
                    eid = f"{event.id}-{segment}" if segment else str(event.id)
                    stream_event_map.setdefault(sid, set()).add(eid)
                    event_stream_map.setdefault(eid, set()).add(sid)

        try:
            with self._db_factory() as conn:
                # Get all active channels for the group (including cross-group streams)
                channels = get_managed_channels_for_group(conn, group_id)
                # A replacement stream joins the existing channel only when
                # streams consolidate per event; in separate mode it gets a
                # channel of its own, so there is nothing to keep this one for.
                consolidating = get_global_consolidation_mode(conn) == "consolidate"

                channel_ids = [channel.id for channel in channels]
                members = get_all_channel_streams(conn, channel_ids)
                # Channels the user took a stream off (#1173). Such a channel
                # is never deleted for having no streams left: a new channel
                # for the event would not carry the removal, and the removed
                # stream would be attached to it in the same run.
                user_removed = get_user_removed_stream_ids(conn, channel_ids)
                # Streams the user marked "no event" (#1160). The matcher
                # stops matching them, but nothing detached one that was
                # already on a channel, since a stream that matches nothing
                # is not "rotated". Keyed like the matcher's own lookup:
                # source group, stream id and the stream's current name.
                skipped_fingerprints = self._user_skipped_fingerprints(conn)

                def _skipped_by_user(s: Any, stream_id: int) -> bool:
                    if not skipped_fingerprints:
                        return False
                    source_id = s.source_group_id if s.source_group_id is not None else group_id
                    name = getattr(s, "stream_name", None)
                    if source_id == group_id and stream_id in current_streams:
                        name = current_streams[stream_id].get("name") or name
                    if not name:
                        return False
                    return compute_fingerprint(source_id, stream_id, name) in skipped_fingerprints

                for channel in channels:
                    streams = members.get(channel.id, [])
                    emptied_by_user = bool(user_removed.get(channel.id))

                    # A live event holds on to its streams (#1174) unless an
                    # explicit user decision excludes one.
                    live = self._event_in_progress(channel, event_states, now)

                    if not streams:
                        # Legacy fallback: check primary_stream_id
                        primary_id = getattr(channel, "primary_stream_id", None)
                        if changed_only or live or emptied_by_user:
                            continue
                        if primary_id and primary_id not in current_ids_set:
                            success = self.delete_managed_channel(
                                conn,
                                channel.id,
                                reason="primary stream removed",
                            )
                            if success:
                                result.deleted.append(
                                    {
                                        "channel_id": channel.dispatcharr_channel_id,
                                        "channel_number": channel.channel_number,
                                        "channel_name": channel.channel_name,
                                        "reason": "primary stream no longer exists",
                                    }
                                )
                        continue

                    # Determine channel's event identity for rotation detection
                    channel_event_id = getattr(channel, "event_id", None)
                    if channel_event_id:
                        channel_event_id = str(channel_event_id)

                    # Categorize streams: valid, missing, changed/rotated
                    valid_streams = []
                    missing_streams = []
                    changed_streams = []

                    for s in streams:
                        stream_id = getattr(s, "dispatcharr_stream_id", None)
                        if not stream_id:
                            continue
                        if _skipped_by_user(s, stream_id):
                            # The user's own decision, so a live event does
                            # not hold it and the zero-match path applies it.
                            changed_streams.append(
                                {
                                    "stream": s,
                                    "old_name": getattr(s, "stream_name", None),
                                    "new_name": getattr(s, "stream_name", None),
                                    "reason": "user_skipped",
                                }
                            )
                            continue
                        if (
                            streaming_only_exclusions
                            and (channel.event_provider, channel_event_id, stream_id)
                            in streaming_only_exclusions
                            and s.source_group_id == group_id
                            and s.match_type == "team"
                            and s.match_method != "epg"
                        ):
                            # An explicit source rule, even on a zero-match run.
                            changed_streams.append(
                                {"stream": s, "reason": "streaming_only_team_feed"}
                            )
                            continue
                        verdict, payload = self._stream_verdict(
                            s,
                            stream_id=stream_id,
                            group_id=group_id,
                            channel_event_id=channel_event_id,
                            current_streams=current_streams,
                            current_ids_set=current_ids_set,
                            filtered_out=filtered_out,
                            stream_event_map=stream_event_map,
                            is_channel_source=is_channel_source,
                            changed_only=changed_only,
                        )
                        if verdict == "valid":
                            valid_streams.append(s)
                        elif verdict == "renamed":
                            # Same event, just renamed — update stored name, keep
                            update_stream_name(conn, channel.id, stream_id, payload)
                            valid_streams.append(s)
                        elif live:
                            # Mid-event: the stream still carries this game no
                            # matter what its name says now (#1174). Hold it;
                            # the first run after the event applies the verdict.
                            logger.info(
                                "[LIFECYCLE] Stream %d kept on live event %s ('%s'): %s deferred",
                                stream_id,
                                channel_event_id,
                                channel.channel_name,
                                verdict if verdict == "missing" else payload.get("reason"),
                            )
                            valid_streams.append(s)
                        elif verdict == "missing":
                            missing_streams.append(s)
                        else:
                            changed_streams.append(payload)

                    # Combine missing and changed streams for removal
                    streams_to_remove = missing_streams + [c["stream"] for c in changed_streams]

                    # A provider that re-issues a game under a new stream id
                    # every hour ("NHL GP 06" → "GP 10" → "GP 09") leaves the
                    # channel's only stream missing while the same run has
                    # already matched its replacement. Deleting here and
                    # creating in the next step gave the event a new
                    # Dispatcharr channel each time — 42 in two weeks on a
                    # live install (#955). Keep the channel; the stale stream
                    # is removed below and the create step attaches the new
                    # one to the channel it finds. If nothing does attach
                    # (keyword or feed channel the replacement does not
                    # belong to), the empty channel goes on the next run.
                    removing_ids = {
                        getattr(s, "dispatcharr_stream_id", None) for s in streams_to_remove
                    }
                    replacement_arriving = bool(
                        consolidating
                        and channel_event_id
                        and event_stream_map.get(channel_event_id, set()) - removing_ids
                    )
                    if not valid_streams and streams_to_remove and replacement_arriving:
                        logger.info(
                            "[LIFECYCLE] Keeping channel '%s': %d stream(s) gone, "
                            "replacement matched for event %s this run",
                            channel.channel_name,
                            len(streams_to_remove),
                            channel_event_id,
                        )

                    if (
                        not valid_streams
                        and streams_to_remove
                        and not replacement_arriving
                        and not emptied_by_user
                    ):
                        # All streams gone or changed - delete channel
                        reasons = []
                        if missing_streams:
                            reasons.append(f"{len(missing_streams)} missing")
                        rotated = [c for c in changed_streams if c.get("reason") == "event_rotated"]
                        content = [
                            c for c in changed_streams if c.get("reason") == "content_changed"
                        ]
                        filtered = [c for c in changed_streams if c.get("reason") == "filtered"]
                        skipped = [c for c in changed_streams if c.get("reason") == "user_skipped"]
                        if any(c["reason"] == "streaming_only_team_feed" for c in changed_streams):
                            reasons.append("team feeds skipped for a streaming-only game")
                        if skipped:
                            reasons.append(f"{len(skipped)} marked no event")
                        if rotated:
                            reasons.append(f"{len(rotated)} rotated")
                        if content:
                            reasons.append(f"{len(content)} content-changed")
                        if filtered:
                            reasons.append(f"{len(filtered)} filtered")
                        reason_str = ", ".join(reasons) or "all streams removed"

                        success = self.delete_managed_channel(
                            conn,
                            channel.id,
                            reason=reason_str,
                        )
                        if success:
                            result.deleted.append(
                                {
                                    "channel_id": channel.dispatcharr_channel_id,
                                    "channel_number": channel.channel_number,
                                    "channel_name": channel.channel_name,
                                    "reason": reason_str,
                                }
                            )
                        else:
                            result.errors.append(
                                {
                                    "channel_id": channel.dispatcharr_channel_id,
                                    "error": "Failed to delete channel",
                                }
                            )

                    elif streams_to_remove:
                        # Some streams gone/changed - remove them from channel
                        for s in missing_streams:
                            stream_id = getattr(s, "dispatcharr_stream_id", None)
                            if stream_id:
                                remove_stream_from_channel(conn, channel.id, stream_id)
                                if channel.dispatcharr_channel_id:
                                    self._remove_stream_from_dispatcharr_channel(
                                        channel.dispatcharr_channel_id,
                                        stream_id,
                                    )
                                log_channel_history(
                                    conn=conn,
                                    managed_channel_id=channel.id,
                                    change_type="stream_removed",
                                    change_source="lifecycle",
                                    notes=f"Stream {stream_id} no longer exists in M3U",
                                )

                        for changed in changed_streams:
                            s = changed["stream"]
                            stream_id = getattr(s, "dispatcharr_stream_id", None)
                            reason = changed.get("reason", "content_changed")
                            if stream_id:
                                remove_stream_from_channel(conn, channel.id, stream_id)
                                if channel.dispatcharr_channel_id:
                                    self._remove_stream_from_dispatcharr_channel(
                                        channel.dispatcharr_channel_id,
                                        stream_id,
                                    )
                                if reason == "event_rotated":
                                    notes = f"Stream {stream_id} rotated to different event"
                                elif reason == "user_skipped":
                                    notes = f"Stream {stream_id} marked 'no event' by the user"
                                elif reason == "streaming_only_team_feed":
                                    notes = f"Team stream {stream_id} skipped: streaming-only game"
                                elif reason == "filtered":
                                    notes = (
                                        f"Stream {stream_id} filtered out: {changed['new_name']}"  # noqa: E501
                                    )
                                else:
                                    notes = f"Stream {stream_id} content changed: '{changed['old_name']}' -> '{changed['new_name']}'"  # noqa: E501
                                log_channel_history(
                                    conn=conn,
                                    managed_channel_id=channel.id,
                                    change_type="stream_removed",
                                    change_source="lifecycle",
                                    notes=notes,
                                )
                                logger.debug(
                                    "Removed stream %d from channel '%s': %s",
                                    stream_id,
                                    channel.channel_name,
                                    reason,
                                )

                        result.streams_removed.append(
                            {
                                "channel_id": channel.dispatcharr_channel_id,
                                "channel_name": channel.channel_name,
                                "streams_removed": len(streams_to_remove),
                                "missing": len(missing_streams),
                                "content_changed": len(changed_streams),
                            }
                        )

        except Exception as e:
            logger.exception(f"Error cleaning up deleted streams for group {group_id}")
            result.errors.append({"error": str(e)})

        if result.deleted:
            logger.info(
                "[LIFECYCLE] Deleted %d channels with missing/changed/rotated streams",
                len(result.deleted),
            )

        return result

    def cleanup_orphan_dispatcharr_channels(self) -> dict:
        """Clean up orphan channels in Dispatcharr.

        V1 Parity: Runs every EPG generation to find and delete orphan channels.

        Orphan channels are Dispatcharr channels with teamarr-event-* tvg_id
        that aren't tracked (or are tracked as deleted) in our DB.

        These can occur when:
        - Dispatcharr delete API call failed but DB was marked deleted
        - Same event got a new channel, old one wasn't cleaned up
        - Manual intervention or bugs

        Returns:
            Dict with 'deleted' count and 'errors' list
        """
        from teamarr.database.channels import get_all_managed_channels

        result = {"deleted": 0, "errors": []}

        if not self._channel_manager:
            return result

        try:
            with self._db_factory() as conn:
                # Get all teamarr channels from Dispatcharr
                with self._dispatcharr_lock:
                    all_dispatcharr = self._channel_manager.get_channels()

                teamarr_channels = [
                    c for c in all_dispatcharr if (c.tvg_id or "").startswith("teamarr-event-")
                ]

                if not teamarr_channels:
                    return result

                # Get active DB channels (by dispatcharr_channel_id and UUID)
                db_channels = get_all_managed_channels(conn, include_deleted=False)
                active_ids = {
                    c.dispatcharr_channel_id for c in db_channels if c.dispatcharr_channel_id
                }
                active_uuids = {c.dispatcharr_uuid for c in db_channels if c.dispatcharr_uuid}

                # Find orphans
                orphans = [
                    c
                    for c in teamarr_channels
                    if c.id not in active_ids and (not c.uuid or c.uuid not in active_uuids)
                ]

                if not orphans:
                    return result

                logger.info(
                    "[LIFECYCLE] Found %d orphan Dispatcharr channel(s) to clean up", len(orphans)
                )

                for orphan in orphans:
                    try:
                        with self._dispatcharr_lock:
                            delete_result = self._channel_manager.delete_channel(orphan.id)

                        is_success = delete_result.success
                        is_not_found = "not found" in str(delete_result.error or "").lower()
                        if is_success or is_not_found:
                            result["deleted"] += 1
                            logger.debug(
                                f"Deleted orphan channel #{orphan.channel_number} - {orphan.name}"
                            )
                        else:
                            result["errors"].append(
                                {
                                    "channel_id": orphan.id,
                                    "channel_name": orphan.name,
                                    "error": delete_result.error,
                                }
                            )
                    except Exception as e:
                        result["errors"].append(
                            {
                                "channel_id": orphan.id,
                                "channel_name": orphan.name,
                                "error": str(e),
                            }
                        )

        except Exception as e:
            logger.exception("Error cleaning up orphan Dispatcharr channels")
            result["errors"].append({"error": str(e)})

        if result["deleted"] > 0:
            logger.info("[LIFECYCLE] Cleaned up %d orphan Dispatcharr channels", result["deleted"])

        return result

    def cleanup_disabled_groups(self) -> dict:
        """Clean up streams/channels from disabled or deleted event groups.

        When a group is DISABLED, its contribution is cleaned up at the next EPG
        generation (so users can re-enable without losing everything). The cleanup
        is STREAM-LEVEL: detach only the disabled group's streams from each channel,
        then delete the channel only if it has no active streams left. This protects
        consolidated/multi-source channels — disabling one source must not delete a
        channel still fed by other enabled groups (teamarr-5xou).

        Deleted sources no longer have a group row, but active memberships can
        still carry their source ID (#1372). Apply the same stream-level cleanup.

        Returns:
            Dict with 'deleted', 'detached', and 'errors' lists/counts
        """
        from teamarr.database.channels import (
            get_channel_streams,
            get_managed_channels_for_group,
            remove_stream_from_channel,
        )
        from teamarr.database.channels.crud import get_deleted_source_ids_with_active_streams
        from teamarr.database.groups import get_all_groups

        result: dict = {"deleted": [], "detached": 0, "errors": []}

        try:
            with self._db_factory() as conn:
                all_groups = get_all_groups(conn, include_disabled=True)
                sources = [
                    (g.id, g.name, f"Group '{g.name}' disabled")
                    for g in all_groups
                    if not g.enabled
                ]
                sources.extend(
                    (source_id, f"#{source_id}", f"Source group #{source_id} deleted")
                    for source_id in get_deleted_source_ids_with_active_streams(conn)
                )
                if not sources:
                    return result

                logger.info("Checking %d disabled or deleted sources for cleanup", len(sources))

                for group_id, group_name, reason in sources:
                    # Channels touched by this group (created by it OR carrying its streams).
                    channels = get_managed_channels_for_group(conn, group_id, include_deleted=False)

                    for channel in channels:
                        try:
                            active = get_channel_streams(conn, channel.id)
                            from_group = [s for s in active if s.source_group_id == group_id]

                            if len(from_group) == len(active):
                                # Confirm the channel deletion before clearing its last
                                # memberships. A failed delete must leave a deleted source
                                # discoverable so the next generation can retry it.
                                if self.delete_managed_channel(conn, channel.id, reason=reason):
                                    result["detached"] += len(from_group)
                                    result["deleted"].append(
                                        {
                                            "group": group_name,
                                            "channel_number": channel.channel_number,
                                            "channel_name": channel.channel_name,
                                        }
                                    )
                                continue

                            # Detach only this group's streams (Dispatcharr + DB).
                            for stream in from_group:
                                if channel.dispatcharr_channel_id:
                                    self._remove_stream_from_dispatcharr_channel(
                                        channel.dispatcharr_channel_id,
                                        stream.dispatcharr_stream_id,
                                    )
                                remove_stream_from_channel(
                                    conn,
                                    channel.id,
                                    stream.dispatcharr_stream_id,
                                    reason=reason,
                                )
                                result["detached"] += 1
                            if from_group:
                                conn.commit()
                        except Exception as e:
                            result["errors"].append(
                                {
                                    "group": group_name,
                                    "channel_id": channel.dispatcharr_channel_id,
                                    "error": str(e),
                                }
                            )

        except Exception as e:
            logger.exception("Error cleaning up disabled or deleted sources")
            result["errors"].append({"error": str(e)})

        if result["deleted"] or result["detached"]:
            logger.info(
                "Source cleanup: detached %d stream(s), deleted %d channel(s)",
                result["detached"],
                len(result["deleted"]),
            )

        return result
