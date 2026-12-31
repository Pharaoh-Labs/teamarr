"""Channel settings sync path — keeps existing channels aligned with config.

Re-resolves every channel property (name, number, group, streams, tvg_id,
delete time, profiles, logo, stream profile) against current templates and
settings, pushing drift fixes to Dispatcharr closed-loop (DB only persists
what Dispatcharr confirmed). Also owns post-refresh EPG association.
"""

import json
import logging
from sqlite3 import Connection
from typing import Any

from teamarr.core import Event
from teamarr.utilities.broadcasts import has_local_broadcast
from teamarr.utilities.channel_numbers import wire_channel_number
from teamarr.utilities.sports import template_duration_override

from ._host import _LifecycleHost
from .stream_profiles import resolve_channel_stream_profile
from .types import StreamProcessResult, generate_event_tvg_id

logger = logging.getLogger(__name__)


class ChannelSyncer(_LifecycleHost):
    """Syncs existing channels' settings and EPG links to Dispatcharr.

    Mixin for ChannelLifecycleService — relies on the coordinator's managers,
    lock, timing manager, dynamic resolver and helper methods.
    """

    def _sync_channel_settings(
        self,
        conn: Connection,
        existing: Any,
        stream: dict,
        event: Event,
        group_config: dict,
        template: dict | None,
        segment: str | None = None,
        stream_windowed: bool = False,
        sync_stream: bool = True,
    ) -> StreamProcessResult:
        """Sync channel settings from group/template to Dispatcharr.

        stream_windowed: True when the stream is time-windowed (EPG-matched,
        attach_at set). Windowed membership is owned by the window sync in
        stream ordering — the drift-add here must not fight it (an out-of-window
        stream is correctly absent from Dispatcharr, not drift).

        V1 Parity: Syncs all 9 channel properties:
        | Source              | Dispatcharr Field    | Handling                    |
        |---------------------|---------------------|-----------------------------|
        | template            | name                | Template variable resolution|
        | managed_channels    | channel_number      | DB is source of truth       |
        | league_config/group | channel_group_id    | Per-league → group → global |
        | current_stream      | streams             | M3U ID lookup               |
        | league_config/group | channel_profile_ids | Per-league → group → global |
        | template            | logo_id             | Upload/update if different  |
        | event_id            | tvg_id              | Ensures EPG matching        |
        | top active stream   | stream_profile_id   | Override or global default    |
        """
        from teamarr.database.channels import (
            keyword_display_value,
            log_channel_history,
            stream_removed_by_user,
            update_managed_channel,
        )
        from teamarr.database.channels.streams import (
            stream_held_back_by_limit,
            stream_ordering_enabled,
        )

        result = StreamProcessResult()

        if not self._channel_manager:
            return result

        try:
            with self._dispatcharr_lock:
                current_channel = self._channel_manager.get_channel(existing.dispatcharr_channel_id)
                if not current_channel:
                    return result

            update_data = {}
            db_updates = {}
            changes_made = []

            from teamarr.database.settings import get_dispatcharr_settings as _get_ds

            _ds = _get_ds(conn)

            # 1. Check channel name (template resolution) - V1 parity
            matched_keyword = getattr(existing, "exception_keyword", None)

            # Resolve feed team for name generation (from stored feed_team_id)
            sync_feed_team = None
            sync_feed_label_style = None
            stored_feed_team_id = getattr(existing, "feed_team_id", None)
            if stored_feed_team_id and event:
                from teamarr.database.settings import get_feed_separation_settings

                with self._db_factory() as settings_conn:
                    fs = get_feed_separation_settings(settings_conn)
                    if fs.enabled:
                        sync_feed_label_style = fs.label_style
                        if event.home_team and event.home_team.id == stored_feed_team_id:
                            sync_feed_team = event.home_team
                        elif event.away_team and event.away_team.id == stored_feed_team_id:
                            sync_feed_team = event.away_team

            expected_name = self._generate_channel_name(
                event,
                template,
                matched_keyword,
                segment,
                feed_team=sync_feed_team,
                feed_label_style=sync_feed_label_style,
                untagged_label=_ds.untagged_keyword_label,
            )
            if expected_name != current_channel.name:
                update_data["name"] = expected_name
                db_updates["channel_name"] = expected_name
                changes_made.append(f"name: {current_channel.name} → {expected_name}")

            # 2. Check channel number - Teamarr DB is source of truth
            # Compared as exact numbers: Dispatcharr reports "8121.0" for 8121,
            # and a keyword sub-channel holds "8121.1" (#1290), which must not
            # be read as its main channel's number.
            expected_number = wire_channel_number(existing.channel_number)
            current_number = wire_channel_number(current_channel.channel_number)
            if expected_number and expected_number != current_number:
                update_data["channel_number"] = expected_number
                changes_made.append(f"number: {current_number} → {expected_number}")

            # 3. Check channel_group_id (supports dynamic sport/league resolution)
            # Use global defaults from settings, then per-league overrides
            channel_group_mode = _ds.default_channel_group_mode or "static"
            static_group_id = _ds.default_channel_group_id
            event_sport = getattr(event, "sport", None)
            event_league = getattr(event, "league", None)

            # Per-league subscription config overrides
            effective_group_mode = channel_group_mode
            effective_group_id = static_group_id
            if event_league and hasattr(self, "_league_configs"):
                lc = self._league_configs.get(event_league)
                if lc:
                    if lc.channel_group_id is not None:
                        effective_group_id = lc.channel_group_id
                    if lc.channel_group_mode is not None:
                        effective_group_mode = lc.channel_group_mode
            # A pinned block's own group outranks both (#950) — same call as
            # the create path, or the channel would flip groups every run.
            block_group = self._pinned_block_group(
                event,
                getattr(existing, "segment", None),
                matched_keyword,
                getattr(existing, "tournament_id", None),
            )
            if block_group is not None:
                if block_group[0] is not None:
                    effective_group_id = block_group[0]
                effective_group_mode = block_group[1]

            # Resolve dynamic group ID (creates group in Dispatcharr if needed)
            new_group_id = self._dynamic_resolver.resolve_channel_group(
                mode=effective_group_mode,
                static_group_id=effective_group_id,
                event_sport=event_sport,
                event_league=event_league,
                event=event,
                exception_keyword=keyword_display_value(
                    matched_keyword, _ds.untagged_keyword_label
                ),
            )

            old_group_id = current_channel.channel_group_id
            # An unresolved group must not block the other settings updates.
            if new_group_id is not None and new_group_id != old_group_id:
                update_data["channel_group_id"] = new_group_id
                changes_made.append(f"channel_group_id: {old_group_id} → {new_group_id}")
            # Keep the stored group in step (#950). The move used to reach
            # Dispatcharr only, so the row kept the group from creation and
            # reconciliation reported every moved channel as drift on every
            # run. Compared against the stored value, not Dispatcharr's, so a
            # row already left behind is repaired too. Dropped with the rest
            # of db_updates if the Dispatcharr update fails.
            if new_group_id is not None and new_group_id != getattr(
                existing, "channel_group_id", None
            ):
                db_updates["channel_group_id"] = new_group_id

            # 4. Check streams (M3U ID sync) - V1 parity
            # Skipped for time-windowed streams: their membership flips with the
            # attach/detach window (owned by the ordering-phase window sync), so
            # "missing from Dispatcharr" is the CORRECT closed-window state — the
            # old unconditional re-add fought the window sync every run.
            stream_id = stream.get("id") if stream else None
            if sync_stream and stream_id and not stream_windowed:
                # streams is already tuple[int, ...] of stream IDs
                ch_streams = current_channel.streams
                current_stream_ids = list(ch_streams) if ch_streams else []
                if stream_id not in current_stream_ids and stream_removed_by_user(
                    conn, existing.id, stream_id
                ):
                    # Not drift: the user took this stream off this channel
                    # (#1173), so Dispatcharr lacking it is the wanted state.
                    pass
                elif stream_id not in current_stream_ids and stream_held_back_by_limit(
                    conn, existing.id, stream_id
                ):
                    # Not drift: the stream limit holds it back (#1170). The
                    # ordering pass attaches it when it ranks inside the limit;
                    # pushing it here would add it every run for that pass to
                    # take off again.
                    pass
                elif stream_id not in current_stream_ids:
                    # Stream drift — Dispatcharr is missing a stream the DB expects.
                    # The fix is Dispatcharr-side (push the stream back via update_data);
                    # DB stream membership lives in managed_channel_streams (written by
                    # add_stream_to_channel during matching), NOT a column on
                    # managed_channels. A V1-parity leftover used to write
                    # db_updates["dispatcharr_stream_id"] here, but that column only
                    # exists on managed_channel_streams — it raised "no such column" on
                    # every drift fix and aborted the sync (bead 91l).
                    if not stream_ordering_enabled(conn):
                        # Ordering off (#1321): add to the order Dispatcharr
                        # holds now, not the one cached at the run's start.
                        fresh = self._channel_manager.get_channel(
                            existing.dispatcharr_channel_id, use_cache=False
                        )
                        if fresh is not None:
                            current_stream_ids = list(fresh.streams or ())
                    new_streams = current_stream_ids + [
                        sid for sid in [stream_id] if sid not in current_stream_ids
                    ]
                    update_data["streams"] = new_streams
                    changes_made.append(f"streams: added {stream_id}")
                    self._stream_drift_fix_count += 1
                    logger.info(
                        "[STREAM_AUDIT] sync_settings drift fix: ch='%s' (d_id=%s) "
                        "stream_id=%d not in cached_streams=%s → setting to %s",
                        existing.channel_name,
                        existing.dispatcharr_channel_id,
                        stream_id,
                        current_stream_ids,
                        new_streams,
                    )

            # Note: Stream ordering is applied as a final step after all matching
            # See generation.py Step 3b - this ensures all streams from all groups
            # are considered together when computing final order

            # 5. Check tvg_id (regenerate with keyword + feed_team_id to migrate
            # old-format tvg_ids; feed_team_id keeps feed-separated channels distinct)
            event_id = event.id
            event_provider = getattr(event, "provider", "espn")
            stored_feed_team_id_for_tvg = getattr(existing, "feed_team_id", None)
            expected_tvg_id = generate_event_tvg_id(
                event_id,
                event_provider,
                segment,
                matched_keyword,
                stored_feed_team_id_for_tvg,
            )
            if expected_tvg_id != existing.tvg_id:
                db_updates["tvg_id"] = expected_tvg_id
            if expected_tvg_id != current_channel.tvg_id:
                update_data["tvg_id"] = expected_tvg_id
                changes_made.append(f"tvg_id: {current_channel.tvg_id} → {expected_tvg_id}")

            # 6b. Recalculate scheduled_delete_at based on current settings.
            # The template's custom duration participates (#946) — otherwise
            # this recalc would pull a template-widened delete time (set at
            # creation) back to the sport-duration one on every sync.
            duration_override = template_duration_override(template)
            expected_delete_time = self._timing_manager.calculate_delete_time(
                event, duration_override, segment
            )
            if expected_delete_time:
                expected_delete_str = expected_delete_time.isoformat()
                stored_delete_str = getattr(existing, "scheduled_delete_at", None)
                # Compare as strings (both should be ISO format)
                if stored_delete_str:
                    stored_delete_str = str(stored_delete_str)
                if expected_delete_str != stored_delete_str:
                    db_updates["scheduled_delete_at"] = expected_delete_str
                    changes_made.append("scheduled_delete_at updated")

            # Keep the stored end estimate in lockstep with the delete time
            # (#946): the cleanup pass prefers `event_end_estimate` when
            # re-deriving delete times, so a stale estimate would fight this
            # sync on the next cleanup run. Not gated on an override being
            # set — removing a custom duration must pull the estimate back.
            if event.start_time:
                expected_end = self._timing_manager.get_event_end_time(
                    event, duration_override, segment
                )
                expected_end_str = expected_end.isoformat()
                stored_end_str = getattr(existing, "event_end_estimate", None)
                if stored_end_str:
                    stored_end_str = str(stored_end_str)
                if expected_end_str != stored_end_str:
                    db_updates["event_end_estimate"] = expected_end_str
                    changes_made.append("event_end_estimate updated")

            # Keep the stored season type current (#950): re-layout resolves
            # season-conditioned pinned blocks from the row, and channels
            # created before the column existed have none. A provider answer
            # of None (soccer summary refresh) never blanks a stored value.
            event_season = getattr(event, "season_type", None)
            if event_season and event_season != getattr(existing, "season_type", None):
                db_updates["season_type"] = event_season
                changes_made.append("season_type updated")

            # Same for the tournament id (#1412): a playoff-only block resolves
            # from the row. An event without one (a provider answer that left
            # it out) never blanks a stored id.
            event_tournament = getattr(event, "tournament_id", None)
            if event_tournament and str(event_tournament) != str(
                getattr(existing, "tournament_id", None) or ""
            ):
                db_updates["tournament_id"] = str(event_tournament)
                changes_made.append("tournament_id updated")

            # Keep the local-broadcast fact current (#539): "Only when" stream
            # ordering conditions read it, a game can be picked up by a
            # national carrier after its channel exists, and channels created
            # before the column have none. An unreadable listing (None) never
            # blanks a stored answer.
            event_local = has_local_broadcast(event)
            if event_local is not None and event_local != getattr(
                existing, "has_local_broadcast", None
            ):
                db_updates["has_local_broadcast"] = event_local
                changes_made.append("has_local_broadcast updated")

            # Apply Dispatcharr updates (closed-loop: only persist DB on success)
            if update_data:
                with self._dispatcharr_lock:
                    api_ok = self._safe_update_channel(
                        existing.dispatcharr_channel_id,
                        update_data,
                        "bulk settings sync",
                    )
                if not api_ok:
                    # Don't persist DB changes — drift will be re-detected next run
                    db_updates = {}

            # Apply DB updates
            if db_updates:
                update_managed_channel(conn, existing.id, db_updates)

            conn.commit()

            # 7. Sync channel_profile_ids (compares against Dispatcharr actual state)
            self._sync_channel_profiles(
                conn,
                existing,
                event_sport,
                event_league,
                changes_made,
                current_channel=current_channel,
            )

            conn.commit()

            # 8. Sync logo
            self._sync_channel_logo(
                conn,
                existing,
                event,
                template,
                matched_keyword,
                segment,
                changes_made,
                feed_team=sync_feed_team,
                untagged_label=_ds.untagged_keyword_label,
            )

            conn.commit()

            # 9. Sync stream_profile_id
            self._sync_stream_profile(conn, existing, current_channel, changes_made)

            # Log changes if any
            if changes_made:
                result.settings_updated.append(
                    {
                        "channel_id": existing.dispatcharr_channel_id,
                        "channel_name": existing.channel_name,
                        "changes": changes_made,
                    }
                )

                # Log to history
                log_channel_history(
                    conn=conn,
                    managed_channel_id=existing.id,
                    change_type="synced",
                    change_source="epg_generation",
                    notes=f"Settings synced: {', '.join(changes_made)}",
                )

            conn.commit()

        except Exception as e:
            conn.rollback()
            logger.warning(
                "[LIFECYCLE] Error syncing settings for channel %s: %s",
                existing.channel_name,
                e,
                exc_info=True,
            )

        return result

    def _all_profile_ids(self) -> set[int] | None:
        """Full channel-profile id catalog, fetched once per run.

        Used to interpret Dispatcharr's ALL-profiles sentinel ([0]) against the
        concrete id list its reads return. None = catalog unavailable (treat as
        unverifiable rather than churning PATCHes).
        """
        if self._all_profile_ids_cache is not None:
            return self._all_profile_ids_cache
        if not self._channel_manager:
            return None
        try:
            ids = {p.id for p in self._channel_manager.list_profiles()}
        except Exception as e:
            logger.debug("[LIFECYCLE] Profile catalog fetch failed: %s", e)
            return None
        if not ids:
            return None
        self._all_profile_ids_cache = ids
        return self._all_profile_ids_cache

    def _sync_channel_profiles(
        self,
        conn: Connection,
        existing: Any,
        event_sport: str | None,
        event_league: str | None,
        changes_made: list[str],
        current_channel: Any = None,
    ) -> None:
        """Sync channel_profile_ids (supports dynamic {sport}/{league} resolution).

        Self-healing: compares against Dispatcharr's actual profile state
        (via current_channel) rather than only the local DB.  If Dispatcharr
        drifted from what the DB says, the correct profiles are pushed.

        Dispatcharr profile semantics:
          [] = NO profiles, [0] = ALL profiles (sentinel), [1,2,...] = specific IDs
        """
        from teamarr.database.channels import keyword_display_value, update_managed_channel
        from teamarr.database.settings import get_dispatcharr_settings

        dispatcharr_settings = get_dispatcharr_settings(conn)
        raw_group_profiles = dispatcharr_settings.default_channel_profile_ids

        # Per-league subscription config override for profiles
        if event_league and hasattr(self, "_league_configs"):
            lc = self._league_configs.get(event_league)
            if lc and lc.channel_profile_ids is not None:
                raw_group_profiles = lc.channel_profile_ids

        stored_profile_ids = self._parse_profile_ids(getattr(existing, "channel_profile_ids", None))

        # Resolve dynamic profile IDs (expands "{sport}" and "{league}" wildcards)
        if raw_group_profiles is not None:
            resolved_profile_ids = self._dynamic_resolver.resolve_channel_profiles(
                profile_ids=raw_group_profiles,
                event_sport=event_sport,
                event_league=event_league,
                exception_keyword=keyword_display_value(
                    getattr(existing, "exception_keyword", None),
                    dispatcharr_settings.untagged_keyword_label,
                ),
            )
            effective_profile_ids = resolved_profile_ids if resolved_profile_ids else []
        else:
            effective_profile_ids = [0]

        # Self-healing: also compare against Dispatcharr's actual state.
        # If the Dispatcharr API returned channel_profile_ids, use that as truth
        # instead of relying only on our DB (which may be stale/desynced).
        dispatcharr_profile_ids = None
        if current_channel and current_channel.channel_profile_ids is not None:
            dispatcharr_profile_ids = list(current_channel.channel_profile_ids)

        logger.debug(
            f"Channel '{existing.channel_name}' profile sync: "
            f"raw={raw_group_profiles}, resolved={effective_profile_ids}, "
            f"stored={stored_profile_ids}, dispatcharr={dispatcharr_profile_ids}"
        )

        # Detect drift: check both DB and Dispatcharr state
        db_in_sync = effective_profile_ids == stored_profile_ids
        dispatcharr_in_sync = (
            dispatcharr_profile_ids is None  # API didn't include field — can't check
            or sorted(effective_profile_ids) == sorted(dispatcharr_profile_ids)
        )
        if not dispatcharr_in_sync and effective_profile_ids == [0] and dispatcharr_profile_ids:
            # [0] is Dispatcharr's ALL-profiles sentinel on WRITE, but reads
            # return the expanded concrete id list — a literal comparison always
            # mismatches and re-PATCHed every channel every run (diff loop).
            # In-sync for the sentinel means "member of every profile". An EMPTY
            # Dispatcharr list stays drift (dropped from all profiles — the
            # self-healing case) and is pushed without needing the catalog.
            all_ids = self._all_profile_ids()
            dispatcharr_in_sync = (
                all_ids is None  # catalog unavailable — can't check, don't churn
                or set(dispatcharr_profile_ids) >= all_ids
            )

        if db_in_sync and dispatcharr_in_sync:
            return

        if not dispatcharr_in_sync and db_in_sync:
            logger.warning(
                "[LIFECYCLE] Profile drift detected for '%s': "
                "DB=%s but Dispatcharr=%s, pushing correct profiles %s",
                existing.channel_name,
                stored_profile_ids,
                dispatcharr_profile_ids,
                effective_profile_ids,
            )
            self._stream_drift_fix_count += 1

        logger.info(
            f"Channel '{existing.channel_name}' profiles changed: "
            f"{stored_profile_ids} → {effective_profile_ids}"
        )
        is_sentinel = effective_profile_ids in ([0], [])

        if is_sentinel:
            with self._dispatcharr_lock:
                api_ok = self._safe_update_channel(
                    existing.dispatcharr_channel_id,
                    {"channel_profile_ids": effective_profile_ids},
                    "profile sentinel update",
                )
            if not api_ok:
                return  # Don't persist DB — drift retried next run
            if effective_profile_ids == [0]:
                changes_made.append("profiles: all profiles")
            else:
                changes_made.append("profiles: no profiles")
        else:
            # Diff against what the channel is actually a member of, never
            # against the stored list alone (#894). A stored [0] is the
            # ALL-profiles sentinel, not a profile: diffing it literally
            # queued "remove from profile 0" (Dispatcharr 404s) and left the
            # channel in every real profile. And once the DB matched the
            # resolved ids, a stored-only diff queued nothing while
            # Dispatcharr still disagreed, so the drift never healed.
            if dispatcharr_profile_ids is not None:
                current_members = set(dispatcharr_profile_ids)
            elif stored_profile_ids == [0]:
                current_members = set(self._all_profile_ids() or ())
            else:
                current_members = set(stored_profile_ids)
            current_members.discard(0)

            profiles_to_add = set(effective_profile_ids) - current_members
            profiles_to_remove = current_members - set(effective_profile_ids)

            channel_id = existing.dispatcharr_channel_id
            for profile_id in sorted(profiles_to_remove):
                self._collect_profile_change(profile_id, channel_id, "remove")
                changes_made.append(f"queued remove from profile {profile_id}")

            for profile_id in sorted(profiles_to_add):
                self._collect_profile_change(profile_id, channel_id, "add")
                changes_made.append(f"queued add to profile {profile_id}")

            if profiles_to_add or profiles_to_remove:
                # Persisted by _apply_pending_profile_changes only if every
                # bulk update for this channel lands.
                self._pending_profile_db_writes[channel_id] = (
                    existing.id,
                    list(effective_profile_ids),
                )
                return

        update_managed_channel(
            conn, existing.id, {"channel_profile_ids": json.dumps(effective_profile_ids)}
        )

    def _sync_channel_logo(
        self,
        conn: Connection,
        existing: Any,
        event: Event,
        template: dict | None,
        matched_keyword: str | None,
        segment: str | None,
        changes_made: list[str],
        feed_team=None,
        untagged_label: str | None = None,
    ) -> None:
        """Sync logo — handles both updates and removals."""
        from teamarr.database.channels import update_managed_channel

        logo_url = self._resolve_logo_url(
            event,
            template,
            matched_keyword,
            segment,
            feed_team=feed_team,
            untagged_label=untagged_label,
        )
        current_logo_id = getattr(existing, "dispatcharr_logo_id", None)
        stored_logo_url = getattr(existing, "logo_url", None)

        if logo_url and self._logo_manager:
            needs_logo_update = logo_url != stored_logo_url or not current_logo_id
            if needs_logo_update:
                reason = "URL changed" if logo_url != stored_logo_url else "missing logo_id"
                logger.debug(
                    "[LIFECYCLE] Logo sync for '%s': %s (stored=%s, new=%s, logo_id=%s)",
                    existing.channel_name,
                    reason,
                    stored_logo_url,
                    logo_url,
                    current_logo_id,
                )
                with self._dispatcharr_lock:
                    logo_result = self._logo_manager.upload(
                        name=f"{existing.channel_name} Logo",
                        url=logo_url,
                    )
                    if logo_result.success and logo_result.logo:
                        new_logo_id = logo_result.logo.get("id")
                        api_ok = self._safe_update_channel(
                            existing.dispatcharr_channel_id,
                            {"logo_id": new_logo_id},
                            "logo assignment",
                        )
                        if api_ok:
                            update_managed_channel(
                                conn,
                                existing.id,
                                {"logo_url": logo_url, "dispatcharr_logo_id": new_logo_id},
                            )
                            changes_made.append("logo updated")

        elif stored_logo_url and self._logo_manager:
            with self._dispatcharr_lock:
                api_ok = self._safe_update_channel(
                    existing.dispatcharr_channel_id,
                    {"logo_id": None},
                    "logo removal",
                )
            if api_ok:
                update_managed_channel(
                    conn,
                    existing.id,
                    {"logo_url": None, "dispatcharr_logo_id": None},
                )
                changes_made.append("logo removed")

    def _sync_stream_profile(
        self,
        conn: Connection,
        existing: Any,
        current_channel: Any,
        changes_made: list[str],
    ) -> None:
        """Sync stream_profile_id from the top active stream's override or default."""
        from teamarr.database.settings import get_dispatcharr_settings

        dispatcharr_settings = get_dispatcharr_settings(conn)
        expected_stream_profile = resolve_channel_stream_profile(
            conn, existing.id, dispatcharr_settings.default_stream_profile_id
        )

        current_stream_profile = current_channel.stream_profile_id
        if expected_stream_profile != current_stream_profile:
            with self._dispatcharr_lock:
                api_ok = self._safe_update_channel(
                    existing.dispatcharr_channel_id,
                    {"stream_profile_id": expected_stream_profile},
                    "stream profile assign",
                )
            if api_ok:
                logger.debug(
                    "[LIFECYCLE] Stream profile PATCH for '%s': %s → %s",
                    existing.channel_name,
                    current_stream_profile,
                    expected_stream_profile,
                )
                changes_made.append(
                    f"stream_profile: {current_stream_profile} → {expected_stream_profile}"
                )

    def sync_stream_profiles(self) -> int:
        """Reapply stream-profile precedence after final stream ordering."""
        from teamarr.database.channels import get_all_managed_channels

        if not self._channel_manager:
            return 0
        updated = 0
        with self._db_factory() as conn:
            for channel in get_all_managed_channels(conn, include_deleted=False, core_only=True):
                if not channel.dispatcharr_channel_id:
                    continue
                with self._dispatcharr_lock:
                    current = self._channel_manager.get_channel(channel.dispatcharr_channel_id)
                if not current:
                    continue
                changes: list[str] = []
                self._sync_stream_profile(conn, channel, current, changes)
                updated += bool(changes)
        return updated

    def associate_epg_with_channels(self, epg_source_id: int | None = None) -> dict:
        """Associate EPG data with managed channels after EPG refresh.

        Looks up EPGData by tvg_id and links each channel to it. Only mappings
        that changed reach Dispatcharr as work (#855) — see
        `ChannelManager.apply_epg_associations`.
        This host-owned association intentionally covers both core and
        plugin-owned channels; it does not change plugin identity or ordering.

        Args:
            epg_source_id: Optional EPG source ID (uses default from settings if not provided)

        Returns:
            Dict with success/error counts, ``updated`` (mappings that were new
            or different) and ``new_tvg_ids`` — the guide channels Dispatcharr
            still has to parse programmes for.
        """
        from teamarr.database.channels import get_all_managed_channels

        if not self._channel_manager or not self._epg_manager:
            return {"error": "Dispatcharr not configured"}

        result: dict = {"associated": 0, "not_found": 0, "errors": 0, "updated": 0}

        with self._db_factory() as conn:
            # Get all active managed channels
            channels = get_all_managed_channels(conn, include_deleted=False)

        if not channels:
            return result

        # Build EPG data lookup from Dispatcharr (via ChannelManager)
        epg_lookup = self._channel_manager.build_epg_lookup(epg_source_id)

        associations: list[tuple[int, int]] = []
        tvg_by_channel: dict[int, str] = {}
        for channel in channels:
            if not channel.dispatcharr_channel_id or not channel.tvg_id:
                continue
            epg_data_id = (epg_lookup.get(channel.tvg_id) or {}).get("id")
            if not epg_data_id:
                result["not_found"] += 1
                continue
            associations.append((channel.dispatcharr_channel_id, epg_data_id))
            tvg_by_channel[channel.dispatcharr_channel_id] = channel.tvg_id

        try:
            with self._dispatcharr_lock:
                outcome = self._channel_manager.apply_epg_associations(associations)
        except Exception as e:  # noqa: BLE001 — association must not fail the run
            logger.warning("[LIFECYCLE] EPG association failed: %s", e)
            result["errors"] = len(associations)
            return result

        result["associated"] = outcome.applied
        result["errors"] = len(outcome.failed_channel_ids)
        result["updated"] = len(outcome.changed_channel_ids)
        result["new_tvg_ids"] = sorted(
            tvg_by_channel[cid] for cid in outcome.changed_channel_ids if cid in tvg_by_channel
        )

        if result["associated"]:
            logger.info(
                "[LIFECYCLE] EPG data linked for %d channels (%d new or changed)",
                result["associated"],
                result["updated"],
            )

        return result
