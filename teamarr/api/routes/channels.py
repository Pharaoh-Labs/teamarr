"""Channel management endpoints.

Provides REST API for:
- Listing managed channels
- Manual channel operations (delete, sync)
- Reconciliation (detect and fix issues)
- Lifecycle sync (create/delete based on timing)
"""

import logging
from datetime import UTC, date, datetime
from typing import Any, Literal, cast

from fastapi import APIRouter, HTTPException, Query, status
from pydantic import BaseModel, Field

from teamarr.consumers.generation_status import is_in_progress
from teamarr.database import get_db
from teamarr.database.channels import (
    get_all_managed_channels,
    get_channels_pending_deletion,
    get_managed_channels_for_group,
)
from teamarr.database.channels.crud import mark_all_channels_deleted
from teamarr.database.channels.streams import (
    fetch_stream_stats_by_ids,
    get_channel_streams,
    get_ordered_stream_ids,
    get_stream_match_details,
    get_user_removed_streams,
    refresh_stream_stats,
)
from teamarr.database.channels.types import ManagedChannelStream
from teamarr.database.groups import get_group_names_by_ids
from teamarr.database.managed_team_channel_streams import (
    active_stream_ids,
    get_assigned_team_streams,
    get_user_removed_team_streams,
)
from teamarr.database.managed_team_channels import list_owned_enabled_managed_team_channels
from teamarr.database.managed_team_keyword_channels import list_keyword_channels
from teamarr.database.settings import get_dispatcharr_settings, get_epg_settings
from teamarr.database.stream_ordering_scopes import (
    resolve_managed_team_stream_ordering_rules,
    resolve_stream_ordering_rules,
)
from teamarr.database.teams import get_team_xmltv
from teamarr.dispatcharr import (
    ChannelManager,
    get_dispatcharr_client,
    get_dispatcharr_connection,
)
from teamarr.services import create_channel_service, create_default_service
from teamarr.services.stream_ordering import GameContext, ManagedTeamContext, StreamOrderingService
from teamarr.services.team_channel_status import find_next_live_window
from teamarr.utilities.call_metrics import Consumer, consumer_scope, explicit_attempts
from teamarr.utilities.tz import parse_db_timestamp

logger = logging.getLogger(__name__)


def _safe_isoformat(value: Any) -> str | None:
    """Safely convert a date/datetime value to ISO format string.

    Handles cases where the value might already be a string from the database.

    Strings are normalized through parse_db_timestamp (#511): SQLite-canonical
    naive UTC gains an explicit +00:00 offset. Without one, JS ``new Date()``
    parses the string as browser-LOCAL time, so the UI echoed raw UTC digits.
    Aware inputs keep their instant; non-timestamp strings pass through.
    """
    if value is None:
        return None
    if isinstance(value, str):
        try:
            parsed = parse_db_timestamp(value)
        except ValueError:
            return value
        return parsed.isoformat() if parsed else value
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return str(value)


router = APIRouter()


# =============================================================================
# PYDANTIC MODELS
# =============================================================================


class ManagedChannelModel(BaseModel):
    """Managed channel response model."""

    id: int
    channel_type: Literal["event", "team"] = "event"
    team_id: int | None = None
    # A team's keyword channel (#1289): the keyword label. None on every other row.
    exception_keyword: str | None = None
    event_epg_group_id: int | None = None  # Source group (provenance)
    event_id: str
    event_provider: str
    plugin_id: str | None = None
    plugin_logical_key: str | None = None
    plugin_adoption_key: str | None = None
    plugin_plan_generation: int | None = None
    tvg_id: str
    channel_name: str
    channel_number: str | None = None
    logo_url: str | None = None

    dispatcharr_channel_id: int | None = None
    dispatcharr_uuid: str | None = None

    home_team: str | None = None
    home_team_abbrev: str | None = None
    away_team: str | None = None
    away_team_abbrev: str | None = None
    event_date: str | None = None
    event_name: str | None = None
    league: str | None = None
    sport: str | None = None

    scheduled_delete_at: str | None = None
    sync_status: str = "pending"

    created_at: str | None = None
    updated_at: str | None = None
    deleted_at: str | None = None


class ManagedChannelListResponse(BaseModel):
    """List of managed channels."""

    channels: list[ManagedChannelModel]
    total: int


class ReconciliationRequest(BaseModel):
    """Request for reconciliation."""

    auto_fix: bool = Field(default=False, description="Automatically fix issues")


class ReconciliationIssueModel(BaseModel):
    """Single reconciliation issue."""

    issue_type: str
    severity: str
    managed_channel_id: int | None = None
    dispatcharr_channel_id: int | None = None
    channel_name: str | None = None
    event_id: str | None = None
    details: dict = {}
    suggested_action: str | None = None
    auto_fixable: bool = False


class ReconciliationSummary(BaseModel):
    """Reconciliation summary."""

    orphan_teamarr: int = 0
    orphan_dispatcharr: int = 0
    duplicate: int = 0
    drift: int = 0
    total: int = 0
    fixed: int = 0
    skipped: int = 0
    errors: int = 0


class ReconciliationResponse(BaseModel):
    """Reconciliation response."""

    started_at: str | None = None
    completed_at: str | None = None
    summary: ReconciliationSummary
    issues_found: list[ReconciliationIssueModel] = []
    issues_fixed: list[dict] = []
    issues_skipped: list[dict] = []
    errors: list[str] = []


class SyncResponse(BaseModel):
    """Channel sync response."""

    created_count: int = 0
    existing_count: int = 0
    skipped_count: int = 0
    deleted_count: int = 0
    error_count: int = 0
    created: list[dict] = []
    errors: list[dict] = []


