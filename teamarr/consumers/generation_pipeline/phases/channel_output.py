"""Channel-number assignment and XMLTV publication phases."""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TYPE_CHECKING, Any

from teamarr.config.runtime import dry_run
from teamarr.utilities.logging import carry_log_context
from teamarr.utilities.xmltv import merge_xmltv_content

if TYPE_CHECKING:  # pragma: no cover - typing only
    from teamarr.consumers.generation_pipeline.models import GenerationContext

logger = logging.getLogger(__name__)


def stage_channel_reassign(
    context: GenerationContext,
    sync_global_channels: Callable[[Callable[[], Any], Any, Callable, set[int] | None], bool]
    | None = None,
) -> None:
    """Apply the global numbering pass after group processing."""
    context.relayout = (sync_global_channels or reassign_global_channels)(
        context.db_factory,
        context.dispatcharr_client,
        context.report,
        context.external_occupied,
    )


def stage_xmltv_save(
    context: GenerationContext,
    get_team_xmltv: Callable[[Any], list[str]] | None = None,
    get_group_xmltv: Callable[[Any], list[str]] | None = None,
    merge_xmltv: Callable[..., str] = merge_xmltv_content,
) -> None:
    """Merge team then group XMLTV and publish it to the configured path."""
    if get_team_xmltv is None:
        from teamarr.consumers.team_processor import get_all_team_xmltv

        get_team_xmltv = get_all_team_xmltv
    if get_group_xmltv is None:
        from teamarr.database.groups import get_all_group_xmltv

        get_group_xmltv = get_all_group_xmltv

    context.report("saving", 95, "Saving XMLTV...")
    with context.db_factory() as conn:
        xmltv_contents = get_team_xmltv(conn) + get_group_xmltv(conn)
    output_path = context.settings.epg.epg_output_path
    if not output_path:
        return
    if not xmltv_contents and not Path(output_path).exists():
        return
    # With nothing to publish, an existing file is still rewritten, as an empty
    # guide (#1350). Returning here left the previous run's file in place: on
    # an install with no team channels, the run after the day's last channel
    # was deleted had no content, so yesterday's channels and their programmes
    # were served until the next event appeared.

    merged = merge_xmltv(
        xmltv_contents,
        generator_name=context.settings.display.xmltv_generator_name,
        generator_url=context.settings.display.xmltv_generator_url,
    )
    output_file = Path(output_path)
    output_file.parent.mkdir(parents=True, exist_ok=True)
    output_file.write_text(merged, encoding="utf-8")
    context.result.file_written = True
    context.result.file_path = str(output_file.absolute())
    context.result.file_size = len(merged)
    logger.info("[GENERATION] EPG written to %s (%s bytes)", output_path, f"{len(merged):,}")


def _channel_number(value: Any) -> float | None:
    """A channel number as Teamarr or Dispatcharr stores it ('1623', 1623.0, '1623.0').

    Kept as a float so a Dispatcharr channel on 1623.1 is not read as 1623.
    """
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _numbers_to_push(
    placed: list[dict], remote_numbers: dict[int, Any] | None, this_pass: list[dict]
) -> list[dict]:
    """The channels whose number in Dispatcharr is not the number Teamarr placed.

    ``placed`` is every numbered channel in number order; ``remote_numbers`` is
    Dispatcharr's own number per channel id. The comparison is with what
    Dispatcharr holds, never with what this pass moved (#1323): in compact mode
    the processor's own passes renumber the database during group processing,
    so by the end of the run nothing is left to move while Dispatcharr still
    has the numbers the channels were created with. A push that failed, a run
    cancelled before this stage and an install already out of step all look
    the same from here and are corrected by the next run that reaches it.

    A channel this pass moved is pushed even when Dispatcharr's list does not
    show it, and when the list could not be read at all only this pass's moves
    are pushed — both are what happened before the comparison existed.
    """
    moved_here = [
        move for move in this_pass if move.get("dispatcharr_channel_id") and move.get("new_number")
    ]
    if remote_numbers is None:
        return moved_here

    moves = []
    for ch in placed:
        remote_id = ch.get("dispatcharr_channel_id")
        target = _channel_number(ch.get("channel_number"))
        if not remote_id or not target or remote_id not in remote_numbers:
            continue
        current = _channel_number(remote_numbers[remote_id])
        if current != target:
            moves.append(
                {
                    "dispatcharr_channel_id": remote_id,
                    "channel_name": ch.get("channel_name"),
                    "old_number": current,
                    # A keyword sub-channel holds a decimal (#1290).
                    "new_number": int(target) if target == int(target) else target,
                }
            )
    moves.extend(
        move for move in moved_here if move["dispatcharr_channel_id"] not in remote_numbers
    )
    return moves


