"""Lifecycle of a managed team's keyword channels (#1289).

With "apply exception keywords to team channels" on, a stream matched to a
Separate keyword is stored against that keyword's label instead of the team's
main channel (``TeamChannelManager.sync_stream_memberships``). This module
gives those streams a channel: "Detroit Lions (Spanish)".

The channel exists in Dispatcharr only while a keyword stream is attached for
a game — inside the stream's window — and is removed afterwards. Its row in
``managed_team_keyword_channels`` is a reservation that stays, so the channel
returns with the same number and tvg-id. The main channel is never touched
here; a team without a present main channel gets no keyword channel.

The functions take the ``TeamChannelManager`` so the name, group, profile,
logo and number rules are the main channel's own.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

from teamarr.database.channel_numbers import keyword_sub_channels_enabled, sub_channel_positions
from teamarr.database.managed_team_channel_streams import active_stream_ids
from teamarr.database.managed_team_channels import list_enabled_managed_teams
from teamarr.database.managed_team_keyword_channels import (
    ManagedTeamKeywordChannel,
    delete_keyword_channels,
    get_keyword_channel,
    list_keyword_channels,
    reserve_keyword_channel,
    reserved_keyword_numbers,
    set_keyword_channel_number,
    set_keyword_channel_presence,
    wanted_keyword_channels,
)
from teamarr.database.settings import (
    get_dispatcharr_settings,
    get_managed_team_channel_settings,
)
from teamarr.utilities.channel_numbers import (
    format_channel_number,
    sub_channel_number,
    whole_channel_number,
    wire_channel_number,
)
from teamarr.utilities.tz import now_utc

if TYPE_CHECKING:
    from teamarr.services.team_channel_manager import TeamChannelManager

logger = logging.getLogger(__name__)

_UUID_MISMATCH = "Mapped Dispatcharr channel UUID no longer matches Teamarr ownership"


def keyword_tvg_id(team_channel_id: str, exception_keyword: str) -> str:
    """The keyword channel's tvg-id: the team's own id plus the label's slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", exception_keyword.lower()).strip("-") or "keyword"
    return f"{team_channel_id}.{slug}"


def _enabled(conn) -> bool:
    return bool(get_dispatcharr_settings(conn).managed_team_channel_exception_keywords)


def _delete_remote(
    manager: TeamChannelManager,
    channel: ManagedTeamKeywordChannel,
    remote_channels: dict[int, Any] | None,
) -> tuple[bool, str | None]:
    """Delete the proven-owned Dispatcharr channel. (done, error)."""
    channel_id = channel.dispatcharr_channel_id
    if channel_id is None:
        return True, None
    if manager._channels is None:
        return False, "Dispatcharr connection not available"
    remote = remote_channels.get(channel_id) if remote_channels is not None else None
    if remote is None:
        # Missing from the list is not proof it is gone; only a 404 is.
        remote, confirmed_absent = manager._existence(channel_id)
        if remote is None:
            if confirmed_absent:
                return True, None
            return False, "Could not verify the Dispatcharr channel; try again later"
    if channel.dispatcharr_uuid and getattr(remote, "uuid", None) != channel.dispatcharr_uuid:
        return False, _UUID_MISMATCH
    deleted = manager._channels.delete_channel(remote.id)
    if not deleted.success:
        return False, deleted.error or "Dispatcharr delete failed"
    return True, None


def remove_team_keyword_channels(
    manager: TeamChannelManager, conn, team_id: int
) -> tuple[bool, str | None]:
    """Remove every keyword channel of a team and drop its reservations.

    Used when the team is un-managed or deleted. Nothing is dropped unless
    every present channel was removed, so a failure can be retried.
    """
    for channel in list_keyword_channels(conn, team_id, present_only=True):
        done, error = _delete_remote(manager, channel, None)
        if not done:
            set_keyword_channel_presence(
                conn,
                channel.id,
                dispatcharr_channel_id=channel.dispatcharr_channel_id,
                dispatcharr_uuid=channel.dispatcharr_uuid,
                sync_status="conflict" if error == _UUID_MISMATCH else "error",
                sync_message=error,
            )
            return False, error
        set_keyword_channel_presence(
            conn, channel.id, dispatcharr_channel_id=None, dispatcharr_uuid=None, sync_status="idle"
        )
    delete_keyword_channels(conn, team_id)
    return True, None


