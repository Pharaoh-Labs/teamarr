"""Settings Pydantic models.

All request/response models for settings endpoints.
"""

from dataclasses import asdict
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, Field, field_serializer, field_validator

# Sentinel value for masked secrets in API responses.
# Update handlers should treat this as "unchanged" (skip update).
MASKED_SECRET = "********"

_ModelT = TypeVar("_ModelT", bound=BaseModel)


def to_model(model_cls: type[_ModelT], settings_obj: Any) -> _ModelT:
    """Build an API model from a settings dataclass.

    Field names match by construction (guarded by tests/test_settings_registry.py);
    dataclass fields the model doesn't expose are ignored.
    """
    return model_cls(**asdict(settings_obj))


def sent_or_skip(update: BaseModel, field: str) -> Any:
    """A clearable field's value if the client sent it, else "leave alone" (#1367).

    For settings where NULL is a real value (a group id, an upper bound), the
    database layer reads None as "clear" and only ``_NOT_PROVIDED`` as "not
    mentioned". A Pydantic field the client omitted is None too, so passing it
    straight through cleared every such setting a partial save did not name.
    An explicit ``null`` in the body is still a clear.
    """
    from teamarr.database.settings.update import _NOT_PROVIDED

    return getattr(update, field) if field in update.model_fields_set else _NOT_PROVIDED


def unmask_or_skip(value: str | None) -> str | None:
    """Convert masked secret back to None so DB update skips the field."""
    return None if value == MASKED_SECRET else value


def merge_masked_servers(incoming: list[dict], stored: list[Any]) -> list[dict]:
    """Resolve MASKED_SECRET password/api_key values from stored entries (#471).

    Server lists are full-replace on update, and the UI round-trips the
    masked sentinel for secrets the user didn't touch. Each incoming entry
    is matched to a stored entry by URL first (rows can be reordered), then
    by position, and masked secrets are swapped for the stored values.
    """
    by_url = {s.url: s for s in stored if getattr(s, "url", None)}
    merged: list[dict] = []
    for i, entry in enumerate(incoming):
        e = dict(entry)
        match = by_url.get(e.get("url")) or (stored[i] if i < len(stored) else None)
        for secret in ("password", "api_key", "token"):
            if e.get(secret) == MASKED_SECRET:
                e[secret] = getattr(match, secret, None) if match else None
        merged.append(e)
    return merged


def _validate_profile_ids(v: Any) -> list[str | int] | None:
    """Validate channel_profile_ids accepts mixed int/str types.

    Pydantic v2 union validation can fail on mixed types when the first
    element is an int (it infers list[int] and rejects subsequent strings).
    This validator explicitly handles the mixed case.
    """
    if v is None:
        return None
    if not isinstance(v, list):
        return v
    result: list[str | int] = []
    for item in v:
        if isinstance(item, int):
            result.append(item)
        elif isinstance(item, str):
            # Keep wildcards as strings, convert numeric strings to int
            if item in ("{sport}", "{league}"):
                result.append(item)
            elif item.isdigit():
                result.append(int(item))
            else:
                result.append(item)
        else:
            # Let Pydantic handle invalid types
            result.append(item)
    return result


# =============================================================================
# DISPATCHARR SETTINGS
# =============================================================================


