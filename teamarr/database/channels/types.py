"""Channel database types and dataclasses.

Data types for managed channels, streams, and exception keywords.
"""

import json
from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class ManagedChannel:
    """A managed channel owned by an event.

    Core identity: (event_id, event_provider, exception_keyword, primary_stream_id).
    Plugin identity: (plugin_id, plugin_logical_key). Both are independent of
    channel number, stream selection, and display name.
    The event_epg_group_id tracks which source group supplied the first stream (provenance).
    """

    id: int
    event_epg_group_id: int | None  # Source group (provenance, not ownership)
    event_id: str
    event_provider: str
    tvg_id: str
    channel_name: str
    plugin_id: str | None = None
    plugin_logical_key: str | None = None
    plugin_adoption_key: str | None = None
    plugin_plan_generation: int | None = None
    channel_number: str | None = None
    logo_url: str | None = None

    # Dispatcharr integration
    dispatcharr_channel_id: int | None = None
    dispatcharr_uuid: str | None = None
    dispatcharr_logo_id: int | None = None

    # Channel settings
    channel_group_id: int | None = None
    channel_profile_ids: list[int] = field(default_factory=list)
    primary_stream_id: int | None = None
    exception_keyword: str | None = None
    feed_team_id: str | None = None

    # Event context
    home_team: str | None = None
    home_team_abbrev: str | None = None
    away_team: str | None = None
    away_team_abbrev: str | None = None
    event_date: datetime | None = None
    event_name: str | None = None
    league: str | None = None
    sport: str | None = None

    # Lifecycle
    # (#522) Session-aware estimated event end, set at creation. The delete-time
    # recalc applies timing policy to this instead of re-deriving it from
    # event_date + sport duration, which can't see sessions. None = unknown
    # (pre-column rows) → recalc falls back to the naive derivation.
    event_end_estimate: datetime | None = None
    # (#950) Event season type; season-conditioned pinned blocks read it on re-layout.
    season_type: str | None = None
    tournament_id: str | None = None  # ESPN tournament id (#1412)
    # (#1018) Session / card-segment code the channel was created for; segment-
    # conditioned pinned blocks read it on re-layout.
    segment: str | None = None
    # (#539) Whether the event lists a home/away-market broadcaster; None = unknown.
    has_local_broadcast: bool | None = None
    scheduled_delete_at: datetime | None = None
    deleted_at: datetime | None = None
    delete_reason: str | None = None

    # Sync status
    sync_status: str = "pending"
    sync_message: str | None = None
    last_verified_at: datetime | None = None

    # Timestamps
    created_at: datetime | None = None
    updated_at: datetime | None = None

    @classmethod
    def from_row(cls, row: dict) -> "ManagedChannel":
        """Create from database row dict."""
        profile_ids = row.get("channel_profile_ids")
        if profile_ids and isinstance(profile_ids, str):
            try:
                profile_ids = json.loads(profile_ids)
            except json.JSONDecodeError:
                profile_ids = []

        return cls(
            id=row["id"],
            event_epg_group_id=row.get("event_epg_group_id"),
            event_id=row["event_id"],
            event_provider=row["event_provider"],
            tvg_id=row["tvg_id"],
            channel_name=row["channel_name"],
            plugin_id=row.get("plugin_id"),
            plugin_logical_key=row.get("plugin_logical_key"),
            plugin_adoption_key=row.get("plugin_adoption_key"),
            plugin_plan_generation=row.get("plugin_plan_generation"),
            channel_number=row.get("channel_number"),
            logo_url=row.get("logo_url"),
            dispatcharr_channel_id=row.get("dispatcharr_channel_id"),
            dispatcharr_uuid=row.get("dispatcharr_uuid"),
            dispatcharr_logo_id=row.get("dispatcharr_logo_id"),
            channel_group_id=row.get("channel_group_id"),
            channel_profile_ids=profile_ids or [],
            primary_stream_id=row.get("primary_stream_id"),
            exception_keyword=row.get("exception_keyword"),
            feed_team_id=row.get("feed_team_id"),
            home_team=row.get("home_team"),
            home_team_abbrev=row.get("home_team_abbrev"),
            away_team=row.get("away_team"),
            away_team_abbrev=row.get("away_team_abbrev"),
            event_date=row.get("event_date"),
            event_name=row.get("event_name"),
            league=row.get("league"),
            sport=row.get("sport"),
            event_end_estimate=row.get("event_end_estimate"),
            season_type=row.get("season_type"),
            tournament_id=row.get("tournament_id"),
            segment=row.get("segment"),
            has_local_broadcast=(
                bool(row["has_local_broadcast"])
                if row.get("has_local_broadcast") is not None
                else None
            ),
            scheduled_delete_at=row.get("scheduled_delete_at"),
            deleted_at=row.get("deleted_at"),
            delete_reason=row.get("delete_reason"),
            sync_status=row.get("sync_status", "pending"),
            sync_message=row.get("sync_message"),
            last_verified_at=row.get("last_verified_at"),
            created_at=row.get("created_at"),
            updated_at=row.get("updated_at"),
        )


