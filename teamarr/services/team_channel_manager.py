"""Lifecycle management for Teamarr-owned Team EPG channels.

Three lifecycles. ``persistent`` (default) keeps a channel for every
opted-in team. ``game_days`` (#904) keeps the *ownership row* for every
opted-in team but only the Dispatcharr channel while the team has a game
inside the event-channel lifecycle window (same create/delete thresholds and
buffers as event channels). ``in_season`` (#1206) is the same arrangement
with a wider rule: the channel exists while the team has a game inside the
Team EPG schedule look-ahead, and goes when it has none. Outside it the row
goes dormant (``sync_status='idle'``, no
channel id) and still reserves the team's channel number, so the channel
reappears with the same tvg-id, number and logo. Activation is decided from
the team's schedule, never from whether a stream happened to match — a team
channel with its own guide is the right destination on game day either way.
"""

from __future__ import annotations

import json
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from typing import Any

from teamarr.database.channel_numbers import get_channel_stability_settings
from teamarr.database.managed_team_channel_streams import (
    active_stream_ids,
    reconcile_team_streams,
)
from teamarr.database.managed_team_channels import (
    delete_managed_team_channel,
    delete_team_recording,
    get_managed_team_channel,
    list_disabled_managed_team_channels,
    list_enabled_managed_teams,
    list_recording_targets,
    list_team_recordings,
    save_team_recording,
    upsert_managed_team_channel,
)
from teamarr.database.managed_team_keyword_channels import (
    list_keyword_channels,
    reserved_keyword_numbers,
)
from teamarr.database.settings import (
    get_dispatcharr_settings,
    get_epg_settings,
    get_managed_team_channel_settings,
)
from teamarr.services.team_channel_templates import (
    resolve_team_channel_logo,
    resolve_team_channel_name,
)
from teamarr.utilities.call_metrics import Consumer, consumer_scope
from teamarr.utilities.tz import now_user, now_utc, parse_db_timestamp, to_db_utc, to_utc

logger = logging.getLogger(__name__)

# Recording window around a game (#729): start a little early, and run well
# past the estimated end — the end is an estimate and overtime is routine.
RECORDING_PRE_MINUTES = 5
RECORDING_POST_MINUTES = 45

# Dispatcharr's "every profile" sentinel (creator.py). A None setting means the
# user never narrowed profiles, which the event path also sends as [0].
_ALL_PROFILES = [0]

# Lifecycles under which a team may legitimately have no channel right now:
# the ownership row, reserved number, tvg-id and logo stay and the channel is
# decided from the team's schedule each run. Anything else is persistent.
SCHEDULE_DRIVEN_LIFECYCLES = frozenset({"game_days", "in_season"})