class DispatcharrSettingsModel(BaseModel):
    """Dispatcharr integration settings."""

    enabled: bool = False
    url: str | None = None
    username: str | None = None
    password: str | None = None
    # Preferred credential (#817); masked like the password
    api_key: str | None = None

    @field_serializer("password", "api_key")
    @classmethod
    def _mask_secret(cls, v: str | None) -> str | None:
        return MASKED_SECRET if v else None

    epg_id: int | None = None
    # None = all profiles, [] = no profiles, [1,2,...] = specific profiles
    # Supports int IDs and string wildcards like "{sport}", "{league}"
    default_channel_profile_ids: list[str | int] | None = None
    # Default stream profile for event channels (overrideable per-group)
    default_stream_profile_id: int | None = None
    # Default channel group for event channels (overrideable per-league)
    default_channel_group_id: int | None = None
    # Channel group mode: 'static', 'sport', 'league', or custom pattern
    default_channel_group_mode: str | None = None
    # {exception_keyword} value for channels no keyword matched (None = empty)
    untagged_keyword_label: str | None = None
    # Dedicated output defaults for managed Team EPG channels.
    managed_team_channel_profile_ids: list[str | int] | None = None
    managed_team_channel_group_id: int | None = None
    # False = team channels keep their own group; True = group with their league (#940)
    managed_team_channel_league_groups: bool = False
    # True = exception keywords apply to managed team channels (#1289)
    managed_team_channel_exception_keywords: bool = False
    # True = no event channel for a game of a team with a managed team channel (#1353)
    managed_team_channel_replaces_event_channel: bool = False
    # Clean up ALL unused logos in Dispatcharr after generation
    cleanup_unused_logos: bool = False
    # Refresh the Dispatcharr M3U account before a generation run and a group preview (#1120)
    refresh_m3u_before_generation: bool = True

    @field_validator(
        "default_channel_profile_ids", "managed_team_channel_profile_ids", mode="before"
    )
    @classmethod
    def validate_profile_ids(cls, v: Any) -> list[str | int] | None:
        return _validate_profile_ids(v)


class DispatcharrSettingsUpdate(BaseModel):
    """Update model for Dispatcharr settings (all fields optional)."""

    enabled: bool | None = None
    url: str | None = None
    username: str | None = None
    password: str | None = None
    # Omitted or masked = keep; "" = remove the key (back to username/password)
    api_key: str | None = None
    epg_id: int | None = None
    default_channel_profile_ids: list[str | int] | None = None
    default_stream_profile_id: int | None = None
    default_channel_group_id: int | None = None
    default_channel_group_mode: str | None = None
    untagged_keyword_label: str | None = None
    managed_team_channel_profile_ids: list[str | int] | None = None
    managed_team_channel_group_id: int | None = None
    managed_team_channel_league_groups: bool | None = None
    managed_team_channel_exception_keywords: bool | None = None
    managed_team_channel_replaces_event_channel: bool | None = None
    cleanup_unused_logos: bool | None = None
    refresh_m3u_before_generation: bool | None = None

    @field_validator(
        "default_channel_profile_ids", "managed_team_channel_profile_ids", mode="before"
    )
    @classmethod
    def validate_profile_ids(cls, v: Any) -> list[str | int] | None:
        return _validate_profile_ids(v)


class ConnectionTestRequest(BaseModel):
    """Request to test Dispatcharr connection."""

    url: str | None = Field(None, description="Override URL (uses saved if not provided)")
    username: str | None = Field(None, description="Override username")
    password: str | None = Field(None, description="Override password")
    api_key: str | None = Field(None, description="Override API key (wins over a password)")


class ApiKeyAdoptResponse(BaseModel):
    """Result of switching the saved Dispatcharr connection to an API key (#817)."""

    success: bool
    # True = a new key was generated (the account had none); False = adopted the existing one
    created: bool = False
    error: str | None = None


class ConnectionTestResponse(BaseModel):
    """Response from connection test."""

    success: bool
    url: str | None = None
    username: str | None = None
    version: str | None = None
    account_count: int | None = None
    group_count: int | None = None
    channel_count: int | None = None
    error: str | None = None
    # "api_key" or "password": which credential the test used
    auth_method: str | None = None


# =============================================================================
# LIFECYCLE SETTINGS
# =============================================================================


class LifecycleSettingsModel(BaseModel):
    """Channel lifecycle settings."""

    channel_create_timing: str = "same_day"
    channel_delete_timing: str = "same_day"
    channel_pre_buffer_minutes: int = 60
    channel_post_buffer_minutes: int = 60
    channel_create_postponed: bool = True
    channel_range_start: int = 101
    channel_range_end: int | None = None


# =============================================================================
# RECONCILIATION SETTINGS
# =============================================================================


class ReconciliationSettingsModel(BaseModel):
    """Reconciliation settings."""

    reconcile_on_epg_generation: bool = True
    reconcile_on_startup: bool = True
    auto_fix_orphan_teamarr: bool = True
    auto_fix_orphan_dispatcharr: bool = True
    auto_fix_duplicates: bool = False
    default_duplicate_event_handling: str = "consolidate"
    channel_history_retention_days: int = 90
    run_detail_retention_days: int = Field(default=7, ge=1, le=365)
    run_history_retention_days: int = Field(default=30, ge=1, le=365)