class DeleteResponse(BaseModel):
    """Channel delete response."""

    success: bool
    message: str


class StreamRuleMatch(BaseModel):
    """One ordering rule that matched a stream (priority explainer)."""

    type: str
    value: str
    priority: int
    is_winner: bool  # the priority-mode rule that set the band
    mode: str = "priority"  # 'priority' (band) or 'score' (additive contributor)
    points: int = 0  # signed contribution for score-mode rules
    condition: str = ""  # the rule's "Only when" game condition (#539)


class StreamNameMatch(BaseModel):
    """A name token that produced a match (alias text or team-name form → team)."""

    text: str
    team: str


class ChannelStreamEntry(BaseModel):
    """A single stream attached to a managed channel, with cached stats."""

    dispatcharr_stream_id: int
    stream_name: str | None = None
    source_group: str | None = None
    m3u_account_name: str | None = None
    match_method: str | None = None
    match_type: str | None = None
    # Which side this feed is: 'home', 'away', or None = UNKNOWN (#533).
    # None is a real answer (no feed signal, or a sport with no sides) — the
    # UI renders it as "—", never as the opposite side.
    feed_side: str | None = None
    exception_keyword: str | None = None
    # Active, but held off the channel by the stream limit (#1170). It stays a
    # candidate: a later run attaches it if it ranks inside the limit.
    over_limit: bool = False
    priority: int = 0  # stored sort key from the last generation run
    expected_priority: int = 0  # recomputed under current rules (drives staleness flag)
    stream_stats: dict | None = None
    stream_stats_updated_at: str | None = None
    matched_rules: list[StreamRuleMatch] = []
    sorting_scope: str = "Global"
    # Cache-derived match detail (absent for EPG / dedicated matches)
    matched_event: str | None = None
    matched_league: str | None = None
    cache_match_method: str | None = None
    cache_created_at: str | None = None
    match_aliases: list[StreamNameMatch] = []
    match_patterns: list[StreamNameMatch] = []
    user_corrected: bool = False
    corrected_at: str | None = None


class TeamChannelCurrentEvent(BaseModel):
    """The live programme currently airing on a persistent team channel."""

    title: str | None = None
    sub_title: str | None = None
    is_attached: bool = False
    is_live: bool = False
    start: str | None = None
    stop: str | None = None
    attach_at: str | None = None
    detach_at: str | None = None


class RemovedStreamEntry(BaseModel):
    """A stream the user removed from this channel (#1173). Undo restores it."""

    dispatcharr_stream_id: int
    stream_name: str | None = None
    source_group: str | None = None
    m3u_account_name: str | None = None
    removed_at: str | None = None


class StreamActionResponse(BaseModel):
    """Result of removing or restoring one stream on one channel."""

    success: bool
    message: str


class ChannelStreamsResponse(BaseModel):
    """Streams attached to a managed channel."""

    streams: list[ChannelStreamEntry]
    # Streams the user took off this channel; the run does not put them back.
    removed_streams: list[RemovedStreamEntry] = []
    stats_refreshed: bool = False
    current_event: TeamChannelCurrentEvent | None = None


# Ids at or below -KEYWORD_CHANNEL_ID_BASE name a team's keyword channel
# (#1289); -1 .. above that are main team channels (-team_id).
KEYWORD_CHANNEL_ID_BASE = 1_000_000_000


def _team_channel_ref(conn, channel_id: int) -> tuple[int, str | None]:
    """(team id, keyword label or None) for a negative Channels-page id."""
    if -channel_id < KEYWORD_CHANNEL_ID_BASE:
        return -channel_id, None
    wanted = -channel_id - KEYWORD_CHANNEL_ID_BASE
    for keyword_channel in list_keyword_channels(conn):
        if keyword_channel.id == wanted:
            return keyword_channel.team_id, keyword_channel.exception_keyword
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND, detail=f"Channel {channel_id} not found"
    )


def _effective_team_channel_logo(conn, team_channel: dict) -> str | None:
    """Match Team EPG artwork resolution, excluding the deprecated team override."""
    from teamarr.database.templates import get_template
    from teamarr.services.team_channel_templates import resolve_team_channel_logo

    template_id = team_channel.get("template_id")
    template = get_template(conn, template_id) if template_id else None
    logo = template.team_channel_logo_url if template else None
    if not logo:
        return team_channel["team_logo_url"]
    resolved = resolve_team_channel_logo(
        conn, team_channel, logo, get_epg_settings(conn).art_base_url
    )
    return resolved or team_channel["team_logo_url"]


# =============================================================================
# ENDPOINTS
# =============================================================================