@dataclass
class ManagedChannelStream:
    """A stream attached to a managed channel."""

    id: int
    managed_channel_id: int
    dispatcharr_stream_id: int
    stream_name: str | None = None
    source_group_id: int | None = None
    source_group_type: str = "parent"
    priority: int = 0
    m3u_account_id: int | None = None
    m3u_account_name: str | None = None
    exception_keyword: str | None = None
    match_type: str = "event"
    match_method: str | None = None  # 'epg', 'fuzzy', etc. — drives the epg_match ordering rule
    # (#829) Matched EPG programme title|sub_title for EPG-matched streams;
    # exception keywords are checked against it after the stream name.
    epg_program_title: str | None = None
    # (#489) Resolved feed/matched team — provider team id, same namespace as
    # managed_channels.feed_team_id. Drives team_feed/not_team_feed ordering
    # rules ahead of the name regex. NULL = no team resolved for this stream.
    feed_team_id: str | None = None
    # (#533) Which side this feed is: 'home', 'away', or None = UNKNOWN.
    # Tri-state on purpose — None is a real answer (no feed signal on the
    # stream, or a sport with no sides at all), NEVER "not home therefore
    # away". Drives home_feed/away_feed ordering rules; unknown matches
    # neither and falls to the catch-all band.
    feed_side: str | None = None
    # DP channel's own group name (channel-source streams) — drives the
    # dispatcharr_group ordering rule (ybt.3). NULL for non-channel-source streams.
    dispatcharr_channel_group: str | None = None
    # Stable DP channel group id for channel-source stream-profile overrides.
    dispatcharr_channel_group_id: int | None = None
    # (#971) The DP channel a channel-source stream was read from — drives the
    # dispatcharr_channel ordering rule. NULL for non-channel-source streams.
    dispatcharr_source_channel_id: int | None = None
    # (#893) The stream's own M3U group, for exception keywords with M3U-group
    # sources. NULL on rows attached before the columns existed.
    m3u_group_id: int | None = None
    m3u_group_name: str | None = None
    added_at: datetime | None = None
    removed_at: datetime | None = None
    # Time-windowed membership (epic teamarr-183.5). NULL = full-life.
    attach_at: datetime | None = None
    detach_at: datetime | None = None
    # Stream stats cached from Dispatcharr (video codec, resolution, bitrate, fps, etc.)
    stream_stats: dict | None = None
    stream_stats_updated_at: datetime | None = None

    @property
    def measured_dead_or_blank(self) -> bool:
        """Whether a probe has actually found this stream unwatchable (#670).

        Reads two conventional keys out of the cached ``stream_stats``: ``alive``
        false, or ``blank_detected`` true. Both are written by whatever probed
        the stream — Teamarr never probes anything itself.

        Deliberately three-state in effect, not two. This is False when there
        are no stats, when the keys are absent, and when they are present but
        unreadable, because *not knowing* a stream is dead is not the same as
        knowing it is alive, and every caller here acts on the difference. A
        zero bitrate is likewise not consulted: an unmeasured stream reports
        zero exactly as a dead one does, and only these two keys distinguish
        them.
        """
        stats = self.stream_stats
        if not isinstance(stats, dict):
            return False
        if "alive" in stats and stats["alive"] is not None and not stats["alive"]:
            return True
        return bool(stats.get("blank_detected"))

    @classmethod
    def from_row(cls, row: dict) -> "ManagedChannelStream":
        """Create from database row dict."""
        import json as _json

        raw_stats = row.get("stream_stats")
        stream_stats = None
        if isinstance(raw_stats, str):
            try:
                stream_stats = _json.loads(raw_stats)
            except Exception:
                stream_stats = None
        elif isinstance(raw_stats, dict):
            stream_stats = raw_stats
        return cls(
            id=row["id"],
            managed_channel_id=row["managed_channel_id"],
            dispatcharr_stream_id=row["dispatcharr_stream_id"],
            stream_name=row.get("stream_name"),
            source_group_id=row.get("source_group_id"),
            source_group_type=row.get("source_group_type", "parent"),
            priority=row.get("priority", 0),
            m3u_account_id=row.get("m3u_account_id"),
            m3u_account_name=row.get("m3u_account_name"),
            exception_keyword=row.get("exception_keyword"),
            match_type=row.get("match_type", "event"),
            match_method=row.get("match_method"),
            epg_program_title=row.get("epg_program_title"),
            feed_team_id=row.get("feed_team_id"),
            feed_side=row.get("feed_side"),
            dispatcharr_channel_group=row.get("dispatcharr_channel_group"),
            dispatcharr_channel_group_id=row.get("dispatcharr_channel_group_id"),
            dispatcharr_source_channel_id=row.get("dispatcharr_source_channel_id"),
            m3u_group_id=row.get("m3u_group_id"),
            m3u_group_name=row.get("m3u_group_name"),
            added_at=row.get("added_at"),
            removed_at=row.get("removed_at"),
            attach_at=row.get("attach_at"),
            detach_at=row.get("detach_at"),
            stream_stats=stream_stats,
            stream_stats_updated_at=row.get("stream_stats_updated_at"),
        )