# =============================================================================
# SCHEDULER SETTINGS
# =============================================================================


class SchedulerSettingsModel(BaseModel):
    """Scheduler settings."""

    enabled: bool = True
    interval_minutes: int = 15
    # Scheduled channel reset (for Jellyfin logo cache issues)
    channel_reset_enabled: bool = False
    channel_reset_cron: str | None = None
    # Source discovery (#997); the scan runs once a day, no cron to set (#1027)
    source_discovery_mode: str = "suggest"
    source_discovery_auto_max_streams: int = 1000
    # Source lifecycle rules (#1058)
    source_idle_days: int = 14
    source_gone_days: int = 14
    source_missing_delete_days: int = 0


class SchedulerSettingsUpdate(BaseModel):
    """Update model for scheduler settings (all fields optional)."""

    enabled: bool | None = None
    interval_minutes: int | None = None
    channel_reset_enabled: bool | None = None
    channel_reset_cron: str | None = None
    source_discovery_mode: Literal["off", "suggest"] | None = None
    source_discovery_auto_max_streams: int | None = None
    source_idle_days: int | None = None
    source_gone_days: int | None = None
    source_missing_delete_days: int | None = None


class SchedulerStatusResponse(BaseModel):
    """Scheduler status response."""

    running: bool
    cron_expression: str | None = None
    last_run: str | None = None
    next_run: str | None = None


# =============================================================================
# EPG SETTINGS
# =============================================================================


class EPGSettingsModel(BaseModel):
    """EPG generation settings."""

    team_schedule_days_ahead: int = 30
    event_match_days_ahead: int = 3
    epg_output_days_ahead: int = 14
    epg_lookback_hours: int = 6
    epg_timezone: str = "America/New_York"
    epg_output_path: str = "./data/teamarr.xml"
    include_final_events: bool = False
    midnight_crossover_mode: str = "postgame"
    cron_expression: str = "0 * * * *"
    epg_xtream_fallback_enabled: bool = False
    epg_xtream_cache_hours: int = 24
    epg_channel_source_enabled: bool = False
    epg_channel_source_groups: list[int] = []
    stream_profile_overrides: list[dict[str, int | str]] = []
    epg_stream_pre_buffer_minutes: int = 60
    epg_stream_post_buffer_minutes: int = 60
    tennis_majors_only: bool = False
    art_base_url: str = ""


# =============================================================================
# DURATION SETTINGS
# =============================================================================

# Dynamic dict - sports are defined in teamarr/database/settings/types.py DurationSettings
# No need to duplicate field definitions here
DurationSettingsModel = dict[str, float]


# =============================================================================
# DISPLAY SETTINGS
# =============================================================================


class DisplaySettingsModel(BaseModel):
    """Display and formatting settings."""

    time_format: str = "12h"
    show_timezone: bool = True
    sport_naming: str = "us"  # 'us' | 'international' (#691)
    matchup_order: str = "auto"  # 'auto' | 'away_first' | 'home_first' (#692)
    channel_id_format: str = "{team_name|pascal}.{league_id}"
    xmltv_generator_name: str = "Teamarr"
    xmltv_generator_url: str = "https://github.com/Pharaoh-Labs/teamarr"
    tsdb_api_key: str | None = None  # Optional TheSportsDB premium API key
    getting_started_dismissed: bool = False  # Dashboard checklist closed (#818)

    @field_serializer("tsdb_api_key")
    @classmethod
    def _mask_tsdb_key(cls, v: str | None) -> str | None:
        return MASKED_SECRET if v else None


class TSDBKeyValidationRequest(BaseModel):
    """Request to validate a TSDB API key."""

    api_key: str = Field(..., description="TSDB API key to validate")


class TSDBKeyValidationResponse(BaseModel):
    """Response from TSDB API key validation.

    TSDB is premium-key only (#676): validity is the only signal, the old
    is_premium flag is gone.
    """

    valid: bool
    message: str


# =============================================================================
# TEAM FILTER SETTINGS
# =============================================================================