def sync_keyword_channels(manager: TeamChannelManager) -> dict[str, Any]:
    """Bring Dispatcharr in line with the keyword streams attached right now."""
    result: dict[str, Any] = {
        "created": 0,
        "synced": 0,
        "removed": 0,
        "conflicts": 0,
        "errors": 0,
        "unavailable": False,
    }
    if not manager._channels:
        return result

    timestamp = now_utc().strftime("%Y-%m-%d %H:%M:%S")
    with manager._db_factory() as conn:
        wanted = wanted_keyword_channels(conn, timestamp) if _enabled(conn) else set()
        if not wanted and not list_keyword_channels(conn, present_only=True):
            # The feature is off or idle: no Dispatcharr read at all.
            return result

    remote_channels = manager._remote_channels()
    if remote_channels is None:
        result["unavailable"] = True
        return result

    with manager._db_factory() as conn:
        teams = {
            team["id"]: team
            for team in list_enabled_managed_teams(conn)
            if team.get("active", 1) and team.get("dispatcharr_channel_id")
        }
        wanted = {(team_id, label.lower()): label for team_id, label in wanted if team_id in teams}

        # Away first, so a number or tvg-id freed here is free below.
        for channel in list_keyword_channels(conn, present_only=True):
            if (channel.team_id, channel.exception_keyword.lower()) in wanted:
                continue
            done, error = _delete_remote(manager, channel, remote_channels)
            if not done:
                set_keyword_channel_presence(
                    conn,
                    channel.id,
                    dispatcharr_channel_id=channel.dispatcharr_channel_id,
                    dispatcharr_uuid=channel.dispatcharr_uuid,
                    sync_status="conflict" if error == _UUID_MISMATCH else "error",
                    sync_message=error,
                )
                result["conflicts" if error == _UUID_MISMATCH else "errors"] += 1
                continue
            if channel.dispatcharr_channel_id is not None:
                remote_channels.pop(channel.dispatcharr_channel_id, None)
            set_keyword_channel_presence(
                conn,
                channel.id,
                dispatcharr_channel_id=None,
                dispatcharr_uuid=None,
                sync_status="idle",
            )
            result["removed"] += 1
            logger.info(
                "[TEAM_CHANNEL] Keyword channel '%s' of team %s removed until its next stream",
                channel.exception_keyword,
                channel.team_id,
            )

        if not wanted:
            return result

        settings = get_managed_team_channel_settings(conn)
        dispatcharr = get_dispatcharr_settings(conn)
        remote_numbers: dict[int, int] = {}
        for remote in remote_channels.values():
            # A sub-channel (806.1) holds no whole number.
            number = whole_channel_number(remote.channel_number)
            if number is not None:
                remote_numbers[number] = remote.id
        remote_tvg = {remote.tvg_id: remote for remote in remote_channels.values() if remote.tvg_id}
        main_numbers = {
            manager._number(team.get("allocated_channel_number"))
            for team in list_enabled_managed_teams(conn)
        } - {None}

        # (#1290) As a sub-channel the keyword channel's number is the main
        # channel's number plus the keyword's decimal: worked out again each
        # run, so it follows the main channel when that is renumbered.
        positions = (
            sub_channel_positions(conn) if keyword_sub_channels_enabled(conn, "team") else {}
        )

        for (team_id, _), label in sorted(wanted.items()):
            team = teams[team_id]
            channel = get_keyword_channel(conn, team_id, label)
            stored = format_channel_number(channel.channel_number) if channel else None
            held = whole_channel_number(stored)
            taken = set(remote_numbers) | main_numbers | reserved_keyword_numbers(conn)
            own_remote_id = channel.dispatcharr_channel_id if channel else None
            main_number = manager._number(team.get("allocated_channel_number"))
            position = positions.get(label.strip().lower())
            number: int | str | None
            if position is not None and main_number is not None:
                number = sub_channel_number(main_number, position)
            elif held is not None and remote_numbers.get(held) in (None, own_remote_id):
                number = held
            else:
                # New keyword for this team, or its number went to a channel
                # Teamarr does not own while it was away.
                number, _ = manager._allocate_number(None, None, None, taken, settings, conn, team)
            if number is None:
                logger.warning(
                    "[TEAM_CHANNEL] No free number in the team range for %s (%s)",
                    team["team_name"],
                    label,
                )
                result["errors"] += 1
                continue
            if channel is None:
                channel = reserve_keyword_channel(
                    conn,
                    team_id=team_id,
                    exception_keyword=label,
                    tvg_id=keyword_tvg_id(team["channel_id"], label),
                    channel_number=str(number),
                )
            elif str(number) != stored:
                set_keyword_channel_number(conn, channel.id, str(number))

            name = manager._channel_name(conn, team, label)
            group_id = manager._channel_group(conn, dispatcharr, team, None, label)
            if group_id is None:
                # No team group is configured, so the main channel sits where
                # the user put it in Dispatcharr. The keyword channel goes with
                # it; left to Dispatcharr it lands in the default group.
                main = remote_channels.get(team["dispatcharr_channel_id"])
                group_id = getattr(main, "channel_group_id", None)
            remote = remote_channels.get(own_remote_id) if own_remote_id else None
            if own_remote_id and remote is None:
                remote, confirmed_absent = manager._existence(own_remote_id)
                if remote is None and not confirmed_absent:
                    set_keyword_channel_presence(
                        conn,
                        channel.id,
                        dispatcharr_channel_id=own_remote_id,
                        dispatcharr_uuid=channel.dispatcharr_uuid,
                        sync_status="error",
                        sync_message="Could not verify the mapped Dispatcharr channel",
                    )
                    result["errors"] += 1
                    continue
            if remote is not None:
                if channel.dispatcharr_uuid and getattr(remote, "uuid", None) != (
                    channel.dispatcharr_uuid
                ):
                    set_keyword_channel_presence(
                        conn,
                        channel.id,
                        dispatcharr_channel_id=own_remote_id,
                        dispatcharr_uuid=channel.dispatcharr_uuid,
                        sync_status="conflict",
                        sync_message=_UUID_MISMATCH,
                    )
                    result["conflicts"] += 1
                    continue
                desired = {
                    "name": name,
                    "channel_number": wire_channel_number(number),
                    "tvg_id": channel.tvg_id,
                }
                if group_id is not None:
                    desired["channel_group_id"] = group_id
                current = {
                    "name": remote.name,
                    "channel_number": wire_channel_number(remote.channel_number),
                    "tvg_id": remote.tvg_id,
                    "channel_group_id": getattr(remote, "channel_group_id", None),
                }
                changes = {k: v for k, v in desired.items() if current.get(k) != v}
                status, message = "ready", None
                if changes:
                    updated = manager._channels.update_channel(remote.id, changes)
                    if not updated.success:
                        status, message = "error", updated.error or "Dispatcharr update failed"
                        result["errors"] += 1
                set_keyword_channel_presence(
                    conn,
                    channel.id,
                    dispatcharr_channel_id=remote.id,
                    dispatcharr_uuid=channel.dispatcharr_uuid or getattr(remote, "uuid", None),
                    sync_status=status,
                    sync_message=message,
                )
                if isinstance(number, int):
                    remote_numbers[number] = remote.id
                if status == "ready":
                    result["synced"] += 1
                continue

            # Never adopt a channel merely because its tvg-id matches.
            if remote_tvg.get(channel.tvg_id) is not None:
                set_keyword_channel_presence(
                    conn,
                    channel.id,
                    dispatcharr_channel_id=None,
                    dispatcharr_uuid=None,
                    sync_status="conflict",
                    sync_message="A Dispatcharr channel already uses this tvg_id and is not "
                    "Teamarr-managed. Delete or re-point it, then generate again.",
                )
                result["conflicts"] += 1
                continue
            create_data: dict[str, Any] = {
                "name": name,
                "channel_number": number,
                # Created with its streams: the ordering pass reads
                # Dispatcharr's list, which may not show a channel this new.
                "stream_ids": active_stream_ids(conn, team_id, exception_keyword=label),
                "tvg_id": channel.tvg_id,
                "channel_group_id": group_id,
                "channel_profile_ids": manager._channel_profiles(dispatcharr, team),
                "stream_profile_id": dispatcharr.default_stream_profile_id,
            }
            logo_id = manager._logo_id(conn, team)
            if logo_id is not None:
                create_data["logo_id"] = logo_id
            created = manager._channels.create_channel(**create_data)
            if not created.success or not created.channel:
                set_keyword_channel_presence(
                    conn,
                    channel.id,
                    dispatcharr_channel_id=None,
                    dispatcharr_uuid=None,
                    sync_status="error",
                    sync_message=created.error or "Dispatcharr create failed",
                )
                result["errors"] += 1
                continue
            new_id = created.channel["id"]
            set_keyword_channel_presence(
                conn,
                channel.id,
                dispatcharr_channel_id=new_id,
                dispatcharr_uuid=created.channel.get("uuid"),
                sync_status="ready",
            )
            if isinstance(number, int):
                remote_numbers[number] = new_id
            if logo_id is not None:
                # Dispatcharr does not consistently keep logo_id from a create.
                manager._channels.update_channel(new_id, {"logo_id": logo_id})
            result["created"] += 1
            logger.info("[TEAM_CHANNEL] Keyword channel created: %s on %s", name, number)
    return result