@router.get("/managed", response_model=ManagedChannelListResponse)
def list_managed_channels(
    group_id: int | None = Query(None, description="Filter by source group (provenance)"),
    sport: str | None = Query(None, description="Filter by sport"),
    league: str | None = Query(None, description="Filter by league"),
    include_deleted: bool = Query(False, description="Include deleted channels"),
):
    """List all managed channels.

    Returns channels tracked by Teamarr for lifecycle management.
    Primary filters: sport, league. Secondary: group_id (source provenance).
    """

    with get_db() as conn:
        if group_id:
            channels = get_managed_channels_for_group(
                conn, group_id, include_deleted=include_deleted
            )
        else:
            channels = get_all_managed_channels(
                conn,
                include_deleted=include_deleted,
                sport=sport,
                league=league,
            )
        team_channels = list_owned_enabled_managed_team_channels(conn)
        team_channel_logos = {
            int(channel["team_id"]): _effective_team_channel_logo(conn, channel)
            for channel in team_channels
        }
        team_channel_names = {
            int(channel["team_id"]): channel["team_name"] for channel in team_channels
        }

    # The remote channel name/logo is what subscribers see for this managed
    # output. Read from the pooled connection's channel cache only — no
    # per-row logo GET on a list that the Dashboard polls (#736, #826).
    if team_channels:
        try:
            dispatcharr = get_dispatcharr_connection(get_db)
            remote_channels = (
                {channel.id: channel for channel in dispatcharr.channels.get_channels()}
                if dispatcharr
                else {}
            )
            for channel in team_channels:
                remote = remote_channels.get(channel["dispatcharr_channel_id"])
                if remote:
                    team_channel_names[int(channel["team_id"])] = remote.name
                    if remote.logo_url:
                        team_channel_logos[int(channel["team_id"])] = remote.logo_url
        except Exception:
            logger.debug("[CHANNELS] Could not read managed team channels", exc_info=True)

    if sport:
        team_channels = [channel for channel in team_channels if channel["sport"] == sport]
    if league:
        team_channels = [
            channel for channel in team_channels if channel["primary_league"] == league
        ]

    managed_ids = {channel.id for channel in channels}
    team_models: list[ManagedChannelModel] = []
    for team_channel in team_channels:
        # Keep team-channel audit row ids separate from managed_channels ids.
        synthetic_id = -int(team_channel["team_id"])
        while synthetic_id in managed_ids:
            synthetic_id -= 1
        managed_ids.add(synthetic_id)
        team_models.append(
            ManagedChannelModel(
                id=synthetic_id,
                channel_type="team",
                team_id=team_channel["team_id"],
                event_id=str(team_channel["team_id"]),
                event_provider="teamarr",
                tvg_id=team_channel["channel_id"],
                channel_name=team_channel_names[int(team_channel["team_id"])],
                channel_number=str(team_channel["channel_number"]),
                logo_url=team_channel_logos[int(team_channel["team_id"])],
                dispatcharr_channel_id=team_channel["dispatcharr_channel_id"],
                dispatcharr_uuid=team_channel["dispatcharr_uuid"],
                event_name="Persistent team channel",
                league=team_channel["primary_league"],
                sport=team_channel["sport"],
                sync_status=team_channel["sync_status"],
                created_at=_safe_isoformat(team_channel["created_at"]),
                updated_at=_safe_isoformat(team_channel["updated_at"]),
            )
        )

    # A team's keyword channels that exist right now (#1289), listed after
    # their team. Their ids sit below KEYWORD_CHANNEL_ID_BASE so the stream
    # routes can tell them from a main team channel's -team_id.
    with get_db() as conn:
        keyword_channels = list_keyword_channels(conn, present_only=True)
    owners = {int(channel["team_id"]): channel for channel in team_channels}
    for keyword_channel in keyword_channels:
        owner = owners.get(keyword_channel.team_id)
        if owner is None:
            continue
        team_models.append(
            ManagedChannelModel(
                id=-(KEYWORD_CHANNEL_ID_BASE + keyword_channel.id),
                channel_type="team",
                team_id=keyword_channel.team_id,
                event_id=str(keyword_channel.team_id),
                event_provider="teamarr",
                tvg_id=keyword_channel.tvg_id,
                channel_name=(
                    f"{team_channel_names[keyword_channel.team_id]} "
                    f"({keyword_channel.exception_keyword})"
                ),
                channel_number=keyword_channel.channel_number,
                logo_url=team_channel_logos[keyword_channel.team_id],
                dispatcharr_channel_id=keyword_channel.dispatcharr_channel_id,
                dispatcharr_uuid=keyword_channel.dispatcharr_uuid,
                event_name="Team keyword channel",
                league=owner["primary_league"],
                sport=owner["sport"],
                exception_keyword=keyword_channel.exception_keyword,
                sync_status=keyword_channel.sync_status,
            )
        )

    return ManagedChannelListResponse(
        channels=[
            ManagedChannelModel(
                id=c.id,
                channel_type="event",
                event_epg_group_id=c.event_epg_group_id,
                event_id=c.event_id,
                event_provider=c.event_provider,
                plugin_id=getattr(c, "plugin_id", None),
                plugin_logical_key=getattr(c, "plugin_logical_key", None),
                plugin_adoption_key=getattr(c, "plugin_adoption_key", None),
                plugin_plan_generation=getattr(c, "plugin_plan_generation", None),
                tvg_id=c.tvg_id,
                channel_name=c.channel_name,
                channel_number=str(c.channel_number) if c.channel_number is not None else None,
                logo_url=c.logo_url,
                dispatcharr_channel_id=c.dispatcharr_channel_id,
                dispatcharr_uuid=c.dispatcharr_uuid,
                home_team=c.home_team,
                home_team_abbrev=c.home_team_abbrev,
                away_team=c.away_team,
                away_team_abbrev=c.away_team_abbrev,
                event_date=_safe_isoformat(c.event_date),
                event_name=c.event_name,
                league=c.league,
                sport=c.sport,
                scheduled_delete_at=_safe_isoformat(c.scheduled_delete_at),
                sync_status=c.sync_status,
                created_at=_safe_isoformat(c.created_at),
                updated_at=_safe_isoformat(c.updated_at),
                deleted_at=_safe_isoformat(c.deleted_at),
            )
            for c in channels
        ]
        + team_models,
        total=len(channels) + len(team_models),
    )