class TeamFilterSettingsModel(BaseModel):
    """Default team filtering settings for event groups."""

    enabled: bool = True  # Default filter on/off; a source's own filter applies either way
    include_teams: list[dict] | None = None
    exclude_teams: list[dict] | None = None
    mode: str = "include"
    bypass_filter_for_playoffs: bool = False  # Include all playoff and All-Star games


class TeamFilterSettingsUpdate(BaseModel):
    """Update model for team filter settings."""

    enabled: bool | None = None
    include_teams: list[dict] | None = None
    exclude_teams: list[dict] | None = None
    mode: str | None = None
    clear_include_teams: bool = False
    clear_exclude_teams: bool = False
    bypass_filter_for_playoffs: bool | None = None


# =============================================================================
# CHANNEL NUMBERING SETTINGS
# =============================================================================


class ChannelNumberingSettingsModel(BaseModel):
    """Global channel numbering and consolidation settings."""

    global_channel_mode: str = "auto"  # 'auto', 'manual'
    league_channel_starts: dict = {}  # {"nfl": 1001, "nba": 2001}
    global_consolidation_mode: str = "consolidate"  # 'consolidate', 'separate'
    channel_stability_mode: str = "compact"  # 'compact', 'gap', 'strict'
    channel_gap_size: int = 3
    channel_order_mode: str = "sport_league"  # 'sport_league', 'start_time' (#934)
    keyword_sub_channels_event: bool = False  # (#1290)
    keyword_sub_channels_team: bool = False
    channel_daily_reset_enabled: bool = True
    channel_daily_reset_time: str = "04:00"
    force_channel_relayout_pending: bool = False  # one-shot re-grid armed for next run


class ChannelNumberingSettingsUpdate(BaseModel):
    """Update model for channel numbering settings (all fields optional)."""

    global_channel_mode: str | None = None
    league_channel_starts: dict | None = None
    global_consolidation_mode: str | None = None
    channel_stability_mode: str | None = None
    channel_gap_size: int | None = None
    channel_order_mode: str | None = None
    keyword_sub_channels_event: bool | None = None
    keyword_sub_channels_team: bool | None = None
    channel_daily_reset_enabled: bool | None = None
    channel_daily_reset_time: str | None = None


# =============================================================================
# MANAGED TEAM CHANNEL SETTINGS
# =============================================================================


class ManagedTeamChannelSettingsModel(BaseModel):
    """Dedicated numbering settings for persistent Team EPG channels."""

    range_start: int = 9000
    range_end: int | None = None
    priority_ids: list[int] = []
    lifecycle: Literal["persistent", "in_season", "game_days"] = "persistent"


class ManagedTeamChannelSettingsUpdate(BaseModel):
    """Partial update model for managed Team EPG channel settings."""

    range_start: int | None = None
    range_end: int | None = None
    priority_ids: list[int] | None = None
    lifecycle: Literal["persistent", "in_season", "game_days"] | None = None


# =============================================================================
# STREAM ORDERING SETTINGS
# =============================================================================


class StreamOrderingRuleModel(BaseModel):
    """A single stream ordering rule.

    Two rule classes (epic teamarr-5ag), discriminated by ``mode``:
    'priority' (hard, first-match band; ordered by ``priority``) and 'score'
    (soft, additive; ``points`` are summed across matched score rules). ``mode``
    defaults to 'priority' — the legacy-safe fallback, so a request that omits it
    (old client, pre-feature import) keeps hard behaviour. The add-rule UI sends
    'score' explicitly for new rules.
    """

    type: str = Field(..., description="Rule type: 'm3u', 'group', or 'regex'")
    value: str = Field(..., description="M3U account name, group name, or regex pattern")
    priority: int = Field(..., ge=1, le=99, description="Priority (1-99, lower = higher)")
    mode: Literal["priority", "score"] = Field(
        "priority", description="'priority' (hard band) or 'score' (additive)"
    )
    points: int = Field(
        0, ge=-100000, le=100000, description="Signed points, summed for score-mode rules"
    )
    condition: str = Field(
        "",
        description=(
            "Optional game condition (#539): '' (always), 'no_local_broadcast', "
            "or 'season:preseason|regular|postseason'"
        ),
    )


