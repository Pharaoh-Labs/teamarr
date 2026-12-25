"""Early generation preparation phases."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from teamarr.database.settings import get_dispatcharr_settings
from teamarr.dispatcharr import M3UManager
from teamarr.dispatcharr.factory import DispatcharrConnection
from teamarr.services import TeamChannelManager

if TYPE_CHECKING:  # pragma: no cover - typing only
    from teamarr.consumers.generation_pipeline.models import GenerationContext

logger = logging.getLogger(__name__)


def stage_m3u_refresh(
    context: GenerationContext,
    refresh_m3u_accounts: Callable[[Callable[[], Any], Any], dict] | None = None,
) -> None:
    """Refresh M3U accounts before team and group processing.

    Skipped when "Refresh M3U accounts before generation" is off (#1120); the
    result is the same empty shape the helper returns when nothing needs refreshing.
    """
    if context.dispatcharr_client and not _refresh_enabled(context.db_factory):
        context.report("init", 3, "Skipping M3U refresh (turned off in settings)...")
        logger.info("[M3U] Refresh skipped: 'Refresh M3U accounts before generation' is off")
        context.result.m3u_refresh = {"refreshed": 0, "skipped": 0, "failed": 0, "account_ids": []}
        return
    context.report("init", 3, "Refreshing M3U accounts...")
    if context.dispatcharr_client:
        context.result.m3u_refresh = (refresh_m3u_accounts or refresh_m3u_accounts_for_groups)(
            context.db_factory, context.dispatcharr_client
        )


def refresh_channel_snapshot(context: GenerationContext) -> None:
    """Start the run from Dispatcharr's channels as they are now (#1321).

    The channel cache has no expiry and was replaced only by reconciliation at
    the end of a run, so the next run read the previous run's picture: a stream
    order changed in between went unseen for a whole run (and was overwritten
    one run late), and every writer that edits "Dispatcharr's list" in place
    — a detached stream, a keyword move, a drift repair — sent the old order
    back. One list request. A failed read keeps the cache it had.
    """
    client = context.dispatcharr_client
    channels = getattr(client, "channels", None) if client else None
    refresh = getattr(channels, "refresh_channels", None)
    if refresh is None:
        return
    try:
        if refresh() is None:
            logger.warning("[GENERATION] Could not refresh the Dispatcharr channel list")
    except Exception as e:  # noqa: BLE001 - the run goes on with the cache it has
        logger.warning("[GENERATION] Could not refresh the Dispatcharr channel list: %s", e)


def _refresh_enabled(db_factory: Callable[[], Any]) -> bool:
    """Read the switch; an unreadable setting keeps the default (refresh)."""
    try:
        with db_factory() as conn:
            return get_dispatcharr_settings(conn).refresh_m3u_before_generation
    except Exception as e:
        logger.warning("[M3U] Could not read the refresh setting, refreshing: %s", e)
        return True


def stage_prepare_team_channels(context: GenerationContext) -> None:
    """Build the managed team-channel coordinator after team processing."""
    team_channels = (
        context.dispatcharr_client
        if isinstance(context.dispatcharr_client, DispatcharrConnection)
        else None
    )
    team_result = getattr(context, "team_result", None)
    team_results = team_result.results if team_result else []
    dynamic_resolver = None
    if team_channels:
        from teamarr.consumers.lifecycle.dynamic_resolver import DynamicResolver

        # No connection handed over (#938): the resolver loads its names on
        # the first resolve, long after a `with` block here would have closed.
        dynamic_resolver = DynamicResolver()
        dynamic_resolver.initialize(context.db_factory)

    context.team_channel_manager = TeamChannelManager(
        context.db_factory,
        team_channels.channels if team_channels else None,
        team_channels.epg if team_channels else None,
        team_channels.logos if team_channels else None,
        dynamic_resolver=dynamic_resolver,
        sports_service=context.sports_service,
        unverified_team_ids={r.team_id for r in team_results if r.errors},
    )
    context.report(
        "groups",
        50,
        f"Teams complete ({context.result.teams_processed} processed), loading event groups...",
        0,
        1,
        "Loading event groups...",
    )


def refresh_m3u_accounts_for_groups(db_factory: Callable[[], Any], dispatcharr_client: Any) -> dict:
    """Refresh M3U accounts for all enabled event groups."""
    from teamarr.database.groups import get_all_groups

    result = {"refreshed": 0, "skipped": 0, "failed": 0, "account_ids": []}
    with db_factory() as conn:
        groups = get_all_groups(conn, include_disabled=False)

    account_ids = {group.m3u_account_id for group in groups if group.m3u_account_id}
    if not account_ids:
        return result

    result["account_ids"] = list(account_ids)
    raw_client = (
        dispatcharr_client.client
        if isinstance(dispatcharr_client, DispatcharrConnection)
        else dispatcharr_client
    )
    batch_result = M3UManager(raw_client).refresh_multiple(
        list(account_ids), timeout=300, skip_if_recent_minutes=30
    )
    result["refreshed"] = batch_result.succeeded_count - batch_result.skipped_count
    result["skipped"] = batch_result.skipped_count
    result["failed"] = batch_result.failed_count
    result["duration"] = batch_result.duration

    if batch_result.succeeded_count > 0:
        logger.info(
            "[M3U] Refresh: %d refreshed, %d skipped (recently updated)",
            result["refreshed"],
            result["skipped"],
        )

    return result


__all__ = [
    "refresh_m3u_accounts_for_groups",
    "stage_m3u_refresh",
    "stage_prepare_team_channels",
]