def reassign_global_channels(
    db_factory: Callable[[], Any],
    dispatcharr_client: Any | None,
    update_progress: Callable,
    external_occupied: set[int] | None = None,
) -> bool:
    """Reassign channel numbers globally by sort priority.

    This is the one pass that sends numbers to Dispatcharr. It reads the
    numbers Dispatcharr holds (one read per run) and sends every one that is
    not the number placed (see ``_numbers_to_push``), so a channel in place
    costs no write (#1292) and a renumbering made earlier in the run still
    arrives (#1323).
    """
    from teamarr.database.channel_numbers import (
        get_all_channels_sorted,
        reassign_all_channels,
        should_run_channel_reset,
    )

    update_progress("groups", 94, "Reassigning channels globally by sport/league priority...")
    with db_factory() as conn:
        force_reset = should_run_channel_reset(conn)
        if force_reset:
            update_progress("groups", 94, "Daily channel re-layout (low-traffic reset)...")
        global_result = reassign_all_channels(
            conn, external_occupied=external_occupied, force_reset=force_reset
        )
        if global_result["channels_moved"]:
            logger.info(
                "[GENERATION] Global reassignment: %d channels processed, %d moved",
                global_result["channels_processed"],
                global_result["channels_moved"],
            )
        if not dispatcharr_client:
            return force_reset
        # Read back in number order, the order the allocator placed them in.
        placed = sorted(
            (ch for ch in get_all_channels_sorted(conn) if ch.get("dispatcharr_channel_id")),
            key=lambda ch: (
                _channel_number(ch.get("channel_number")) is None,
                _channel_number(ch.get("channel_number")) or 0,
            ),
        )

    try:
        remote_numbers = dispatcharr_client.channels.fetch_channel_numbers()
    except Exception as exc:  # noqa: BLE001 - an unreadable Dispatcharr is not fatal here
        logger.warning("[GENERATION] Could not read channel numbers from Dispatcharr: %s", exc)
        remote_numbers = None
    moves = _numbers_to_push(placed, remote_numbers, global_result.get("drift_details", []))
    if not moves:
        return force_reset
    if dry_run():
        # Every PATCH is suppressed in a dry run and would be logged as a failure.
        logger.info("[DRY_RUN] %d channel number(s) differ from Dispatcharr; not sent", len(moves))
        return force_reset

    def push(move: dict) -> bool:
        try:
            outcome = dispatcharr_client.channels.update_channel(
                move["dispatcharr_channel_id"], {"channel_number": move["new_number"]}
            )
            if outcome.success:
                return True
            logger.warning(
                "[GENERATION] Failed to sync channel %s to Dispatcharr: %s",
                move.get("channel_name"),
                outcome.error,
            )
        except Exception as exc:  # noqa: BLE001 - per-channel isolation
            logger.warning(
                "[GENERATION] Failed to sync channel %s to Dispatcharr: %s",
                move.get("channel_name"),
                exc,
            )
        return False

    old_numbers = {move.get("old_number") for move in moves}
    new_numbers = {move["new_number"] for move in moves}
    # Moves that need an occupied slot retain the allocator's serial order.
    independent = None not in old_numbers and not old_numbers.intersection(new_numbers)
    if len(moves) > 1 and independent and len(new_numbers) == len(moves):
        with ThreadPoolExecutor(max_workers=8, thread_name_prefix="channel-number") as executor:
            synced = sum(executor.map(carry_log_context(push), moves))
    else:
        synced = sum(map(push, moves))
    if synced:
        logger.info("[GENERATION] Synced %d channel numbers to Dispatcharr", synced)
    return force_reset


__all__ = ["reassign_global_channels", "stage_channel_reassign", "stage_xmltv_save"]