class StreamOrderingSettingsModel(BaseModel):
    """Stream ordering rules for prioritizing streams within channels."""

    rules: list[StreamOrderingRuleModel] = Field(
        default_factory=list, description="List of ordering rules, evaluated by priority"
    )
    pin_top_stream_while_live: bool = Field(
        True,
        description=(
            "Keep the top stream fixed once the event starts (#232 live pin). "
            "False lets the rules reorder slot 1 during the event (#1187)."
        ),
    )
    max_streams_per_channel: int = Field(
        0,
        ge=0,
        description=(
            "Most streams kept on one channel after ordering; 0 = unlimited (#1170). "
            "The live-pinned stream is never held back; keyword streams are not counted."
        ),
    )
    stream_ordering_enabled: bool = Field(
        True,
        description=(
            "False = Teamarr never orders a channel's streams (#1321): new streams are "
            "added at the end of the order Dispatcharr holds, gone ones are removed, "
            "and the rules, the live pin and the stream limit do not apply."
        ),
    )
    keep_unmanaged_streams: bool = Field(
        False,
        description=(
            "Read only while stream_ordering_enabled is false (#1321). True = a stream "
            "on a channel that Teamarr never put there is left where it is."
        ),
    )


class StreamOrderingSettingsUpdate(BaseModel):
    """Update model for stream ordering settings (full replacement)."""

    rules: list[StreamOrderingRuleModel] = Field(
        ..., description="Complete list of rules (replaces existing)"
    )
    pin_top_stream_while_live: bool | None = Field(
        None, description="Omit to leave the live-pin setting unchanged"
    )
    max_streams_per_channel: int | None = Field(
        None, ge=0, le=500, description="Omit to leave the stream limit unchanged; 0 = unlimited"
    )
    stream_ordering_enabled: bool | None = Field(
        None, description="Omit to leave the ordering switch unchanged"
    )
    keep_unmanaged_streams: bool | None = Field(
        None, description="Omit to leave the setting unchanged"
    )


class StreamOrderingScopeModel(BaseModel):
    """A scoped stream-ordering ruleset, independently persisted from global rules."""

    id: int
    name: str = Field(..., min_length=1)
    sports: list[str] = Field(default_factory=list)
    leagues: list[str] = Field(default_factory=list)
    rules: list[StreamOrderingRuleModel] = Field(default_factory=list)
    use_global_scoring: bool = True
    use_global_priority: bool = True


class StreamOrderingScopeUpdate(BaseModel):
    """Create or fully replace a scoped stream-ordering ruleset."""

    name: str = Field(..., min_length=1)
    sports: list[str] = Field(default_factory=list)
    leagues: list[str] = Field(default_factory=list)
    rules: list[StreamOrderingRuleModel] = Field(default_factory=list)
    use_global_scoring: bool = True
    use_global_priority: bool = True


class ManagedTeamStreamOrderingScopeModel(BaseModel):
    """The fixed stream-ordering ruleset for persistent managed team channels."""

    name: str = "Team Channels"
    rules: list[StreamOrderingRuleModel] = Field(default_factory=list)
    use_global_scoring: bool = True
    use_global_priority: bool = True
    has_managed_channels: bool = False


class ManagedTeamStreamOrderingScopeUpdate(BaseModel):
    """Replacement payload for the fixed managed-team ruleset."""

    rules: list[StreamOrderingRuleModel] = Field(default_factory=list)
    use_global_scoring: bool = True
    use_global_priority: bool = True


# =============================================================================
# UPDATE CHECK SETTINGS
# =============================================================================


class UpdateCheckSettingsModel(BaseModel):
    """Update check and notification settings."""

    enabled: bool = True  # Master toggle for update checking
    notify_stable: bool = True  # Notify about stable releases
    notify_dev: bool = True  # Notify about dev builds (if running dev)
    github_owner: str = "Pharaoh-Labs"  # Repository owner (for forks)
    github_repo: str = "teamarr"  # Repository name (for forks)
    dev_branch: str = "dev"  # Branch to check for dev builds
    auto_detect_branch: bool = True  # Auto-detect branch from version string


class UpdateCheckSettingsUpdate(BaseModel):
    """Update model for update check settings (all fields optional)."""

    enabled: bool | None = None
    notify_stable: bool | None = None
    notify_dev: bool | None = None
    github_owner: str | None = None
    github_repo: str | None = None
    dev_branch: str | None = None
    auto_detect_branch: bool | None = None