@router.get("/managed/{channel_id}", response_model=ManagedChannelModel)
def get_managed_channel(channel_id: int):
    """Get a single managed channel by ID."""
    from teamarr.database.channels import get_managed_channel

    with get_db() as conn:
        channel = get_managed_channel(conn, channel_id)

    if not channel:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Channel {channel_id} not found",
        )

    return ManagedChannelModel(
        id=channel.id,
        event_epg_group_id=channel.event_epg_group_id,
        event_id=channel.event_id,
        event_provider=channel.event_provider,
        plugin_id=getattr(channel, "plugin_id", None),
        plugin_logical_key=getattr(channel, "plugin_logical_key", None),
        plugin_adoption_key=getattr(channel, "plugin_adoption_key", None),
        plugin_plan_generation=getattr(channel, "plugin_plan_generation", None),
        tvg_id=channel.tvg_id,
        channel_name=channel.channel_name,
        channel_number=str(channel.channel_number) if channel.channel_number is not None else None,
        logo_url=channel.logo_url,
        dispatcharr_channel_id=channel.dispatcharr_channel_id,
        dispatcharr_uuid=channel.dispatcharr_uuid,
        home_team=channel.home_team,
        home_team_abbrev=channel.home_team_abbrev,
        away_team=channel.away_team,
        away_team_abbrev=channel.away_team_abbrev,
        event_date=_safe_isoformat(channel.event_date),
        event_name=channel.event_name,
        league=channel.league,
        sport=channel.sport,
        scheduled_delete_at=_safe_isoformat(channel.scheduled_delete_at),
        sync_status=channel.sync_status,
        created_at=_safe_isoformat(channel.created_at),
        updated_at=_safe_isoformat(channel.updated_at),
    )


