"""Lifecycle and reconciliation phases for the fixed generation pipeline."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from teamarr.dispatcharr import EPGManager
from teamarr.dispatcharr.factory import DispatcharrConnection

if TYPE_CHECKING:  # pragma: no cover - typing only
    from teamarr.consumers.generation_pipeline.models import GenerationContext

# Preserve the established façade logger name for log-based diagnostics.
logger = logging.getLogger("teamarr.consumers.generation")

# How long a run waits for Dispatcharr to parse programmes for channels it has
# just linked to their EPG entry, before refreshing media servers anyway (#855).
NEW_CHANNEL_PROGRAMME_WAIT_SECONDS = 90


def stage_lifecycle_prepare(
    context: GenerationContext,
    lifecycle_factory: Callable[..., Any],
) -> None:
    """Construct lifecycle services and synchronize their prerequisite state."""
    lifecycle_service = lifecycle_factory(
        context.db_factory,
        context.sports_service,
        dispatcharr_client=context.dispatcharr_client,
    )
    context.lifecycle_service = lifecycle_service
    lifecycle_service.compute_external_occupied()
    lifecycle_service.sync_stream_profiles()


def stage_dispatcharr_epg(
    context: GenerationContext,
    cancellation_requested: Callable[[], bool],
) -> None:
    """Refresh Dispatcharr EPG and associate it with managed channels."""
    if not (context.dispatcharr_client and context.settings.dispatcharr.epg_id):
        return
    assert context.lifecycle_service is not None
    assert context.team_channel_manager is not None
    context.report("dispatcharr", 96, "Refreshing Dispatcharr EPG...")
    raw_client = (
        context.dispatcharr_client.client
        if isinstance(context.dispatcharr_client, DispatcharrConnection)
        else context.dispatcharr_client
    )
    epg_manager = EPGManager(raw_client)
    refresh = epg_manager.wait_for_refresh(
        context.settings.dispatcharr.epg_id,
        timeout=300,
        cancellation_check=cancellation_requested,
    )
    context.result.epg_refresh = {
        "success": refresh.success,
        "message": refresh.message,
        "duration": refresh.duration,
    }
    context.report("dispatcharr", 97, "Associating EPG with channels...")
    context.result.epg_association = context.lifecycle_service.associate_epg_with_channels(
        context.settings.dispatcharr.epg_id
    )
    new_tvg_ids = list(context.result.epg_association.pop("new_tvg_ids", None) or [])
    try:
        team_association = context.team_channel_manager.associate_epg(
            context.settings.dispatcharr.epg_id
        )
        new_tvg_ids += team_association.pop("new_tvg_ids", None) or []
        context.result.epg_association["managed_team_channels"] = team_association
    except Exception as exc:  # noqa: BLE001 - per-step isolation
        logger.exception("[GENERATION] Managed team EPG association failed: %s", exc)

    # Linking a channel only queues its programme parse in Dispatcharr. The
    # media-server refresh comes later in this run, and one that reads the
    # guide first shows the new channel with no programmes (#855).
    if new_tvg_ids:
        context.report(
            "dispatcharr", 97, f"Waiting for guide data on {len(new_tvg_ids)} new channel(s)..."
        )
        try:
            context.result.epg_association["programme_wait"] = epg_manager.wait_for_programmes(
                new_tvg_ids,
                timeout=NEW_CHANNEL_PROGRAMME_WAIT_SECONDS,
                cancellation_check=cancellation_requested,
            )
        except Exception as exc:  # noqa: BLE001 - a failed wait must not fail the run
            logger.warning("[GENERATION] Programme wait failed: %s", exc)


def _active_tvg_ids(context: GenerationContext) -> set[str]:
    with context.db_factory() as conn:
        rows = conn.execute("SELECT tvg_id FROM managed_channels WHERE deleted_at IS NULL")
        return {row[0] for row in rows if row[0]}


def strip_deleted_from_xmltv(
    context: GenerationContext,
    deleted: list[dict],
    active_tvg_ids: Callable[[GenerationContext], set[str]] | None = None,
) -> int:
    """Take the channels this run just deleted out of the XMLTV it just wrote (#1350).

    The file is published before the deletion stage. A channel whose delete
    time passes between the two is in the file and then gone from Dispatcharr,
    and stays in the file until the next run. A tvg-id an active channel still
    carries is left alone. Returns the number of elements removed.
    """
    tvg_ids = {d["tvg_id"] for d in deleted if d.get("tvg_id")}
    output_path = getattr(getattr(context.settings, "epg", None), "epg_output_path", None)
    if not tvg_ids or not output_path:
        return 0
    output_file = Path(output_path)
    if not output_file.exists():
        return 0

    from teamarr.utilities.xmltv import strip_channels

    content = output_file.read_text(encoding="utf-8")
    if not any(tvg_id in content for tvg_id in tvg_ids):
        return 0
    tvg_ids -= (active_tvg_ids or _active_tvg_ids)(context)
    stripped, removed = strip_channels(content, tvg_ids)
    if removed:
        output_file.write_text(stripped, encoding="utf-8")
        context.result.file_size = len(stripped)
        logger.info(
            "[GENERATION] Removed %d XMLTV element(s) of %d channel(s) deleted in this run",
            removed,
            len(tvg_ids),
        )
    return removed


def stage_deletions(context: GenerationContext) -> None:
    """Process scheduled channel deletions without failing the generation run."""
    assert context.lifecycle_service is not None
    context.report("lifecycle", 98, "Processing scheduled deletions...")
    try:
        deletion_result = context.lifecycle_service.process_scheduled_deletions()
        context.channels_deleted_count = len(deletion_result.deleted)
        context.result.deletions = {
            "deleted_count": context.channels_deleted_count,
            "error_count": len(deletion_result.errors),
        }
        if deletion_result.deleted:
            logger.info(
                "[GENERATION] Deleted %d expired channel(s)", context.channels_deleted_count
            )
            try:
                strip_deleted_from_xmltv(context, deletion_result.deleted)
            except Exception as exc:  # noqa: BLE001 - the deletions themselves succeeded
                logger.warning("[GENERATION] Could not strip deleted channels from XMLTV: %s", exc)
    except Exception as exc:  # noqa: BLE001 - existing nonfatal boundary
        logger.warning("[GENERATION] Scheduled deletions failed: %s", exc)
        context.result.deletions = {"error": str(exc)}


def stage_reconciliation(
    context: GenerationContext,
    reconciler_factory: Callable[..., Any],
    reconciliation_settings: Callable[[Any], dict],
) -> None:
    """Run optional reconciliation while preserving its nonfatal failure policy."""
    context.report("reconciliation", 99, "Running reconciliation...")
    try:
        with context.db_factory() as conn:
            settings = reconciliation_settings(conn)
        if settings.get("reconcile_on_epg_generation", True):
            reconciliation = reconciler_factory(
                context.db_factory, context.dispatcharr_client
            ).reconcile(auto_fix=False)
            context.result.reconciliation = reconciliation.summary
            if reconciliation.issues_found:
                logger.info("[RECONCILE] Found %d issue(s)", len(reconciliation.issues_found))
    except Exception as exc:  # noqa: BLE001 - existing nonfatal boundary
        logger.warning("[RECONCILE] Failed: %s", exc)
        context.result.reconciliation = {"error": str(exc)}


def stage_stream_audit(
    context: GenerationContext,
    stale_group_detector: Callable[[Callable[[], Any]], Any],
    stream_audit: Callable[[Callable[[], Any], Any], None],
) -> None:
    """Run stale-group and stream audit diagnostics without mutating channels."""
    try:
        stale_group_detector(context.db_factory)
    except Exception as exc:  # noqa: BLE001 - existing nonfatal boundary
        logger.warning("[STALE_GROUPS] Detection failed: %s", exc)
    try:
        stream_audit(context.db_factory, context.dispatcharr_client)
    except Exception as exc:  # noqa: BLE001 - existing nonfatal boundary
        logger.warning("[STREAM_AUDIT] Post-generation audit failed: %s", exc)


__all__ = [
    "stage_deletions",
    "stage_dispatcharr_epg",
    "stage_lifecycle_prepare",
    "stage_reconciliation",
    "stage_stream_audit",
]