class TeamChannelManager:
    """Create and maintain Teamarr-owned channels for Team EPG output.

    Ownership is deliberately determined only by ``managed_team_channels``.
    A matching ``tvg_id`` on an unmapped Dispatcharr channel is a user-owned
    channel and remains untouched.

    Every Dispatcharr read that feeds a destructive decision (create because a
    channel is "missing", drop a mapping because a channel is "gone") must be
    able to say "I could not read" as distinct from "there is nothing". A
    failed list fetch returns ``None`` from ``_remote_channels`` and the sync
    is skipped for the run; a mapped channel missing from a successful list is
    re-verified with an uncached lookup before anything is recreated (#826).
    """

    def __init__(
        self,
        db_factory: Any,
        channel_manager: Any | None,
        epg_manager: Any | None = None,
        logo_manager: Any | None = None,
        dynamic_resolver: Any | None = None,
        sports_service: Any | None = None,
        unverified_team_ids: set[int] | None = None,
    ):
        """``sports_service`` answers game-day questions from the schedule the
        Team EPG stage already fetched this run; ``unverified_team_ids`` are
        teams whose guide processing errored, so their schedule cannot be
        trusted and their channel state is left exactly as it is (#826)."""
        self._sports_service = sports_service
        self._unverified_team_ids = set(unverified_team_ids or ())
        self._db_factory = db_factory
        self._channels = channel_manager
        self._epg = epg_manager
        self._logos = logo_manager
        self._resolver = dynamic_resolver
        self._warned_unresolved_profiles = False
        # (provider, event_id) -> {"name", "end"} for games matched this run (#729)
        self._recording_events: dict[tuple[str, str], dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # Dispatcharr reads that must distinguish failure from emptiness
    # ------------------------------------------------------------------

    def _remote_channels(self) -> dict[int, Any] | None:
        """All Dispatcharr channels keyed by id, or None when the read failed."""
        if self._channels is None:
            return None
        fetch = getattr(self._channels, "fetch_channels", None)
        try:
            channels = fetch() if fetch is not None else self._channels.get_channels()
        except Exception as exc:  # noqa: BLE001 - a read failure must not abort the run
            logger.warning("[TEAM_CHANNEL] Could not read Dispatcharr channels: %s", exc)
            return None
        if channels is None:
            logger.warning(
                "[TEAM_CHANNEL] Dispatcharr channel list unavailable — skipping team channel sync"
            )
            return None
        return {channel.id: channel for channel in channels}

    def _existence(self, channel_id: int) -> tuple[Any | None, bool]:
        """(channel, confirmed_absent) for one id, bypassing the list cache."""
        probe = getattr(self._channels, "get_channel_existence", None)
        if probe is None:
            return None, False
        try:
            return probe(channel_id, use_cache=False)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TEAM_CHANNEL] Could not verify channel %s: %s", channel_id, exc)
            return None, False

    # ------------------------------------------------------------------
    # Channel ownership
    # ------------------------------------------------------------------

    def sync(self, relayout: bool = False) -> dict[str, Any]:
        """Create or update enabled team channels and remove disabled ones.

        Automatic numbers follow the event channels' Number Stability setting:
        Compact re-sorts every run; Gapped/Strict hold a channel's number and
        re-sort only when the daily re-layout or a manual re-grid fires, which
        the caller reports as ``relayout`` (the event pass computes it once).
        """
        result: dict[str, Any] = {
            "created": 0,
            "synced": 0,
            "deleted": 0,
            "conflicts": 0,
            "errors": 0,
            "idle": 0,
            "hibernated": 0,
            "unavailable": False,
        }
        if not self._channels:
            return result

        remote_channels = self._remote_channels()
        if remote_channels is None:
            result["unavailable"] = True
            return result
        remote_by_tvg = {
            channel.tvg_id: channel for channel in remote_channels.values() if channel.tvg_id
        }
        occupied = {
            self._number(channel.channel_number)
            for channel in remote_channels.values()
            if self._number(channel.channel_number) is not None
        }

        with self._db_factory() as conn:
            self._delete_disabled(conn, result)
            # A keyword channel that is away still holds its number (#1289),
            # and Dispatcharr's list cannot show that.
            occupied |= reserved_keyword_numbers(conn)
            settings = get_managed_team_channel_settings(conn)
            dispatcharr = get_dispatcharr_settings(conn)
            teams = list_enabled_managed_teams(conn)
            from teamarr.database.priority_teams import get_priority_team_match_keys
            from teamarr.database.sort_priorities import get_all_sort_priorities

            managed_priorities = {
                team_id: index for index, team_id in enumerate(settings.priority_ids)
            }
            from teamarr.database.subscription import get_league_configs

            league_configs = {lc.league_code: lc for lc in get_league_configs(conn)}
            sort_priorities = get_all_sort_priorities(conn)
            sport_order = {
                priority.sport.lower(): priority.sort_priority
                for priority in sort_priorities
                if priority.league_code is None
            }
            league_order = {
                (priority.sport.lower(), priority.league_code.lower()): priority.sort_priority
                for priority in sort_priorities
                if priority.league_code is not None
            }
            priority_teams = get_priority_team_match_keys(conn)

            def team_sort_key(team):
                sport = (team.get("sport") or "").lower()
                league = (team.get("primary_league") or "").lower()
                priority_scope = priority_teams.get((sport, team["team_name"].lower()))
                return (
                    managed_priorities.get(team["id"], len(managed_priorities)),
                    0 if priority_scope == "all" else 1,
                    sport_order.get(sport, 9999),
                    0 if priority_scope in {"all", "sport"} else 1,
                    league_order.get((sport, league), 9999),
                    0 if priority_scope else 1,
                    team["team_name"],
                )

            teams.sort(key=team_sort_key)
            timing = self._timing_manager(conn)
            reflow = relayout or self._stability_mode(conn) == "compact"
            if reflow:
                # Every automatic channel floats back into sort order: release
                # their current numbers so the walk below can hand them out
                # again from the top of the lane.
                for team in teams:
                    if team.get("managed_channel_number") is not None:
                        continue
                    mapped_id = team.get("dispatcharr_channel_id")
                    remote = remote_channels.get(mapped_id) if mapped_id else None
                    number = self._number(remote.channel_number) if remote else None
                    if number is not None:
                        occupied.discard(number)
            for team in teams:
                mapping_id = team.get("dispatcharr_channel_id")
                remote = remote_channels.get(mapping_id) if mapping_id else None
                if mapping_id and remote is None:
                    # Missing from the list is not proof it is gone: the list
                    # may be stale. Only an HTTP 404 lets the mapping be replaced.
                    remote, confirmed_absent = self._existence(mapping_id)
                    if remote is not None:
                        remote_channels[mapping_id] = remote
                    elif not confirmed_absent:
                        self._record_error(
                            conn, team, "Could not verify the mapped Dispatcharr channel"
                        )
                        result["errors"] += 1
                        continue
                if (
                    remote is not None
                    and team.get("dispatcharr_uuid")
                    and getattr(remote, "uuid", None) != team["dispatcharr_uuid"]
                ):
                    self._record_error(
                        conn,
                        team,
                        "Mapped Dispatcharr channel UUID no longer matches Teamarr ownership",
                        sync_status="conflict",
                    )
                    result["conflicts"] += 1
                    continue

                # Schedule-driven lifecycles (#904 game days, #1206 in
                # season): decide whether this team should have a Dispatcharr
                # channel right now. None = could not tell (schedule
                # unreadable) → keep whatever state it is in.
                wanted, note = True, None
                lifecycle = self._lifecycle_for(team, settings)
                if lifecycle in SCHEDULE_DRIVEN_LIFECYCLES:
                    wanted, note = self._lifecycle_verdict(conn, team, timing, lifecycle)
                    if wanted is None:
                        wanted = remote is not None

                own_number = self._number(remote.channel_number) if remote else None
                # Holding: a channel's own number never blocks itself. Reflow
                # already released every floating number above, and one that
                # has since been handed to an earlier team must stay taken.
                team_occupied = (
                    occupied
                    if reflow and team.get("managed_channel_number") is None
                    else occupied - ({own_number} if own_number is not None else set())
                )
                channel_number, allocation_error = self._allocate_number(
                    team.get("managed_channel_number"),
                    None if reflow else own_number,
                    None if reflow else team.get("allocated_channel_number"),
                    team_occupied,
                    settings,
                    conn,
                    team,
                )
                if channel_number is None:
                    self._record_error(
                        conn, team, allocation_error or "No free managed team channel number"
                    )
                    result["errors"] += 1
                    continue

                if not wanted:
                    occupied.add(channel_number)
                    if remote is not None:
                        self._hibernate(conn, team, remote, channel_number, note, result)
                    else:
                        # Dormant: keep the ownership row so the number stays
                        # reserved and memberships keep their home.
                        upsert_managed_team_channel(
                            conn,
                            team_id=team["id"],
                            dispatcharr_channel_id=None,
                            dispatcharr_uuid=None,
                            channel_number=channel_number,
                            sync_status="idle",
                            sync_message=note,
                        )
                        result["idle"] += 1
                    continue

                if remote is None:
                    # Never adopt a channel merely because its XMLTV identifier matches.
                    if remote_by_tvg.get(team["channel_id"]):
                        self._record_error(
                            conn,
                            team,
                            "A Dispatcharr channel already uses this tvg_id and is not "
                            "Teamarr-managed. Delete or re-point it, then generate again.",
                            sync_status="conflict",
                        )
                        result["conflicts"] += 1
                        continue
                    create_data = {
                        "name": self._channel_name(conn, team),
                        "channel_number": channel_number,
                        "stream_ids": [],
                        "tvg_id": team["channel_id"],
                        "channel_group_id": self._channel_group(
                            conn, dispatcharr, team, league_configs
                        ),
                        "channel_profile_ids": self._channel_profiles(dispatcharr, team),
                        "stream_profile_id": dispatcharr.default_stream_profile_id,
                    }
                    logo_id = self._logo_id(conn, team)
                    if logo_id is not None:
                        create_data["logo_id"] = logo_id
                    create_result = self._channels.create_channel(**create_data)
                    if not create_result.success or not create_result.channel:
                        self._record_error(
                            conn, team, create_result.error or "Dispatcharr create failed"
                        )
                        result["errors"] += 1
                        continue
                    created = create_result.channel
                    remote_by_tvg[team["channel_id"]] = created
                    occupied.add(channel_number)
                    upsert_managed_team_channel(
                        conn,
                        team_id=team["id"],
                        dispatcharr_channel_id=created["id"],
                        dispatcharr_uuid=created.get("uuid"),
                        channel_number=channel_number,
                        sync_status="ready",
                    )
                    # Dispatcharr does not consistently persist logo_id from a
                    # channel-create payload, so enforce the template logo once
                    # the newly-created channel has a stable ID.
                    if logo_id is not None:
                        logo_result = self._channels.update_channel(
                            created["id"], {"logo_id": logo_id}
                        )
                        if not logo_result.success:
                            self._record_error(
                                conn,
                                {**team, "dispatcharr_channel_id": created["id"]},
                                logo_result.error or "Dispatcharr logo update failed",
                            )
                            result["errors"] += 1
                    result["created"] += 1
                    continue

                changes = self._changes(
                    remote, team, channel_number, dispatcharr, conn, league_configs
                )
                if changes:
                    update_result = self._channels.update_channel(remote.id, changes)
                    if not update_result.success:
                        self._record_error(
                            conn, team, update_result.error or "Dispatcharr update failed"
                        )
                        result["errors"] += 1
                        continue
                occupied.add(channel_number)
                upsert_managed_team_channel(
                    conn,
                    team_id=team["id"],
                    dispatcharr_channel_id=remote.id,
                    # The stored UUID is the ownership proof; it is written once
                    # at create (or backfilled for a pre-UUID row) and never
                    # replaced from a remote read.
                    dispatcharr_uuid=team.get("dispatcharr_uuid") or remote.uuid,
                    channel_number=channel_number,
                    sync_status="ready",
                )
                result["synced"] += 1
        return result

    # ------------------------------------------------------------------
    # Schedule-driven lifecycles: game days (#904), in season (#1206)
    # ------------------------------------------------------------------

    @staticmethod
    def _lifecycle_for(team: dict, settings) -> str:
        """Per-team override, else the global setting; anything odd is persistent."""
        value = team.get("managed_channel_lifecycle") or getattr(settings, "lifecycle", None)
        return value if value in SCHEDULE_DRIVEN_LIFECYCLES else "persistent"

    @staticmethod
    def _schedule_days_ahead(conn) -> int:
        try:
            return int(get_epg_settings(conn).team_schedule_days_ahead or 30)
        except Exception:  # noqa: BLE001 - tests use a bare schema
            return 30

    def _lifecycle_verdict(
        self, conn, team: dict, timing, lifecycle: str = "game_days"
    ) -> tuple[bool | None, str | None]:
        """Should this team have a channel right now?

        Both schedule-driven lifecycles share the read and its failure modes;
        only the rule for a qualifying game differs.

        ``game_days``: ``(True, why)`` when a game is inside its event-channel
        lifecycle window (create threshold reached, delete threshold not).
        ``in_season`` (#1206): also when a game starts inside the Team EPG
        look-ahead (``team_schedule_days_ahead``) — the provider's schedule
        can run past it, so the start is checked against the window itself.
        Under either, a stream membership currently attached keeps a live
        channel up through a schedule blip. ``(False, why)`` when the schedule
        was read and holds no such game. ``(None, why)`` when it cannot be
        read: no service, no timing rules, the team's guide errored this run,
        or the provider raised — the caller then keeps the current state,
        because a failed read must never tear a channel down (#826).
        """
        if self._sports_service is None or timing is None:
            return None, "Schedule service unavailable"
        if team.get("id") in self._unverified_team_ids:
            return None, "Team guide failed this run; keeping channel state"
        if not team.get("active", 1):
            return False, "Team is inactive"
        provider_team_id = team.get("provider_team_id")
        leagues = self._team_leagues(team)
        if not provider_team_id or not leagues:
            return None, "Team has no provider id or leagues"
        days = self._schedule_days_ahead(conn)
        from teamarr.core import IncompleteEvents

        events: list[Any] = []
        complete = True
        for league in sorted(leagues):
            try:
                with consumer_scope(Consumer.STATUS):
                    schedule = self._sports_service.get_team_schedule(
                        str(provider_team_id), league, days
                    )
                if isinstance(schedule, IncompleteEvents) and not self._covers_removal(
                    schedule, timing
                ):
                    complete = False
                events.extend(schedule or [])
            except Exception as exc:  # noqa: BLE001 - provider blip, keep state
                logger.debug(
                    "[TEAM_CHANNEL] Schedule for %s/%s unavailable: %s",
                    team.get("team_name"),
                    league,
                    exc,
                )
                return None, f"Schedule unavailable for {league}"
        now = now_utc()
        upcoming = None
        for event in events:
            start = getattr(event, "start_time", None)
            if start is None:
                continue
            try:
                create = timing.should_create_channel(event).should_act
                delete = timing.should_delete_channel(event).should_act
            except Exception:  # noqa: BLE001 - malformed event, ignore it
                continue
            if create and not delete:
                label = getattr(event, "short_name", None) or getattr(event, "name", None)
                return True, f"Game day: {label}" if label else "Game day"
            try:
                start_utc = to_utc(start)
            except Exception:  # noqa: BLE001
                continue
            if start_utc > now and (upcoming is None or start_utc < upcoming):
                upcoming = start_utc
        try:
            if active_stream_ids(conn, team["id"], now):
                return True, "A matched stream is attached"
        except Exception:  # noqa: BLE001 - tests use a bare schema
            pass
        if (
            lifecycle == "in_season"
            and upcoming is not None
            and upcoming <= now + timedelta(days=days)
        ):
            return True, f"In season: next game {to_db_utc(upcoming)} UTC"
        if not complete:
            return None, "Schedule incomplete; keeping channel state"
        if lifecycle == "in_season":
            if upcoming is not None:
                return False, (
                    f"Off-season: no game in the next {days} days; next {to_db_utc(upcoming)} UTC"
                )
            return False, f"Off-season: no game in the next {days} days"
        if upcoming is not None:
            return False, f"No game in the lifecycle window; next {to_db_utc(upcoming)} UTC"
        return False, f"No game in the next {days} days"

    @staticmethod
    def _covers_removal(schedule, timing) -> bool:
        """Does an incomplete schedule still hold every game removal depends on?

        A provider can fail to read a team's past games while reading its
        coming days in full (ESPN's rugby team schedules, #1407). Removal only
        asks about games that could still be inside their window: one that
        started within the post-event buffer plus a day (its own length and
        the same-day rule). When the list is whole from before that, the
        missing older games cannot change the answer. Anything else is an
        unreadable schedule and keeps the channel as it is (#826).
        """
        complete_from = getattr(schedule, "complete_from", None)
        if complete_from is None:
            return False
        buffer_minutes = getattr(timing, "post_buffer_minutes", 0) or 0
        days_needed = math.ceil((buffer_minutes + 24 * 60) / (24 * 60))
        return complete_from <= now_user().date() - timedelta(days=days_needed)

    def _hibernate(self, conn, team: dict, remote, channel_number: int, note, result) -> None:
        """Remove the proven-owned Dispatcharr channel and keep a dormant row."""
        stored_uuid = team.get("dispatcharr_uuid")
        if stored_uuid and getattr(remote, "uuid", None) != stored_uuid:
            self._record_error(
                conn,
                team,
                "Mapped Dispatcharr channel UUID no longer matches Teamarr ownership",
                sync_status="conflict",
            )
            result["conflicts"] += 1
            return
        if self._channels is None:  # sync() returns before this; typing guard
            self._record_error(conn, team, "Dispatcharr connection not available")
            result["errors"] += 1
            return
        deleted = self._channels.delete_channel(remote.id)
        if not deleted.success:
            self._record_error(conn, team, deleted.error or "Dispatcharr delete failed")
            result["errors"] += 1
            return
        upsert_managed_team_channel(
            conn,
            team_id=team["id"],
            dispatcharr_channel_id=None,
            dispatcharr_uuid=None,
            channel_number=channel_number,
            sync_status="idle",
            sync_message=note,
        )
        result["hibernated"] += 1
        result["idle"] += 1
        logger.info(
            "[TEAM_CHANNEL] %s: channel removed until its next game (%s)",
            team.get("team_name"),
            note,
        )

    def associate_epg(self, epg_source_id: int) -> dict:
        """Link refreshed Team EPG data to only locally-owned team channels."""
        result: dict = {"associated": 0, "not_found": 0, "errors": 0}
        if not self._channels or not self._epg:
            return result
        with self._db_factory() as conn:
            teams = [
                team
                for team in list_enabled_managed_teams(conn)
                if team.get("dispatcharr_channel_id")
            ]
            # Each keyword channel is linked to its own guide entry, the
            # team's guide under the keyword channel's tvg-id (#1289).
            targets = [(team["dispatcharr_channel_id"], team["channel_id"], team) for team in teams]
            for team in teams:
                for keyword_channel in list_keyword_channels(conn, team["id"], present_only=True):
                    label = f"{team.get('team_name')} ({keyword_channel.exception_keyword})"
                    targets.append(
                        (
                            keyword_channel.dispatcharr_channel_id,
                            keyword_channel.tvg_id,
                            {"team_name": label, "channel_id": keyword_channel.tvg_id},
                        )
                    )
        if not teams:
            return result
        lookup = self._channels.build_epg_lookup(epg_source_id)
        associations: list[tuple[int, int]] = []
        team_by_channel: dict[int, dict] = {}
        for channel_id, tvg_id, team in targets:
            epg_data = lookup.get(tvg_id)
            if not epg_data or not epg_data.get("id"):
                result["not_found"] += 1
                continue
            associations.append((channel_id, epg_data["id"]))
            team_by_channel[channel_id] = team
        try:
            # Only new or changed mappings reach Dispatcharr as work (#855).
            outcome = self._channels.apply_epg_associations(associations)
        except Exception:
            logger.exception("[TEAM_CHANNEL] EPG association failed")
            result["errors"] += len(associations)
            return result
        for channel_id in outcome.failed_channel_ids:
            logger.warning(
                "[TEAM_CHANNEL] EPG association rejected for %s",
                team_by_channel.get(channel_id, {}).get("team_name", channel_id),
            )
        result["errors"] += len(outcome.failed_channel_ids)
        result["associated"] += outcome.applied
        new_tvg_ids = sorted(
            team_by_channel[cid]["channel_id"]
            for cid in outcome.changed_channel_ids
            if cid in team_by_channel
        )
        if new_tvg_ids:
            result["new_tvg_ids"] = new_tvg_ids
        return result

    def remove_team_channel(self, team_id: int) -> tuple[bool, str | None]:
        """Delete one proven-owned remote channel before removing its mapping."""
        from teamarr.services.team_keyword_channels import remove_team_keyword_channels

        with self._db_factory() as conn:
            removed, message = remove_team_keyword_channels(self, conn, team_id)
            if not removed:
                return False, message
            mapping = get_managed_team_channel(conn, team_id)
            if not mapping:
                return True, None
            if mapping.dispatcharr_channel_id is None:
                # An error/conflict record with no channel behind it.
                delete_managed_team_channel(conn, team_id)
                return True, None
            if not self._channels:
                return False, "Dispatcharr connection not available"
            remote, confirmed_absent = self._existence(mapping.dispatcharr_channel_id)
            if remote is None:
                if not confirmed_absent:
                    return False, "Could not verify the Dispatcharr channel; try again later"
                delete_managed_team_channel(conn, team_id)
                return True, None
            if mapping.dispatcharr_uuid and remote.uuid != mapping.dispatcharr_uuid:
                message = "Mapped Dispatcharr channel UUID no longer matches Teamarr ownership"
                self._record_error(
                    conn,
                    {
                        "id": team_id,
                        "dispatcharr_channel_id": remote.id,
                        "dispatcharr_uuid": mapping.dispatcharr_uuid,
                        "allocated_channel_number": mapping.channel_number,
                    },
                    message,
                    sync_status="conflict",
                )
                return False, message
            deleted = self._channels.delete_channel(remote.id)
            if not deleted.success:
                return False, deleted.error or "Dispatcharr delete failed"
            delete_managed_team_channel(conn, team_id)
            return True, None

    # ------------------------------------------------------------------
    # Stream memberships
    # ------------------------------------------------------------------

    def sync_stream_memberships(
        self,
        matched_streams: list[dict],
        completed_group_ids: set[int] | None = None,
    ) -> dict[str, int]:
        """Persist this run's matched event streams as team channel memberships.

        ``completed_group_ids`` are the event groups whose matching finished
        this run. Only their rows (plus rows from groups that no longer exist
        or are disabled) are reconciled; a group that errored or returned
        early says nothing about its streams, so its memberships stand (#826).
        ``None`` means every group completed (single-caller convenience).

        Every membership carries a window. EPG-matched linear streams keep the
        programme slot; name-matched streams get the game itself, widened by
        the lifecycle buffers, so a finished game releases its streams and the
        soonest game wins the channel rather than the lowest event id.
        """
        result = {"memberships": 0, "channels": 0, "errors": 0}
        if not self._channels:
            return result
        # Import lazily: consumers.__init__ imports generation, which imports services.
        from teamarr.consumers.lifecycle.feed_side import resolve_feed_side
        from teamarr.consumers.lifecycle.timing import compute_stream_window

        with self._db_factory() as conn:
            teams = list_enabled_managed_teams(conn)
            recipients: dict[tuple[str, str], list[tuple[dict, set[str]]]] = {}
            for team in teams:
                if not team.get("dispatcharr_channel_id") or not team.get("active", 1):
                    continue
                key = (team.get("provider") or "espn", str(team.get("provider_team_id", "")))
                recipients.setdefault(key, []).append((team, self._team_leagues(team)))
            timing = self._timing_manager(conn)
            buffers = conn.execute(
                "SELECT epg_stream_pre_buffer_minutes, epg_stream_post_buffer_minutes "
                "FROM settings WHERE id = 1"
            ).fetchone()
            pre_buffer = buffers["epg_stream_pre_buffer_minutes"] if buffers else 60
            post_buffer = buffers["epg_stream_post_buffer_minutes"] if buffers else 60
            route_keyword = self._keyword_router(conn)
            memberships = []
            for matched in matched_streams:
                event = matched.get("event")
                stream = matched.get("stream") or {}
                if not event or stream.get("id") is None:
                    continue
                status = getattr(getattr(event, "status", None), "state", None)
                if status in {"final", "cancelled", "postponed"}:
                    continue
                if timing is not None and timing.categorize_event_timing(event) is not None:
                    continue
                provider = str(getattr(event, "provider", None) or "")
                league = getattr(event, "league", None)
                sides = (getattr(event, "home_team", None), getattr(event, "away_team", None))
                exception_keyword = None
                if route_keyword is not None:
                    label, behavior = route_keyword(matched)
                    if behavior == "ignore":
                        result["ignored"] = result.get("ignored", 0) + 1
                        continue
                    # Both of these make a keyword channel on an event
                    # ("consolidate" is the list's Sub-Consolidate). A team
                    # has one channel per keyword either way. A keyword set
                    # to the main channel for teams (#1347) matches and is
                    # left without a label, so its stream stays where an
                    # unmarked one goes.
                    if label and behavior in ("consolidate", "separate"):
                        exception_keyword = label
                attach_at, detach_at = compute_stream_window(
                    matched.get("epg_program_start"),
                    matched.get("epg_program_end"),
                    pre_buffer,
                    post_buffer,
                )
                event_start = self._event_start(event)
                if attach_at is None:
                    attach_at, detach_at = self._event_window(event, timing)
                self._remember_event(event, provider, timing)
                stream_feed_team = matched.get("stream_feed_team")
                stream_feed_team_id = (
                    str(stream_feed_team.id) if stream_feed_team is not None else None
                )
                if stream_feed_team_id is None:
                    side_hint = matched.get("matched_side")
                    if side_hint == "home" and sides[0] is not None:
                        stream_feed_team_id = str(sides[0].id)
                    elif side_hint == "away" and sides[1] is not None:
                        stream_feed_team_id = str(sides[1].id)
                feed_side = resolve_feed_side(
                    event,
                    feed_hint=matched.get("feed_hint"),
                    matched_side=matched.get("matched_side"),
                    feed_team_id=stream_feed_team_id,
                )
                if stream_feed_team_id is None and feed_side in {"home", "away"}:
                    # A resolved side names the broadcast's team, so team_feed
                    # rules can read it as a lookup (#527/#533).
                    feed_team = sides[0] if feed_side == "home" else sides[1]
                    if feed_team is not None:
                        stream_feed_team_id = str(feed_team.id)
                for side in sides:
                    if side is None:
                        continue
                    for team, leagues in recipients.get((provider, str(side.id)), []):
                        if league not in leagues:
                            continue
                        memberships.append(
                            {
                                "team_id": team["id"],
                                "dispatcharr_stream_id": stream["id"],
                                "event_id": str(event.id),
                                "event_provider": provider,
                                "source_group_id": matched["source_group_id"],
                                "match_method": matched.get("match_method"),
                                "match_type": matched.get("match_type", "event"),
                                "stream_name": stream.get("name"),
                                "m3u_account_name": stream.get("m3u_account_name"),
                                "feed_team_id": stream_feed_team_id,
                                "feed_side": feed_side,
                                "dispatcharr_channel_group": stream.get("dp_channel_group"),
                                "dispatcharr_source_channel_id": stream.get("dp_channel_id"),
                                "event_start": event_start,
                                "attach_at": attach_at,
                                "detach_at": detach_at,
                                "exception_keyword": exception_keyword,
                            }
                        )
            reconcile_groups = self._reconcile_groups(conn, completed_group_ids)
            active_team_ids = {team["id"] for entries in recipients.values() for team, _ in entries}
            reconcile_team_streams(
                conn, memberships, reconcile_groups, active_team_ids=active_team_ids
            )
            result["memberships"] = len(memberships)
        return result

    def sync_keyword_channels(self) -> dict[str, Any]:
        """Create, keep and remove the teams' keyword channels (#1289)."""
        from teamarr.services.team_keyword_channels import sync_keyword_channels

        return sync_keyword_channels(self)

    @staticmethod
    def _keyword_router(conn):
        """The exception keyword check for team channels, or None when off (#1289).

        The list and the matching are the event channels' own: the global
        keywords with the event league's race feeds ahead of them
        (``get_keywords_for_league``), read through ``check_exception_keyword``
        with the same evidence — stream name, guide programme, M3U group,
        the source that matched it. Returns ``(label, behavior)`` per matched
        stream. A database without the setting column reads as off.

        Each keyword is read with its team behaviour (#1347,
        ``for_team_channels``), so the check's own rules — Ignore outranks
        the rest, evidence order, list order — are decided on what the
        keyword does on a team channel. The behaviour can therefore also be
        ``TEAM_MAIN_CHANNEL``: the keyword matched and the stream stays on
        the team's main channel.
        """
        import sqlite3

        try:
            row = conn.execute(
                "SELECT managed_team_channel_exception_keywords FROM settings WHERE id = 1"
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        if not row or not row[0]:
            return None
        from teamarr.database.channels import (
            check_exception_keyword,
            event_identity_text,
            get_exception_keywords,
            get_keywords_for_league,
        )
        from teamarr.database.exception_keywords import for_team_channels

        base = for_team_channels(get_exception_keywords(conn))
        by_league: dict[str | None, list] = {}

        def route(matched: dict) -> tuple[str | None, str | None]:
            event = matched["event"]
            stream = matched.get("stream") or {}
            league = getattr(event, "league", None)
            if league not in by_league:
                by_league[league] = get_keywords_for_league(conn, league, base) if league else base
            return check_exception_keyword(
                stream.get("name") or "",
                by_league[league],
                event_identity_text(event),
                matched.get("epg_program_title"),
                stream_id=stream.get("id"),
                m3u_group_id=stream.get("m3u_group_id"),
                m3u_group_name=stream.get("m3u_group_name"),
                event_group_id=matched.get("source_group_id"),
            )

        return route

    # ------------------------------------------------------------------
    # Recordings (#729)
    # ------------------------------------------------------------------

    def _remember_event(self, event, provider: str, timing) -> None:
        """Keep a matched game's name and estimated end for the recording pass.

        Memberships store only the start; the recording wants the game's own
        title and a session-aware end, both of which the event has here.
        """
        try:
            end = to_utc(timing.get_event_end_time(event)) if timing is not None else None
        except Exception:  # noqa: BLE001
            end = None
        self._recording_events[(provider, str(event.id))] = {
            "name": getattr(event, "name", None) or getattr(event, "short_name", None),
            "end": end,
        }

    def sync_recordings(self) -> dict[str, int]:
        """Schedule one Dispatcharr recording per upcoming game on a team channel.

        For teams with recording switched on (``teams.managed_channel_record``).
        Only games with a stream attached to the team channel are recorded, and
        event channels never are. Dispatcharr does not de-duplicate, so every
        recording created is remembered in ``managed_team_channel_recordings``
        and later runs update it in place:

        - new game → create; moved game → update, unless it has already started
        - game no longer wanted (postponed, stream gone, recording switched
          off) → the future recording is deleted; one that has started is left
          to finish, and nothing is ever removed once recorded

        Reads and writes the database around the Dispatcharr calls, never
        across them (#735, #826).
        """
        result = {"created": 0, "updated": 0, "removed": 0, "errors": 0}
        if not self._channels:
            return result
        from teamarr.config.runtime import dry_run

        if dry_run():
            return result

        with self._db_factory() as conn:
            targets = list_recording_targets(conn)
            existing = {
                (r["team_id"], r["event_id"], r["event_provider"]): r
                for r in list_team_recordings(conn)
            }
            timing = self._timing_manager(conn)

        now = now_utc()
        saves: list[dict] = []
        row_deletes: list[int] = []

        for target in targets:
            key = (target["team_id"], target["event_id"], target["event_provider"])
            row = existing.pop(key, None)
            start = parse_db_timestamp(target["event_start"])
            if start is None:
                continue
            remembered = self._recording_events.get(
                (target["event_provider"], target["event_id"]), {}
            )
            end = remembered.get("end") or start + timedelta(
                hours=self._sport_duration_hours(target.get("sport"), timing)
            )
            rec_start = to_db_utc(start - timedelta(minutes=RECORDING_PRE_MINUTES))
            rec_end = to_db_utc(end + timedelta(minutes=RECORDING_POST_MINUTES))
            if rec_start is None or rec_end is None:
                continue
            if end + timedelta(minutes=RECORDING_POST_MINUTES) <= now:
                continue  # already over; nothing to schedule
            channel_id = target["dispatcharr_channel_id"]
            saved = {
                "team_id": target["team_id"],
                "event_id": target["event_id"],
                "event_provider": target["event_provider"],
                "dispatcharr_channel_id": channel_id,
                "start_time": rec_start,
                "end_time": rec_end,
            }

            if row is None:
                made = self._channels.create_recording(
                    channel_id,
                    self._iso(rec_start),
                    self._iso(rec_end),
                    self._recording_properties(target, remembered.get("name"), start),
                )
                if made.success and made.data and made.data.get("id") is not None:
                    saves.append({**saved, "dispatcharr_recording_id": made.data["id"]})
                    result["created"] += 1
                    logger.info(
                        "[TEAM_CHANNEL] Recording scheduled: %s, %s (%s to %s UTC)",
                        target["team_name"],
                        remembered.get("name") or target["event_id"],
                        rec_start,
                        rec_end,
                    )
                else:
                    result["errors"] += 1
                    logger.warning(
                        "[TEAM_CHANNEL] Could not schedule recording for %s (%s): %s",
                        target["team_name"],
                        target["event_id"],
                        made.error,
                    )
                continue

            unchanged = (
                row["start_time"] == rec_start
                and row["end_time"] == rec_end
                and row["dispatcharr_channel_id"] == channel_id
            )
            started = (parse_db_timestamp(row["start_time"]) or now) <= now
            if unchanged or started:
                continue
            changed = self._channels.update_recording(
                row["dispatcharr_recording_id"],
                {
                    "channel": channel_id,
                    "start_time": self._iso(rec_start),
                    "end_time": self._iso(rec_end),
                },
            )
            if changed.success:
                saves.append({**saved, "dispatcharr_recording_id": row["dispatcharr_recording_id"]})
                result["updated"] += 1
            elif changed.message == "not_found":
                # Deleted in Dispatcharr by hand. Keep the row, with the new
                # times, so the game is not scheduled again: the user removed
                # this recording on purpose.
                saves.append({**saved, "dispatcharr_recording_id": row["dispatcharr_recording_id"]})
            else:
                result["errors"] += 1

        # What is left was scheduled earlier and is no longer wanted.
        for row in existing.values():
            start = parse_db_timestamp(row["start_time"])
            end = parse_db_timestamp(row["end_time"])
            if start is not None and start > now:
                gone = self._channels.delete_recording(row["dispatcharr_recording_id"])
                if gone.success:
                    row_deletes.append(row["id"])
                    result["removed"] += 1
                else:
                    result["errors"] += 1
            elif end is None or end + timedelta(days=1) < now:
                row_deletes.append(row["id"])  # finished long ago: forget the row only

        if saves or row_deletes:
            with self._db_factory() as conn:
                for item in saves:
                    save_team_recording(conn, **item)
                for row_id in row_deletes:
                    delete_team_recording(conn, row_id)
                conn.commit()
        return result

    @staticmethod
    def _iso(db_utc: str) -> str:
        """SQLite-canonical UTC ("2026-10-03 23:00:00") as ISO-8601 with offset."""
        return db_utc.replace(" ", "T") + "Z"

    @staticmethod
    def _sport_duration_hours(sport: str | None, timing) -> float:
        if timing is None:
            return 3.0
        from teamarr.utilities.sports import get_sport_duration

        return get_sport_duration(
            sport or "", timing.sport_durations, timing.default_duration_hours
        )

    @staticmethod
    def _recording_properties(target: dict, event_name: str | None, start) -> dict:
        """Name the recording after the game, not whatever the guide shows.

        Dispatcharr titles a recording from the channel's guide at the moment
        it starts, which a few minutes before kickoff is the pregame filler.
        An explicit programme overrides that; the ``teamarr`` key marks the
        recording as ours.
        """
        return {
            "program": {
                "title": target["team_name"],
                "sub_title": event_name or start.strftime("%Y-%m-%d"),
                "description": event_name or "",
            },
            "teamarr": {
                "team_id": target["team_id"],
                "event_id": target["event_id"],
                "event_provider": target["event_provider"],
            },
        }

    @staticmethod
    def _team_leagues(team: dict) -> set[str]:
        leagues = team.get("leagues")
        if isinstance(leagues, str):
            try:
                leagues = json.loads(leagues)
            except (TypeError, ValueError):
                leagues = []
        allowed = {lg for lg in (leagues or []) if lg}
        if team.get("primary_league"):
            allowed.add(team["primary_league"])
        return allowed

    @staticmethod
    def _timing_manager(conn):
        """The event lifecycle's timing rules, so team channels attach the same games."""
        try:
            from dataclasses import asdict

            from teamarr.consumers.lifecycle import get_lifecycle_settings
            from teamarr.consumers.lifecycle.timing import ChannelLifecycleManager
            from teamarr.database.settings import get_all_settings
            from teamarr.database.subscription import get_league_create_timing_overrides

            lifecycle = get_lifecycle_settings(conn)
            all_settings = get_all_settings(conn)
            return ChannelLifecycleManager(
                create_timing=lifecycle["create_timing"],
                delete_timing=lifecycle["delete_timing"],
                pre_buffer_minutes=lifecycle["pre_buffer_minutes"],
                post_buffer_minutes=lifecycle["post_buffer_minutes"],
                default_duration_hours=all_settings.durations.default,
                sport_durations=asdict(all_settings.durations),
                include_final_events=False,
                league_create_overrides=get_league_create_timing_overrides(conn),
            )
        except Exception as exc:  # noqa: BLE001 - tests use a bare schema
            logger.debug("[TEAM_CHANNEL] Lifecycle timing unavailable: %s", exc)
            return None

    @staticmethod
    def _event_start(event) -> str | None:
        start = getattr(event, "start_time", None)
        if start is None:
            return None
        try:
            return to_db_utc(to_utc(start))
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _event_window(event, timing) -> tuple[str | None, str | None]:
        """Game start/end widened by the lifecycle buffers, as SQLite UTC strings."""
        start = getattr(event, "start_time", None)
        if start is None:
            return None, None
        try:
            start_utc = to_utc(start)
            if timing is not None:
                end_utc = to_utc(timing.get_event_end_time(event))
                pre = timedelta(minutes=timing.pre_buffer_minutes)
                post = timedelta(minutes=timing.post_buffer_minutes)
            else:
                end_utc = start_utc + timedelta(hours=3)
                pre = post = timedelta(minutes=60)
            return to_db_utc(start_utc - pre), to_db_utc(end_utc + post)
        except Exception:  # noqa: BLE001
            return None, None

    @staticmethod
    def _reconcile_groups(conn, completed_group_ids: set[int] | None) -> set[int] | None:
        """Groups whose memberships may be reconciled this run."""
        if completed_group_ids is None:
            return None
        groups = set(completed_group_ids)
        try:
            enabled = {
                row[0] for row in conn.execute("SELECT id FROM event_epg_groups WHERE enabled = 1")
            }
            present = {
                row[0]
                for row in conn.execute(
                    "SELECT DISTINCT source_group_id FROM managed_team_channel_streams "
                    "WHERE removed_at IS NULL"
                )
            }
            groups |= present - enabled
        except Exception as exc:  # noqa: BLE001 - tests use a bare schema
            logger.debug("[TEAM_CHANNEL] Could not read group state: %s", exc)
        return groups

    # ------------------------------------------------------------------
    # Stream ordering
    # ------------------------------------------------------------------

    def sync_stream_ordering(self, order_known: bool = True) -> dict[str, int]:
        """Apply scoped ordering and active windows to durable team channels.

        Opens its own connection and issues its own PATCHes; the caller must
        not hold a database connection across this call (#735, #826).

        ``order_known`` is whether the caller's read of Dispatcharr succeeded.
        It matters only with ordering off (#1321): the lists sent are built on
        Dispatcharr's order, so on a failed read nothing is sent.
        """
        result = {"channels": 0, "streams": 0, "errors": 0}
        channels = self._channels
        if channels is None:
            return result

        from teamarr.database.channels.streams import fetch_stream_stats_by_ids
        from teamarr.database.channels.types import ManagedChannelStream
        from teamarr.services.stream_ordering import (
            ManagedTeamContext,
            get_stream_ordering_service,
            uses_stats_rules,
        )

        remote_channels = self._remote_channels()
        if remote_channels is None:
            return result
        remote_order = {
            channel_id: list(channel.streams or ())
            for channel_id, channel in remote_channels.items()
        }
        pushes: list[tuple[str, int, list[int]]] = []
        plans: list[tuple[dict, Any, list]] = []
        from teamarr.database.channels.streams import keep_remote_order, stream_ordering_enabled
        from teamarr.database.managed_team_channel_streams import known_team_stream_ids

        with self._db_factory() as conn:
            # Ordering off (#1321): nothing is scored; each channel keeps the
            # order Dispatcharr holds and only its membership is synced. The
            # event pass re-read Dispatcharr just before this, so
            # ``remote_order`` is current; when that read failed the cache is
            # old and nothing is built on it.
            ordering_on = stream_ordering_enabled(conn)
            if not ordering_on and not order_known:
                logger.warning(
                    "[TEAM_CHANNEL] Dispatcharr's stream order could not be read; "
                    "team channel streams left as they are this run"
                )
                return result
            # Scoped to this connection. The managed-team ruleset does not
            # depend on the team, so the factory resolves it once into this
            # cache instead of once per team (#1196).
            ordering_cache: dict = {}
            for team in list_enabled_managed_teams(conn):
                if not team.get("dispatcharr_channel_id"):
                    continue
                if not ordering_on:
                    plans.append((team, None, []))
                    continue
                rows = conn.execute(
                    "SELECT * FROM managed_team_channel_streams "
                    "WHERE team_id = ? AND removed_at IS NULL",
                    (team["id"],),
                ).fetchall()
                service = get_stream_ordering_service(
                    conn,
                    team.get("sport"),
                    team.get("primary_league"),
                    managed_team=ManagedTeamContext(
                        provider_team_id=team.get("provider_team_id"),
                        team_name=team.get("team_name"),
                        team_abbrev=team.get("team_abbrev"),
                    ),
                    cache=ordering_cache,
                )
                plans.append((team, service, rows))

        # stats_metric rules score against stream_stats, which team streams
        # have no cached copy of (#890) — without this they scored as if
        # every stream were unprobed. Fetched between the two connections so
        # no Dispatcharr call runs while one is held (#735).
        stats_by_stream = fetch_stream_stats_by_ids(
            [
                row["dispatcharr_stream_id"]
                for _, service, rows in plans
                if service is not None and uses_stats_rules(service)
                for row in rows
            ],
            self._db_factory,
        )

        with self._db_factory() as conn:
            for team, service, rows in plans:
                # The service was built on the first connection, which is
                # closed by now; team_feed rules and the league-sport lookup
                # read the database while scoring (#938).
                if hasattr(service, "conn"):
                    service.conn = conn
                channel_id = team["dispatcharr_channel_id"]
                for row in rows:
                    stream = ManagedChannelStream(
                        id=row["id"],
                        managed_channel_id=0,
                        dispatcharr_stream_id=row["dispatcharr_stream_id"],
                        stream_name=row["stream_name"],
                        m3u_account_name=row["m3u_account_name"],
                        source_group_id=row["source_group_id"],
                        match_type=row["match_type"],
                        match_method=row["match_method"],
                        feed_team_id=row["feed_team_id"],
                        feed_side=row["feed_side"],
                        dispatcharr_channel_group=row["dispatcharr_channel_group"],
                        dispatcharr_source_channel_id=(
                            row["dispatcharr_source_channel_id"]
                            if "dispatcharr_source_channel_id" in row.keys()
                            else None
                        ),
                        priority=row["priority"],
                        stream_stats=stats_by_stream.get(row["dispatcharr_stream_id"]),
                    )
                    priority = service.compute_priority(stream)
                    if priority != stream.priority:
                        conn.execute(
                            "UPDATE managed_team_channel_streams SET priority = ?, "
                            "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                            (priority, stream.id),
                        )
                        result["streams"] += 1

                now = now_utc()
                ordered = active_stream_ids(conn, team["id"], now)
                if not ordering_on and channel_id in remote_order:
                    known = known_team_stream_ids(conn, team["id"])
                    ordered = keep_remote_order(remote_order[channel_id], ordered, known)
                if channel_id in remote_order and ordered != remote_order[channel_id]:
                    pushes.append((team["team_name"], channel_id, ordered))
                # The team's keyword channels (#1289): each carries its own
                # keyword's streams, ordered by the same priorities.
                for keyword_channel in list_keyword_channels(conn, team["id"], present_only=True):
                    keyword_id = keyword_channel.dispatcharr_channel_id
                    ordered = active_stream_ids(
                        conn, team["id"], now, exception_keyword=keyword_channel.exception_keyword
                    )
                    if not ordering_on and keyword_id in remote_order:
                        ordered = keep_remote_order(
                            remote_order[keyword_id],
                            ordered,
                            known_team_stream_ids(conn, team["id"]),
                        )
                    if keyword_id in remote_order and ordered != remote_order[keyword_id]:
                        pushes.append(
                            (
                                f"{team['team_name']} ({keyword_channel.exception_keyword})",
                                keyword_id,
                                ordered,
                            )
                        )

        def push(item) -> bool:
            name, target_id, ordered = item
            try:
                sync_result = channels.update_channel(target_id, {"streams": ordered})
                if not sync_result.success:
                    raise RuntimeError(sync_result.error or "Dispatcharr update failed")
                return True
            except Exception:
                logger.exception("[TEAM_CHANNEL] Stream order sync failed for %s", name)
                return False

        # Network only, after the connection is closed.
        if pushes:
            with ThreadPoolExecutor(max_workers=8, thread_name_prefix="team-order") as executor:
                result["channels"] += sum(executor.map(push, pushes))
            result["errors"] += len(pushes) - result["channels"]
        return result

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _delete_disabled(self, conn, result) -> None:
        for mapping in list_disabled_managed_team_channels(conn):
            deleted, _ = self.remove_team_channel(mapping["team_id"])
            if deleted:
                result["deleted"] += 1
            else:
                result["errors"] += 1

    @staticmethod
    def _stability_mode(conn) -> str:
        try:
            return get_channel_stability_settings(conn)["mode"]
        except Exception:  # noqa: BLE001 - tests use a bare schema
            return "compact"

    @staticmethod
    def _number(value: Any) -> int | None:
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None

    def _allocate_number(
        self, requested, own, allocated, occupied, settings, conn, team
    ) -> tuple[int | None, str | None]:
        """An exact override wins; a held number (sticky modes) is kept; else first free."""
        requested = self._number(requested)
        if requested is not None:
            if requested < 1:
                return None, f"Requested channel number {requested} is not valid"
            if requested in occupied:
                return None, f"Requested channel number {requested} is already occupied"
            return requested, None
        for held in (self._number(own), self._number(allocated)):
            if held is not None and held not in occupied:
                return held, None
        from teamarr.database.numbering_exceptions import Lane, LaneResolver

        lane = LaneResolver.load(
            conn, Lane(id=None, start=settings.range_start, end=settings.range_end)
        ).resolve(
            team.get("sport"),
            team.get("primary_league"),
            team.get("team_name"),
            channel_kind="team",
        )
        number = lane.start
        while lane.end is None or number <= lane.end:
            if number not in occupied:
                return number, None
            number += 1
        return None, None

    def _channel_group(
        self,
        conn: Any,
        dispatcharr: Any,
        team: dict[str, Any],
        league_configs: dict[str, Any] | None = None,
        exception_keyword: str | None = None,
    ) -> int | None:
        """Resolve channel group for a managed team channel.

        ``exception_keyword`` is the label of a keyword channel (#1289), for a
        league group pattern that carries ``{exception_keyword}``.

        By default every team channel goes in the dedicated
        managed_team_channel_group_id. With "group with league" on
        (managed_team_channel_league_groups, #940) the team's league override
        from subscription_league_config is checked first, falling back to the
        dedicated group when that league has none. Never falls back to the
        global event-channel default.

        The per-league table was written for event channels, so following it
        is opt-in: unconditionally (#935) it moved existing team channels out
        of their group for anyone who already had per-league groups.
        """
        league_code = team.get("primary_league")
        if league_code and getattr(dispatcharr, "managed_team_channel_league_groups", False):
            if league_configs is not None:
                lc = league_configs.get(league_code)
            else:
                from teamarr.database.subscription import get_league_config

                lc = get_league_config(conn, league_code)

            if lc is not None:
                if lc.channel_group_mode is not None:
                    if self._resolver is not None:
                        try:
                            resolved = self._resolver.resolve_channel_group(
                                mode=lc.channel_group_mode,
                                static_group_id=lc.channel_group_id,
                                event_sport=team.get("sport"),
                                event_league=league_code,
                                **(
                                    {"exception_keyword": exception_keyword}
                                    if exception_keyword
                                    else {}
                                ),
                            )
                            if resolved is not None:
                                return resolved
                        except Exception as exc:  # noqa: BLE001
                            logger.warning(
                                "[TEAM_CHANNEL] Could not resolve group pattern '%s': %s",
                                lc.channel_group_mode,
                                exc,
                            )
                    elif lc.channel_group_mode == "static" and lc.channel_group_id is not None:
                        return lc.channel_group_id
                elif lc.channel_group_id is not None:
                    return lc.channel_group_id

        return dispatcharr.managed_team_channel_group_id

    def _channel_profiles(self, dispatcharr, team) -> list[int]:
        """Managed-team profiles as Dispatcharr ids; None means every profile."""
        configured = dispatcharr.managed_team_channel_profile_ids
        if configured is None:
            return list(_ALL_PROFILES)
        resolved: list[int] = []
        patterns: list[str] = []
        for item in configured:
            if isinstance(item, int):
                resolved.append(item)
            elif isinstance(item, str) and item.isdigit():
                resolved.append(int(item))
            elif isinstance(item, str) and "{" in item:
                patterns.append(item)
        if patterns:
            if self._resolver is not None:
                try:
                    resolved.extend(
                        self._resolver.resolve_channel_profiles(
                            patterns, team.get("sport"), team.get("primary_league")
                        )
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning("[TEAM_CHANNEL] Profile pattern resolution failed: %s", exc)
            elif not self._warned_unresolved_profiles:
                self._warned_unresolved_profiles = True
                logger.warning(
                    "[TEAM_CHANNEL] Managed team profile patterns %s cannot be resolved "
                    "without Dispatcharr; ignoring them",
                    patterns,
                )
        if not resolved and configured:
            # Every configured entry was unusable: visible everywhere beats a
            # channel silently attached to no profile (creator.py, #565).
            return list(_ALL_PROFILES)
        return resolved

    def _changes(
        self,
        remote,
        team,
        number,
        dispatcharr,
        conn,
        league_configs: dict[str, Any] | None = None,
    ) -> dict:
        desired: dict[str, Any] = {
            "name": self._channel_name(conn, team),
            "channel_number": number,
            "tvg_id": team["channel_id"],
        }
        # Output defaults are enforced only when configured; None means the
        # user has not narrowed them and whatever Dispatcharr has stands.
        group_id = self._channel_group(conn, dispatcharr, team, league_configs)
        if group_id is not None:
            desired["channel_group_id"] = group_id
        if dispatcharr.default_stream_profile_id is not None:
            desired["stream_profile_id"] = dispatcharr.default_stream_profile_id
        profiles = self._channel_profiles(dispatcharr, team)
        remote_profiles = getattr(remote, "channel_profile_ids", None)
        if profiles != _ALL_PROFILES and remote_profiles is not None:
            if sorted(profiles) != sorted(remote_profiles):
                desired["channel_profile_ids"] = profiles
        logo_id = self._logo_id(conn, team)
        if logo_id is not None:
            desired["logo_id"] = logo_id
        current = {
            "name": remote.name,
            "channel_number": self._number(remote.channel_number),
            "tvg_id": remote.tvg_id,
            "channel_group_id": remote.channel_group_id,
            "stream_profile_id": remote.stream_profile_id,
            "logo_id": remote.logo_id,
        }
        return {
            key: value
            for key, value in desired.items()
            if key == "channel_profile_ids" or current.get(key) != value
        }

    def _logo_id(self, conn, team) -> int | None:
        if not self._logos or not team.get("template_id"):
            return None
        from teamarr.database.templates import get_template

        template = get_template(conn, team["template_id"])
        url = resolve_team_channel_logo(
            conn,
            team,
            template.team_channel_logo_url if template else None,
            get_epg_settings(conn).art_base_url,
        )
        if not url:
            return None
        uploaded = self._logos.upload(name=f"{team['team_name']} Logo", url=url)
        return uploaded.logo.get("id") if uploaded.success and uploaded.logo else None

    @classmethod
    def _channel_name(cls, conn, team, exception_keyword: str | None = None) -> str:
        template = None
        if team.get("template_id"):
            from teamarr.database.templates import get_template

            template = get_template(conn, team["template_id"])
        return resolve_team_channel_name(
            conn, team, template.team_channel_name if template else None, exception_keyword
        )

    @staticmethod
    def _record_error(conn, team, message: str, sync_status: str = "error") -> None:
        """Persist the failure so the Teams page can show it, channel or not."""
        upsert_managed_team_channel(
            conn,
            team_id=team["id"],
            dispatcharr_channel_id=team.get("dispatcharr_channel_id"),
            dispatcharr_uuid=team.get("dispatcharr_uuid"),
            channel_number=(
                team.get("allocated_channel_number") or team.get("managed_channel_number") or 0
            ),
            sync_status=sync_status,
            sync_message=message,
        )