@router.get("/managed/{channel_id}/streams", response_model=ChannelStreamsResponse)
@explicit_attempts
def get_managed_channel_streams(channel_id: int):
    """Get active streams for a managed channel with cached stats.

    Triggers a stats refresh when any stream has null stats or stats older than 1 hour.
    Source group names are resolved from event_epg_groups via a join.
    """
    from teamarr.database.channels import get_managed_channel

    if channel_id < 0:
        with get_db() as conn:
            team_id, keyword = _team_channel_ref(conn, channel_id)
            team_channels = {
                int(channel["team_id"]): channel
                for channel in list_owned_enabled_managed_team_channels(conn)
            }
            team_channel = team_channels.get(team_id)
            if not team_channel:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Channel {channel_id} not found",
                )
            streams = get_assigned_team_streams(conn, team_id, exception_keyword=keyword)
            # A removed stream is listed on the channel it was taken off.
            removed = [
                row
                for row in get_user_removed_team_streams(conn, team_id)
                if (row.get("exception_keyword") or None) == keyword
            ]
            over_limit_ids = set(
                active_stream_ids(conn, team_id, max_streams=0, exception_keyword=keyword)
            ) - set(active_stream_ids(conn, team_id, exception_keyword=keyword))
            group_names = get_group_names_by_ids(
                conn, [stream["source_group_id"] for stream in [*streams, *removed]]
            )
            xmltv = get_team_xmltv(conn, team_id)
            current = None
            if streams:
                attached = streams[0]
                current = {
                    "title": attached["stream_name"],
                    "sub_title": None,
                    "is_attached": True,
                    "is_live": False,
                    "start": None,
                    "stop": None,
                }
                try:
                    sports_service = create_default_service()
                    with consumer_scope(Consumer.STATUS):
                        event = sports_service.get_event(
                            attached["event_id"], team_channel["primary_league"]
                        )
                    if event:
                        from teamarr.consumers.team_processor import TeamProcessor

                        programme = TeamProcessor(get_db, sports_service).render_event_programme(
                            conn, team_id, event
                        )
                        if programme:
                            current.update(
                                {
                                    "title": programme.title,
                                    "sub_title": programme.subtitle,
                                    "start": programme.start,
                                    "stop": programme.stop,
                                }
                            )
                        else:
                            current["title"] = event.name
                            current["start"] = event.start_time
                except Exception:
                    logger.debug("[CHANNELS] Could not load attached team event", exc_info=True)
            else:
                # The channel's guide remains useful outside its stream window:
                # show the upcoming game even when no stream is currently attached.
                current = find_next_live_window(
                    xmltv["xmltv_content"] if xmltv else None,
                    team_channel["channel_id"],
                )

            ordering_rules, ordering_scope = resolve_managed_team_stream_ordering_rules(conn)
            ordering_service = StreamOrderingService(
                ordering_rules,
                conn,
                managed_team=ManagedTeamContext(
                    provider_team_id=team_channel["provider_team_id"],
                    team_name=team_channel["team_name"],
                    team_abbrev=team_channel["team_abbrev"],
                ),
            )
            sorting_scope = ordering_scope.name
            has_rules = bool(ordering_service.rules)
            # Fetched before scoring: team streams have no cached stats, and a
            # stats_metric rule scored against None silently dropped its
            # points from the explainer (#890).
            stats_by_stream: dict[int, dict] = {}
            try:
                if streams:
                    stats_by_stream = fetch_stream_stats_by_ids(
                        [stream["dispatcharr_stream_id"] for stream in streams], get_db
                    )
            except Exception:
                logger.debug("[CHANNELS] Could not fetch managed team stream stats", exc_info=True)
            stream_models = [
                ManagedChannelStream(
                    id=stream["id"],
                    managed_channel_id=0,
                    dispatcharr_stream_id=stream["dispatcharr_stream_id"],
                    stream_name=stream["stream_name"],
                    source_group_id=stream["source_group_id"],
                    m3u_account_name=stream["m3u_account_name"],
                    match_type=stream["match_type"],
                    match_method=stream["match_method"],
                    feed_team_id=stream["feed_team_id"],
                    feed_side=stream["feed_side"],
                    dispatcharr_channel_group=stream["dispatcharr_channel_group"],
                    dispatcharr_source_channel_id=(
                        stream["dispatcharr_source_channel_id"]
                        if "dispatcharr_source_channel_id" in stream.keys()
                        else None
                    ),
                    priority=stream["priority"],
                    stream_stats=stats_by_stream.get(stream["dispatcharr_stream_id"]),
                )
                for stream in streams
            ]
            matched_by_stream: dict[int, list[StreamRuleMatch]] = {}
            expected_by_stream: dict[int, int] = {}
            for stream in stream_models:
                group_name = (
                    group_names.get(stream.source_group_id)
                    if stream.source_group_id is not None
                    else None
                )
                matched_by_stream[stream.dispatcharr_stream_id] = [
                    StreamRuleMatch(
                        type=entry.type,
                        value=entry.value,
                        priority=entry.priority,
                        is_winner=entry.is_winner,
                        mode=entry.mode,
                        points=entry.points,
                        condition=entry.condition,
                    )
                    for entry in ordering_service.evaluate_rules(stream, group_name)
                ]
                expected_by_stream[stream.dispatcharr_stream_id] = (
                    ordering_service.compute_priority(stream, group_name)
                    if has_rules
                    else stream.priority
                )

            match_pairs = [
                (stream.source_group_id, stream.dispatcharr_stream_id)
                for stream in stream_models
                if stream.source_group_id is not None
            ]
            match_details = get_stream_match_details(conn, match_pairs)

        return ChannelStreamsResponse(
            streams=[
                ChannelStreamEntry(
                    dispatcharr_stream_id=stream["dispatcharr_stream_id"],
                    stream_name=stream["stream_name"],
                    source_group=group_names.get(stream["source_group_id"]),
                    m3u_account_name=stream["m3u_account_name"],
                    match_method=stream["match_method"],
                    match_type=stream["match_type"],
                    feed_side=stream["feed_side"],
                    over_limit=stream["dispatcharr_stream_id"] in over_limit_ids,
                    priority=stream["priority"],
                    expected_priority=expected_by_stream.get(
                        stream["dispatcharr_stream_id"], int(stream["priority"])
                    ),
                    stream_stats=stats_by_stream.get(stream["dispatcharr_stream_id"]),
                    matched_rules=matched_by_stream.get(stream["dispatcharr_stream_id"], []),
                    sorting_scope=sorting_scope,
                    matched_event=current["title"] if current else None,
                    matched_league=team_channel["primary_league"],
                    cache_match_method=(
                        detail := match_details.get(
                            (stream["source_group_id"], stream["dispatcharr_stream_id"]), {}
                        )
                    ).get("match_method"),
                    cache_created_at=(
                        _safe_isoformat(detail.get("created_at"))
                        if detail.get("match_method") == "cache"
                        else None
                    ),
                    match_aliases=[
                        StreamNameMatch(text=alias["alias"], team=alias["team"])
                        for alias in detail.get("aliases", [])
                    ],
                    match_patterns=[
                        StreamNameMatch(text=pattern["token"], team=pattern["team"])
                        for pattern in detail.get("patterns", [])
                    ],
                    user_corrected=detail.get("user_corrected", False),
                    corrected_at=_safe_isoformat(detail.get("corrected_at")),
                )
                for stream in streams
            ],
            removed_streams=[
                RemovedStreamEntry(
                    dispatcharr_stream_id=stream["dispatcharr_stream_id"],
                    stream_name=stream["stream_name"],
                    source_group=group_names.get(stream["source_group_id"]),
                    m3u_account_name=stream["m3u_account_name"],
                    removed_at=_safe_isoformat(stream["removed_at"]),
                )
                for stream in removed
            ],
            current_event=(
                TeamChannelCurrentEvent(
                    title=current["title"],
                    sub_title=current["sub_title"],
                    is_attached=current.get("is_attached", False),
                    is_live=current.get("is_live", False),
                    start=_safe_isoformat(current["start"]),
                    stop=_safe_isoformat(current["stop"]),
                    attach_at=_safe_isoformat(streams[0]["attach_at"]) if streams else None,
                    detach_at=_safe_isoformat(streams[0]["detach_at"]) if streams else None,
                )
                if current
                else None
            ),
        )

    with get_db() as conn:
        channel = get_managed_channel(conn, channel_id)
        if not channel:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Channel {channel_id} not found",
            )

        streams = get_channel_streams(conn, channel_id)
        removed = get_user_removed_streams(conn, channel_id)
        # In its window but past the stream limit (#1170). The live-pinned
        # stream is not known here, so it can read as over the limit while
        # it is in fact held at #1 until the event ends.
        over_limit_ids = set(get_ordered_stream_ids(conn, channel_id, max_streams=0)) - set(
            get_ordered_stream_ids(conn, channel_id)
        )

        # Resolve source group names in one query
        group_ids = [
            s.source_group_id for s in [*streams, *removed] if s.source_group_id is not None
        ]
        group_names = get_group_names_by_ids(conn, group_ids)

        # Refresh stats when any stream has null stats or stats older than 1 hour
        needs_refresh = any(
            s.stream_stats is None
            or (
                s.stream_stats_updated_at is not None
                and (
                    datetime.now(UTC)
                    - datetime.fromisoformat(str(s.stream_stats_updated_at).replace("Z", "+00:00"))
                ).total_seconds()
                > 3600
            )
            for s in streams
        )

        stats_refreshed = False
        if needs_refresh and streams:
            updated = refresh_stream_stats(conn, channel_id)
            if updated:
                streams = get_channel_streams(conn, channel_id)
                stats_refreshed = True

        # Explain each stream's priority: which ordering rules currently match it,
        # plus the priority those current rules WOULD produce (for the staleness
        # flag — the stored priority is a collapsed band*stride-score int once
        # scoring is in play, so the UI can't recompute it from matched_rules alone).
        ordering_rules, ordering_scope = resolve_stream_ordering_rules(
            conn, channel.sport, channel.league
        )
        ordering_service = StreamOrderingService(
            ordering_rules, conn, context=GameContext.from_channel(channel)
        )
        sorting_scope = ordering_scope.name if ordering_scope else "Global"
        # With no rules configured, generation never reorders (streams keep their
        # sequential added order), so 'expected' must mirror the stored priority
        # rather than the service's no-match baseline — otherwise every stream
        # would look stale.
        has_rules = bool(ordering_service.rules)
        matched_by_stream: dict[int, list[StreamRuleMatch]] = {}
        expected_by_stream: dict[int, int] = {}
        for s in streams:
            group_name = group_names.get(s.source_group_id) if s.source_group_id else None
            matched_by_stream[s.dispatcharr_stream_id] = [
                StreamRuleMatch(
                    type=e.type,
                    value=e.value,
                    priority=e.priority,
                    is_winner=e.is_winner,
                    mode=e.mode,
                    points=e.points,
                    condition=e.condition,
                )
                for e in ordering_service.evaluate_rules(s, group_name)
            ]
            expected_by_stream[s.dispatcharr_stream_id] = (
                ordering_service.compute_priority(s, group_name) if has_rules else s.priority
            )

        # Explain how each stream matched its event (cache-derived; absent for
        # EPG / dedicated matches that bypass the fingerprint cache).
        match_pairs = [
            (s.source_group_id, s.dispatcharr_stream_id)
            for s in streams
            if s.source_group_id is not None
        ]
        match_details = get_stream_match_details(conn, match_pairs)

    # The channel represents one event; that's the authoritative matched event for
    # every stream on it. (The fingerprint cache can't be trusted here: EPG streams
    # are time-shared across many event channels, so a stream's cache row points at
    # whatever it last matched, not this channel's event.)
    if channel.home_team or channel.away_team:
        channel_event = f"{channel.away_team or ''} @ {channel.home_team or ''}".strip()
    else:
        channel_event = channel.event_name

    return ChannelStreamsResponse(
        streams=[
            ChannelStreamEntry(
                dispatcharr_stream_id=s.dispatcharr_stream_id,
                stream_name=s.stream_name,
                source_group=group_names.get(s.source_group_id) if s.source_group_id else None,
                m3u_account_name=s.m3u_account_name,
                match_method=s.match_method,
                match_type=s.match_type,
                feed_side=s.feed_side,
                exception_keyword=s.exception_keyword,
                over_limit=s.dispatcharr_stream_id in over_limit_ids,
                priority=s.priority,
                expected_priority=expected_by_stream.get(s.dispatcharr_stream_id, s.priority),
                stream_stats=s.stream_stats,
                stream_stats_updated_at=_safe_isoformat(s.stream_stats_updated_at),
                matched_rules=matched_by_stream.get(s.dispatcharr_stream_id, []),
                sorting_scope=sorting_scope,
                matched_event=channel_event,
                matched_league=channel.league,
                cache_match_method=(
                    d := match_details.get(
                        cast("tuple[int, int]", (s.source_group_id, s.dispatcharr_stream_id)), {}
                    )
                ).get("match_method"),
                cache_created_at=(
                    _safe_isoformat(d.get("created_at"))
                    if d.get("match_method") == "cache"
                    else None
                ),
                match_aliases=[
                    StreamNameMatch(text=a["alias"], team=a["team"]) for a in d.get("aliases", [])
                ],
                match_patterns=[
                    StreamNameMatch(text=p["token"], team=p["team"]) for p in d.get("patterns", [])
                ],
                user_corrected=d.get("user_corrected", False),
                corrected_at=_safe_isoformat(d.get("corrected_at")),
            )
            for s in streams
        ],
        removed_streams=[
            RemovedStreamEntry(
                dispatcharr_stream_id=s.dispatcharr_stream_id,
                stream_name=s.stream_name,
                source_group=group_names.get(s.source_group_id) if s.source_group_id else None,
                m3u_account_name=s.m3u_account_name,
                removed_at=_safe_isoformat(s.removed_at),
            )
            for s in removed
        ],
        stats_refreshed=stats_refreshed,
    )