class UpdateInfoModel(BaseModel):
    """Information about available updates."""

    current_version: str
    latest_version: str | None
    update_available: bool
    checked_at: str  # ISO timestamp
    build_type: str  # "stable", "dev", or "unknown"
    download_url: str | None = None
    latest_stable: str | None = None
    latest_dev: str | None = None
    latest_date: str | None = None  # ISO timestamp of when latest version was released


# =============================================================================
# FEED SEPARATION SETTINGS
# =============================================================================


class FeedSeparationSettingsModel(BaseModel):
    """Feed separation settings for HOME/AWAY stream detection."""

    enabled: bool = False  # Master toggle
    sports: list[str] = []  # Sport codes to split; [] = all sports (#732)
    home_terms: list[str] = ["HOME"]  # Terms that indicate home feed
    away_terms: list[str] = ["AWAY"]  # Terms that indicate away feed
    detect_team_names: bool = True  # Also detect team names as feed indicators
    label_style: str = "team_name"  # 'team_name', 'short_name', 'home_away'
    unlabeled_streams: str = "separate"  # 'separate' or 'ignore' (#828)


class FeedSeparationSettingsUpdate(BaseModel):
    """Update model for feed separation settings (all fields optional)."""

    enabled: bool | None = None
    sports: list[str] | None = None
    home_terms: list[str] | None = None
    away_terms: list[str] | None = None
    detect_team_names: bool | None = None
    label_style: str | None = None
    unlabeled_streams: str | None = None


# =============================================================================
# EMBY SETTINGS
# =============================================================================


class MediaServerEntryModel(BaseModel):
    """One Emby/Jellyfin server target (#471). Secrets are masked per entry."""

    name: str = ""
    url: str | None = None
    username: str | None = None
    password: str | None = None
    api_key: str | None = None

    @field_serializer("password")
    @classmethod
    def _mask_password(cls, v: str | None) -> str | None:
        return MASKED_SECRET if v else None

    @field_serializer("api_key")
    @classmethod
    def _mask_api_key(cls, v: str | None) -> str | None:
        return MASKED_SECRET if v else None


class MediaServerEntryUpdateModel(BaseModel):
    """Update-path twin of MediaServerEntryModel — NO masking serializers.

    The response model's field_serializers also run during model_dump(),
    which masked freshly-entered secrets in the update route before the
    merge step could see them — new credentials stored as None (#491).
    Updates must carry values verbatim; merge_masked_servers handles the
    masked sentinels the UI round-trips for untouched fields.
    """

    name: str = ""
    url: str | None = None
    username: str | None = None
    password: str | None = None
    api_key: str | None = None


class EmbySettingsModel(BaseModel):
    """Emby integration settings."""

    enabled: bool = False
    servers: list[MediaServerEntryModel] = []


class EmbySettingsUpdate(BaseModel):
    """Update model for Emby settings (all fields optional)."""

    enabled: bool | None = None
    # Full-replace: send the complete list. Untouched secrets may be sent as
    # the masked sentinel; the route merges stored values back per entry.
    servers: list[MediaServerEntryUpdateModel] | None = None


class EmbyConnectionTestRequest(BaseModel):
    """Request to test Emby connection."""

    url: str | None = Field(None, description="Override URL (uses saved if not provided)")
    username: str | None = Field(None, description="Override username")
    password: str | None = Field(None, description="Override password")
    api_key: str | None = Field(None, description="Override API key")


class EmbyConnectionTestResponse(BaseModel):
    """Response from Emby connection test."""

    success: bool
    server_name: str | None = None
    server_version: str | None = None
    error: str | None = None


# =============================================================================
# JELLYFIN SETTINGS
# =============================================================================


class JellyfinSettingsModel(BaseModel):
    """Jellyfin integration settings."""

    enabled: bool = False
    servers: list[MediaServerEntryModel] = []


class JellyfinSettingsUpdate(BaseModel):
    """Update model for Jellyfin settings (all fields optional)."""

    enabled: bool | None = None
    # Full-replace: send the complete list. Untouched secrets may be sent as
    # the masked sentinel; the route merges stored values back per entry.
    servers: list[MediaServerEntryUpdateModel] | None = None