def _change_channel_stream(channel_id: int, stream_id: int, *, removing: bool) -> None:
    """Run a remove or restore and map its failures to HTTP errors."""
    from teamarr.services import channel_stream_exclusion as exclusion

    try:
        client = get_dispatcharr_client(get_db)
    except Exception:
        client = None
    channel_manager = ChannelManager(client) if client else None
    try:
        if channel_id < 0:
            action = exclusion.remove_team_stream if removing else exclusion.restore_team_stream
            with get_db() as conn:
                team_id, _ = _team_channel_ref(conn, channel_id)
            action(get_db, channel_manager, team_id, stream_id)
        else:
            action = exclusion.remove_event_stream if removing else exclusion.restore_event_stream
            action(get_db, channel_manager, channel_id, stream_id)
    except exclusion.StreamNotOnChannel as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except exclusion.DispatcharrUpdateFailed as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Dispatcharr did not accept the change: {exc}",
        ) from exc


@router.delete("/managed/{channel_id}/streams/{stream_id}", response_model=StreamActionResponse)
def remove_managed_channel_stream(channel_id: int, stream_id: int):
    """Remove one stream from one managed channel (#1173).

    The stream is detached in Dispatcharr at once and later runs do not put
    it back on this channel. Other channels are not affected. On an event
    channel the removal lasts as long as the channel; on a team channel
    (negative id) it covers the game the stream is carrying. Removing the
    last stream leaves the channel in place with no streams.
    """
    _change_channel_stream(channel_id, stream_id, removing=True)
    return StreamActionResponse(success=True, message=f"Stream {stream_id} removed")