class JellyfinConnectionTestRequest(BaseModel):
    """Request to test Jellyfin connection."""

    url: str | None = Field(None, description="Override URL (uses saved if not provided)")
    username: str | None = Field(None, description="Override username")
    password: str | None = Field(None, description="Override password")
    api_key: str | None = Field(None, description="Override API key")


class JellyfinConnectionTestResponse(BaseModel):
    """Response from Jellyfin connection test."""

    success: bool
    server_name: str | None = None
    server_version: str | None = None
    error: str | None = None


# =============================================================================
# CHANNELS DVR SETTINGS
# =============================================================================


class ChannelsDVRServerModel(BaseModel):
    """One Channels DVR server target (#381)."""

    name: str = ""
    url: str | None = None
    source_name: str | None = None
    lineup_id: str | None = None


class ChannelsDVRSettingsModel(BaseModel):
    """Channels DVR integration settings."""

    enabled: bool = False
    servers: list[ChannelsDVRServerModel] = []


class ChannelsDVRSettingsUpdate(BaseModel):
    """Update model for Channels DVR settings (all fields optional).

    `servers` is full-replace: send the complete list.
    """

    enabled: bool | None = None
    servers: list[ChannelsDVRServerModel] | None = None


class ChannelsDVRConnectionTestRequest(BaseModel):
    """Request to test Channels DVR connection."""

    url: str | None = Field(None, description="Override URL (uses saved if not provided)")
    source_name: str | None = Field(None, description="Override source name")


class ChannelsDVRConnectionTestResponse(BaseModel):
    """Response from Channels DVR connection test."""

    success: bool
    server_version: str | None = None
    source_name: str | None = None
    error: str | None = None


class ChannelsDVRSourcesResponse(BaseModel):
    """List of M3U sources discovered on the Channels DVR server."""

    success: bool
    sources: list[str] = []
    error: str | None = None


class ChannelsDVRLineup(BaseModel):
    """An XMLTV lineup configured on the Channels DVR server."""

    id: str
    name: str


class ChannelsDVRLineupsResponse(BaseModel):
    """List of XMLTV lineups discovered on the Channels DVR server."""

    success: bool
    lineups: list[ChannelsDVRLineup] = []
    error: str | None = None


# =============================================================================
# PLEX SETTINGS
# =============================================================================


class PlexServerModel(BaseModel):
    """One Plex Media Server target. The token is masked."""

    name: str = ""
    url: str | None = None
    token: str | None = None
    dvr_id: str | None = None
    device_key: str | None = None
    channel_profile_id: int | str | None = None

    @field_serializer("token")
    @classmethod
    def _mask_token(cls, v: str | None) -> str | None:
        return MASKED_SECRET if v else None


class PlexServerUpdateModel(BaseModel):
    """Update-path twin of PlexServerModel — NO masking serializer.

    See MediaServerEntryUpdateModel for why: the response model's
    field_serializer also runs during model_dump(), which would mask a
    freshly-entered token before merge_masked_servers ever saw it.
    """

    name: str = ""
    url: str | None = None
    token: str | None = None
    dvr_id: str | None = None
    device_key: str | None = None
    channel_profile_id: int | str | None = None


class PlexSettingsModel(BaseModel):
    """Plex integration settings."""

    enabled: bool = False
    servers: list[PlexServerModel] = []


class PlexSettingsUpdate(BaseModel):
    """Update model for Plex settings (all fields optional).

    `servers` is full-replace: send the complete list.
    """

    enabled: bool | None = None
    servers: list[PlexServerUpdateModel] | None = None


class SiloServerModel(BaseModel):
    """One Silo server target (#1396). The API key is masked."""

    name: str = ""
    url: str | None = None
    api_key: str | None = None
    source_id: str | None = None
    guide_source_id: str | None = None

    @field_serializer("api_key")
    @classmethod
    def _mask_api_key(cls, v: str | None) -> str | None:
        return MASKED_SECRET if v else None


class SiloServerUpdateModel(BaseModel):
    """Update-path twin of SiloServerModel — NO masking serializer.

    See MediaServerEntryUpdateModel for why.
    """

    name: str = ""
    url: str | None = None
    api_key: str | None = None
    source_id: str | None = None
    guide_source_id: str | None = None