@router.post(
    "/managed/{channel_id}/streams/{stream_id}/restore", response_model=StreamActionResponse
)
def restore_managed_channel_stream(channel_id: int, stream_id: int):
    """Undo a removal made with the DELETE route above (#1173).

    The stream is attached in Dispatcharr again at the end of the channel's
    list; the next run places it by the stream ordering rules.
    """
    _change_channel_stream(channel_id, stream_id, removing=False)
    return StreamActionResponse(success=True, message=f"Stream {stream_id} restored")


@router.delete("/managed/{channel_id}", response_model=DeleteResponse)
def delete_managed_channel(channel_id: int):
    """Delete a managed channel.

    Removes the channel from Dispatcharr (if configured) and marks as deleted in DB.
    """
    from teamarr.database.channels import get_managed_channel

    with get_db() as conn:
        channel = get_managed_channel(conn, channel_id)
        if not channel:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Channel {channel_id} not found",
            )

    # Get Dispatcharr client (may be None if not configured)
    try:
        client = get_dispatcharr_client(get_db)
    except Exception:
        client = None

    # Get sports service for template resolution
    sports_service = create_default_service()
    channel_service = create_channel_service(get_db, sports_service, client)

    with get_db() as conn:
        success = channel_service.delete_channel(conn, channel_id, reason="manual")

    if success:
        return DeleteResponse(
            success=True,
            message=f"Channel '{channel.channel_name}' deleted",
        )
    else:
        return DeleteResponse(
            success=False,
            message="Failed to delete channel",
        )


@router.post("/sync", response_model=SyncResponse)
def sync_lifecycle():
    """Trigger lifecycle sync.

    Creates channels that are due and deletes expired channels.
    Requires Dispatcharr to be configured.
    """

    with get_db() as conn:
        settings = get_dispatcharr_settings(conn)

    if not settings.enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Dispatcharr not configured",
        )

    # Get Dispatcharr client
    try:
        client = get_dispatcharr_client(get_db)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to connect to Dispatcharr: {e}",
        ) from e

    if not client:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Dispatcharr connection not available",
        )

    # Get sports service for template resolution
    sports_service = create_default_service()
    channel_service = create_channel_service(get_db, sports_service, client)

    # Process scheduled deletions
    result = channel_service.process_scheduled_deletions()

    return SyncResponse(
        deleted_count=len(result.deleted),
        error_count=len(result.errors),
        errors=result.errors,
    )


@router.get("/reconciliation/status", response_model=ReconciliationResponse)
def get_reconciliation_status():
    """Get reconciliation status (detect only).

    Checks all channels for issues without making any changes.
    """

    with get_db() as conn:
        settings = get_dispatcharr_settings(conn)

    if not settings.enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Dispatcharr not configured",
        )

    # Get Dispatcharr client
    try:
        client = get_dispatcharr_client(get_db)
    except Exception:
        client = None

    sports_service = create_default_service()
    channel_service = create_channel_service(get_db, sports_service, client)

    # Run detect-only
    result = channel_service.reconcile(auto_fix=False)

    return ReconciliationResponse(
        started_at=result.started_at.isoformat() if result.started_at else None,
        completed_at=result.completed_at.isoformat() if result.completed_at else None,
        summary=ReconciliationSummary(
            orphan_teamarr=result.summary.orphan_teamarr,
            orphan_dispatcharr=result.summary.orphan_dispatcharr,
            duplicate=result.summary.duplicates,
            drift=result.summary.drift,
        ),
        issues_found=[
            ReconciliationIssueModel(
                issue_type=i.issue_type,
                severity=i.severity,
                managed_channel_id=i.managed_channel_id,
                dispatcharr_channel_id=i.dispatcharr_channel_id,
                channel_name=i.channel_name,
                event_id=i.event_id,
                details=i.details,
                suggested_action=i.suggested_action,
                auto_fixable=i.auto_fixable,
            )
            for i in result.issues_found
        ],
        issues_fixed=[],
        issues_skipped=[],
        errors=result.errors,
    )


@router.post("/reconciliation/fix", response_model=ReconciliationResponse)
def fix_reconciliation(request: ReconciliationRequest):
    """Run reconciliation with optional auto-fix.

    Detects issues and optionally fixes them based on settings.
    """

    with get_db() as conn:
        settings = get_dispatcharr_settings(conn)

    if not settings.enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Dispatcharr not configured",
        )

    # Get Dispatcharr client
    try:
        client = get_dispatcharr_client(get_db)
    except Exception as e:
        if request.auto_fix:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Cannot auto-fix without Dispatcharr connection: {e}",
            ) from e
        client = None

    sports_service = create_default_service()
    channel_service = create_channel_service(get_db, sports_service, client)

    # Run reconciliation
    result = channel_service.reconcile(auto_fix=request.auto_fix)

    return ReconciliationResponse(
        started_at=result.started_at.isoformat() if result.started_at else None,
        completed_at=result.completed_at.isoformat() if result.completed_at else None,
        summary=ReconciliationSummary(
            orphan_teamarr=result.summary.orphan_teamarr,
            orphan_dispatcharr=result.summary.orphan_dispatcharr,
            duplicate=result.summary.duplicates,
            drift=result.summary.drift,
        ),
        issues_found=[
            ReconciliationIssueModel(
                issue_type=i.issue_type,
                severity=i.severity,
                managed_channel_id=i.managed_channel_id,
                dispatcharr_channel_id=i.dispatcharr_channel_id,
                channel_name=i.channel_name,
                event_id=i.event_id,
                details=i.details,
                suggested_action=i.suggested_action,
                auto_fixable=i.auto_fixable,
            )
            for i in result.issues_found
        ],
        issues_fixed=[],
        issues_skipped=[],
        errors=result.errors,
    )