class SiloSettingsModel(BaseModel):
    """Silo integration settings."""

    enabled: bool = False
    servers: list[SiloServerModel] = []


class SiloSettingsUpdate(BaseModel):
    """Update model for Silo settings (all fields optional).

    `servers` is full-replace: send the complete list.
    """

    enabled: bool | None = None
    servers: list[SiloServerUpdateModel] | None = None


class SiloConnectionTestRequest(BaseModel):
    """Request to test a Silo connection."""

    url: str | None = Field(None, description="Override URL (uses saved if not provided)")
    api_key: str | None = Field(None, description="Override API key")
    source_id: str | None = Field(None, description="Live source ID to check")
    guide_source_id: str | None = Field(None, description="Guide source ID to check")


class SiloConnectionTestResponse(BaseModel):
    """Response from a Silo connection test.

    `ids_checked` is False when the key may only refresh (admin:tv:refresh):
    such a key cannot read a source, so the two IDs were not verified.
    """

    success: bool
    ids_checked: bool = False
    source_name: str | None = None
    guide_source_name: str | None = None
    error: str | None = None


class PlexConnectionTestRequest(BaseModel):
    """Request to test Plex connection."""

    url: str | None = Field(None, description="Override URL (uses saved if not provided)")
    token: str | None = Field(None, description="Override token")


class PlexConnectionTestResponse(BaseModel):
    """Response from Plex connection test."""

    success: bool
    dvr_count: int | None = None
    error: str | None = None


class PlexDeviceModel(BaseModel):
    """One HDHomeRun (emulated) device attached to a Plex DVR."""

    key: str
    device_id: str | None = None
    uri: str | None = None
    profile_hint: str | None = None
    channel_count: int = 0


class PlexDvrModel(BaseModel):
    """One DVR configured in Plex Live TV, with its devices."""

    key: str
    lineup_title: str | None = None
    devices: list[PlexDeviceModel] = []


class PlexDvrsResponse(BaseModel):
    """DVR/device discovery response, for the Settings device picker."""

    success: bool
    dvrs: list[PlexDvrModel] = []
    error: str | None = None


# =============================================================================
# PROVIDER PROXY SETTINGS
# =============================================================================


class ProxySettingsModel(BaseModel):
    """SOCKS5 policy for provider upstream requests."""

    enabled: bool = False
    url: str | None = None
    user_agent: str | None = None
    excluded_providers: list[str] = []

    @field_serializer("url")
    @classmethod
    def _mask_url(cls, v: str | None) -> str | None:
        return MASKED_SECRET if v else None


class ProxySettingsUpdate(BaseModel):
    """Update model for provider SOCKS5 settings (all fields optional)."""

    enabled: bool | None = None
    url: str | None = None
    user_agent: str | None = None
    excluded_providers: list[str] | None = None


# =============================================================================
# ALL SETTINGS
# =============================================================================


class AllSettingsModel(BaseModel):
    """Complete application settings."""

    dispatcharr: DispatcharrSettingsModel
    lifecycle: LifecycleSettingsModel
    reconciliation: ReconciliationSettingsModel
    scheduler: SchedulerSettingsModel
    epg: EPGSettingsModel
    durations: DurationSettingsModel
    display: DisplaySettingsModel
    team_filter: TeamFilterSettingsModel | None = None
    channel_numbering: ChannelNumberingSettingsModel | None = None
    stream_ordering: StreamOrderingSettingsModel | None = None
    update_check: UpdateCheckSettingsModel | None = None
    feed_separation: FeedSeparationSettingsModel | None = None
    emby: EmbySettingsModel = EmbySettingsModel()
    jellyfin: JellyfinSettingsModel = JellyfinSettingsModel()
    channelsdvr: ChannelsDVRSettingsModel = ChannelsDVRSettingsModel()
    plex: PlexSettingsModel = PlexSettingsModel()
    silo: SiloSettingsModel = SiloSettingsModel()
    proxy: ProxySettingsModel = ProxySettingsModel()
    epg_generation_counter: int = 0
    schema_version: int = 44

    # UI timezone info (read-only, from environment or fallback to epg_timezone)
    ui_timezone: str = "America/New_York"
    ui_timezone_source: str = "epg"  # "env" if from UI_TIMEZONE env var, "epg" if fallback