@router.get("/pending-deletions")
def get_pending_deletions() -> dict:
    """Get channels pending deletion.

    Returns channels that are past their scheduled delete time.
    """

    with get_db() as conn:
        channels = get_channels_pending_deletion(conn)

    return {
        "count": len(channels),
        "channels": [
            {
                "id": c.id,
                "channel_name": c.channel_name,
                "tvg_id": c.tvg_id,
                "scheduled_delete_at": _safe_isoformat(c.scheduled_delete_at),
                "dispatcharr_channel_id": c.dispatcharr_channel_id,
            }
            for c in channels
        ],
    }


@router.get("/history/{channel_id}")
def get_channel_history(
    channel_id: int,
    limit: int = Query(50, ge=1, le=500, description="Maximum records to return"),
) -> dict:
    """Get history for a managed channel."""
    from teamarr.database.channels import get_channel_history, get_managed_channel

    with get_db() as conn:
        channel = get_managed_channel(conn, channel_id)
        if not channel:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Channel {channel_id} not found",
            )

        history = get_channel_history(conn, channel_id, limit=limit)

    return {
        "channel_id": channel_id,
        "channel_name": channel.channel_name,
        "history": history,
    }


@router.delete("/dispatcharr/{channel_id}", response_model=DeleteResponse)
def delete_dispatcharr_channel(channel_id: int):
    """Delete a channel directly from Dispatcharr by its Dispatcharr ID.

    Use this for orphan_dispatcharr channels that exist in Dispatcharr
    but aren't tracked by Teamarr. This bypasses the managed channels table.
    """

    with get_db() as conn:
        settings = get_dispatcharr_settings(conn)

    if not settings.enabled:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Dispatcharr not configured",
        )

    try:
        client = get_dispatcharr_client(get_db)
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to connect to Dispatcharr: {e}",
        ) from e

    if not client:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Dispatcharr connection not available",
        )

    manager = ChannelManager(client)

    # First verify the channel exists
    channel = manager.get_channel(channel_id, use_cache=False)
    if not channel:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Channel {channel_id} not found in Dispatcharr",
        )

    # Delete it
    result = manager.delete_channel(channel_id)

    if result.success:
        return DeleteResponse(
            success=True,
            message=f"Channel '{channel.name}' (ID: {channel_id}) deleted from Dispatcharr",
        )
    else:
        return DeleteResponse(
            success=False,
            message=f"Failed to delete channel: {result.error}",
        )


# =============================================================================
# RESET ALL TEAMARR CHANNELS
# =============================================================================


class ResetChannelInfo(BaseModel):
    """Info about a Teamarr channel in Dispatcharr."""

    dispatcharr_channel_id: int
    uuid: str | None = None
    tvg_id: str
    channel_name: str
    channel_number: str | None = None
    stream_count: int = 0


class ResetPreviewResponse(BaseModel):
    """Response for reset preview."""

    success: bool
    channel_count: int
    channels: list[ResetChannelInfo]


class ResetExecuteResponse(BaseModel):
    """Response for reset execution."""

    success: bool
    deleted_count: int
    error_count: int
    errors: list[str] = Field(default_factory=list)


@router.get("/reset", response_model=ResetPreviewResponse)
def preview_reset_channels():
    """Preview all Teamarr-created channels that would be deleted by reset.

    Returns all channels in Dispatcharr with teamarr-event-* tvg_id,
    regardless of whether they're tracked in managed_channels.
    """

    client = get_dispatcharr_client(get_db)
    if not client:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Dispatcharr connection not available",
        )

    manager = ChannelManager(client)
    all_channels = manager.get_channels()

    # Find ALL teamarr-event channels
    teamarr_channels = []
    for ch in all_channels:
        tvg_id = ch.tvg_id or ""
        if tvg_id.startswith("teamarr-event-"):
            teamarr_channels.append(
                ResetChannelInfo(
                    dispatcharr_channel_id=ch.id,
                    uuid=ch.uuid,
                    tvg_id=tvg_id,
                    channel_name=ch.name,
                    channel_number=ch.channel_number,
                    stream_count=len(ch.streams) if ch.streams else 0,
                )
            )

    return ResetPreviewResponse(
        success=True,
        channel_count=len(teamarr_channels),
        channels=teamarr_channels,
    )


@router.post("/reset", response_model=ResetExecuteResponse)
def execute_reset_channels():
    """Delete ALL Teamarr-created channels from Dispatcharr.

    This is a destructive operation that removes all channels with
    teamarr-event-* tvg_id. Also marks all managed_channels as deleted.

    Will fail if EPG generation is currently in progress.
    """

    # Check if EPG generation is in progress
    if is_in_progress():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot reset channels while EPG generation is in progress",
        )

    client = get_dispatcharr_client(get_db)
    if not client:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Dispatcharr connection not available",
        )

    manager = ChannelManager(client)
    all_channels = manager.get_channels()

    deleted_count = 0
    errors: list[str] = []

    # Find and delete ALL teamarr-event channels
    for ch in all_channels:
        tvg_id = ch.tvg_id or ""
        if not tvg_id.startswith("teamarr-event-"):
            continue

        result = manager.delete_channel(ch.id)
        if result.success:
            deleted_count += 1
        else:
            errors.append(f"Failed to delete {ch.name}: {result.error}")

    # Mark all managed_channels as deleted

    with get_db() as conn:
        mark_all_channels_deleted(conn)

    return ResetExecuteResponse(
        success=len(errors) == 0,
        deleted_count=deleted_count,
        error_count=len(errors),
        errors=errors,
    )
