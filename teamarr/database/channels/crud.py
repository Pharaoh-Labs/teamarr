"""Managed channel CRUD operations.

Create, Read, Update, Delete operations for managed_channels table.
"""

import json
import logging
from collections.abc import Callable
from sqlite3 import Connection

from teamarr.utilities.tz import now_user

from .types import ManagedChannel

logger = logging.getLogger(__name__)

# Cache for column existence checks (cleared on module reload)
_column_cache: dict[str, bool] = {}


def _has_column(conn: Connection, table: str, column: str) -> bool:
    """Check if a column exists in a table (cached per session)."""
    key = f"{table}.{column}"
    if key not in _column_cache:
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        _column_cache[key] = column in cols
    return _column_cache[key]


def _core_owner_clause(conn: Connection, prefix: str = "") -> str:
    """Compatibility with legacy/minimal tables used by migration fixtures.

    Do not use the process-global _has_column cache: it can retain the schema
    of a different connection (or a database before reconciliation).
    """
    columns = {row[1] for row in conn.execute("PRAGMA table_info(managed_channels)")}
    return f" AND {prefix}plugin_id IS NULL" if "plugin_id" in columns else ""


def create_managed_channel(
    conn: Connection,
    event_epg_group_id: int | None,
    event_id: str,
    event_provider: str,
    tvg_id: str,
    channel_name: str,
    **kwargs,
) -> int:
    """Create a managed channel record.

    Simple INSERT - V1 parity. No reactivation logic needed since tvg_id
    is no longer UNIQUE. Soft-deleted records naturally coexist with new ones.

    Args:
        conn: Database connection
        event_epg_group_id: Source group ID (provenance — which group
            supplied the first stream). May be None.
        event_id: Event ID from provider
        event_provider: Provider name (espn, tsdb, etc.)
        tvg_id: XMLTV TVG ID
        channel_name: Display name
        **kwargs: Additional fields (channel_number, logo_url, etc.)

    Returns:
        ID of created record
    """
    # Build column list and values
    columns = [
        "event_id",
        "event_provider",
        "tvg_id",
        "channel_name",
    ]
    values: list = [event_id, event_provider, tvg_id, channel_name]

    plugin_id = kwargs.get("plugin_id")
    ownership = ("plugin_logical_key", "plugin_adoption_key", "plugin_plan_generation")
    if plugin_id is None:
        if any(kwargs.get(key) is not None for key in ownership):
            raise ValueError("core channels cannot carry plugin ownership keys")
    elif (
        not plugin_id
        or not kwargs.get("plugin_logical_key")
        or not kwargs.get("plugin_adoption_key")
    ):
        raise ValueError("plugin channels require non-empty identity and adoption keys")

    # event_epg_group_id is optional (provenance, not ownership)
    if event_epg_group_id is not None:
        columns.append("event_epg_group_id")
        values.append(event_epg_group_id)

    # Add optional fields
    allowed_fields = [
        "plugin_id",
        "plugin_logical_key",
        "plugin_adoption_key",
        "plugin_plan_generation",
        "channel_number",
        "logo_url",
        "dispatcharr_channel_id",
        "dispatcharr_uuid",
        "dispatcharr_logo_id",
        "channel_group_id",
        "channel_profile_ids",
        "primary_stream_id",
        "exception_keyword",
        "feed_team_id",
        "home_team",
        "home_team_abbrev",
        "home_team_logo",
        "away_team",
        "away_team_abbrev",
        "away_team_logo",
        "event_date",
        "event_name",
        "league",
        "sport",
        "venue",
        "broadcast",
        "event_end_estimate",
        "season_type",
        "tournament_id",
        "segment",
        "has_local_broadcast",
        "scheduled_delete_at",
        "sync_status",
    ]

    for field_name in allowed_fields:
        if field_name in kwargs and kwargs[field_name] is not None:
            # Skip feed_team_id if column doesn't exist yet (migration v69)
            if field_name == "feed_team_id" and not _has_column(
                conn, "managed_channels", "feed_team_id"
            ):
                continue
            columns.append(field_name)
            value = kwargs[field_name]
            # Serialize lists/dicts to JSON
            if isinstance(value, (list, dict)):
                value = json.dumps(value)
            values.append(value)

    placeholders = ", ".join(["?"] * len(values))
    column_str = ", ".join(columns)

    cursor = conn.execute(
        f"INSERT INTO managed_channels ({column_str}) VALUES ({placeholders})",
        values,
    )
    channel_id = cursor.lastrowid
    assert channel_id is not None  # just-inserted row always has a rowid
    logger.info(
        "[CREATED] Managed channel id=%d name=%s event=%s", channel_id, channel_name, event_id
    )
    return channel_id


def get_managed_channel(conn: Connection, channel_id: int) -> ManagedChannel | None:
    """Get a managed channel by ID.

    Args:
        conn: Database connection
        channel_id: Channel ID

    Returns:
        ManagedChannel or None if not found
    """
    cursor = conn.execute("SELECT * FROM managed_channels WHERE id = ?", (channel_id,))
    row = cursor.fetchone()
    if not row:
        return None
    return ManagedChannel.from_row(dict(row))


def get_managed_channel_by_tvg_id(conn: Connection, tvg_id: str) -> ManagedChannel | None:
    """Get a managed channel by TVG ID.

    Args:
        conn: Database connection
        tvg_id: TVG ID

    Returns:
        ManagedChannel or None if not found
    """
    cursor = conn.execute(
        f"""SELECT * FROM managed_channels
           WHERE tvg_id = ? AND deleted_at IS NULL{_core_owner_clause(conn)}""",
        (tvg_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return ManagedChannel.from_row(dict(row))


def get_managed_channel_by_event(
    conn: Connection,
    event_id: str,
    event_provider: str,
    group_id: int | None = None,
) -> ManagedChannel | None:
    """Get a managed channel by event ID.

    Args:
        conn: Database connection
        event_id: Event ID
        event_provider: Provider name
        group_id: Optional group filter

    Returns:
        ManagedChannel or None if not found
    """
    if group_id:
        cursor = conn.execute(
            f"""SELECT * FROM managed_channels
               WHERE event_id = ? AND event_provider = ?
                  AND event_epg_group_id = ? AND deleted_at IS NULL{_core_owner_clause(conn)}""",
            (event_id, event_provider, group_id),
        )
    else:
        cursor = conn.execute(
            f"""SELECT * FROM managed_channels
                WHERE event_id = ? AND event_provider = ? AND deleted_at IS NULL
                  {_core_owner_clause(conn)}""",
            (event_id, event_provider),
        )
    row = cursor.fetchone()
    if not row:
        return None
    return ManagedChannel.from_row(dict(row))


def get_managed_channel_by_dispatcharr_id(
    conn: Connection,
    dispatcharr_channel_id: int,
) -> ManagedChannel | None:
    """Get a managed channel by Dispatcharr channel ID.

    Args:
        conn: Database connection
        dispatcharr_channel_id: Dispatcharr channel ID

    Returns:
        ManagedChannel or None if not found
    """
    cursor = conn.execute(
        "SELECT * FROM managed_channels WHERE dispatcharr_channel_id = ?",
        (dispatcharr_channel_id,),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return ManagedChannel.from_row(dict(row))


def get_plugin_channel(conn: Connection, plugin_id: str, logical_key: str) -> ManagedChannel | None:
    """Look up only this plugin's active, stable logical identity."""
    row = conn.execute(
        """SELECT * FROM managed_channels
           WHERE plugin_id = ? AND plugin_logical_key = ? AND deleted_at IS NULL""",
        (plugin_id, logical_key),
    ).fetchone()
    return ManagedChannel.from_row(dict(row)) if row else None


def get_plugin_channels(conn: Connection, plugin_id: str) -> list[ManagedChannel]:
    """List every active channel owned by one plugin (Packet 8C diff scope).

    Core rows and other plugins' rows are structurally excluded: ownership is
    part of the WHERE clause, not a post-filter.
    """
    rows = conn.execute(
        """SELECT * FROM managed_channels
           WHERE plugin_id = ? AND deleted_at IS NULL
           ORDER BY id""",
        (plugin_id,),
    ).fetchall()
    return [ManagedChannel.from_row(dict(row)) for row in rows]


def get_active_tvg_id_owners(
    conn: Connection,
    tvg_ids: set[str],
    exclude_channel_ids: set[int] | frozenset[int] = frozenset(),
) -> dict[str, str]:
    """Map each active tvg_id to its owner (``"core"`` or the owning plugin id).

    Used by plan validation to reject XMLTV channel ids that would collide with
    a channel the plan does not own. Excluded ids (typically the plugin's own
    matched channels keeping their current id) never count as conflicts.
    """
    if not tvg_ids:
        return {}
    placeholders = ", ".join("?" for _ in tvg_ids)
    rows = conn.execute(
        f"""SELECT id, tvg_id, plugin_id FROM managed_channels
            WHERE deleted_at IS NULL AND tvg_id IN ({placeholders})""",
        tuple(sorted(tvg_ids)),
    ).fetchall()
    owners: dict[str, str] = {}
    for row in rows:
        if row["id"] in exclude_channel_ids:
            continue
        owners[row["tvg_id"]] = row["plugin_id"] if row["plugin_id"] else "core"
    return owners


def adopt_plugin_channel(
    conn: Connection,
    plugin_id: str,
    logical_key: str,
    adoption_key: str,
    channel_name: str,
    tvg_id: str,
    *,
    rename_dispatcharr: Callable[[ManagedChannel, str, str], bool] | None = None,
    plan_generation: int | None = None,
) -> ManagedChannel | None:
    """Rename one active plugin row in place, never a core/other plugin row.

    The host supplies a Dispatcharr rename operation. If the channel has an
    external ID, that operation must succeed *before* its local identity/name
    changes. The plan applier owns retry/compensation if the local UPDATE
    subsequently fails; this primitive cannot roll back the remote rename.
    """
    if not all((plugin_id, logical_key, adoption_key, channel_name, tvg_id)):
        raise ValueError("plugin adoption requires non-empty identities and channel details")
    if plan_generation is not None and plan_generation < 0:
        raise ValueError("plan generation must be non-negative")
    rows = conn.execute(
        """SELECT * FROM managed_channels
           WHERE plugin_id = ? AND plugin_adoption_key = ? AND deleted_at IS NULL
           LIMIT 2""",
        (plugin_id, adoption_key),
    ).fetchall()
    if len(rows) > 1:
        raise ValueError("ambiguous plugin adoption key")
    if not rows:
        return None
    channel = ManagedChannel.from_row(dict(rows[0]))
    existing = get_plugin_channel(conn, plugin_id, logical_key)
    if existing is not None and existing.id != channel.id:
        raise ValueError("plugin logical key already belongs to another channel")

    if channel.dispatcharr_channel_id is not None and (
        channel.channel_name != channel_name or channel.tvg_id != tvg_id
    ):
        if rename_dispatcharr is None or not rename_dispatcharr(channel, channel_name, tvg_id):
            raise RuntimeError("Dispatcharr rename failed; plugin identity was not changed")

    conn.execute(
        """UPDATE managed_channels SET plugin_logical_key = ?, channel_name = ?, tvg_id = ?,
                  plugin_plan_generation = COALESCE(?, plugin_plan_generation)
           WHERE id = ? AND plugin_id = ? AND deleted_at IS NULL""",
        (logical_key, channel_name, tvg_id, plan_generation, channel.id, plugin_id),
    )
    return get_managed_channel(conn, channel.id)


def get_managed_channels_for_group(
    conn: Connection,
    group_id: int,
    include_deleted: bool = False,
) -> list[ManagedChannel]:
    """Get managed channels related to a specific source group.

    Returns channels where either:
    - The channel was created by this group (event_epg_group_id = group_id), OR
    - The channel has active streams sourced from this group (source_group_id = group_id)
    - When including deleted channels, a deleted channel with historical streams from this group

    This allows each group to validate its own streams even on channels
    created by other groups (e.g., consolidated channels with cross-group streams).

    Args:
        conn: Database connection
        group_id: Source group ID to filter by
        include_deleted: Whether to include deleted channels

    Returns:
        List of ManagedChannel objects (deduplicated)
    """
    deleted_clause = "" if include_deleted else "AND mc.deleted_at IS NULL"
    membership_clause = (
        "(mcs.removed_at IS NULL OR mc.deleted_at IS NOT NULL)"
        if include_deleted
        else "mcs.removed_at IS NULL"
    )
    cursor = conn.execute(
        f"""SELECT DISTINCT mc.* FROM managed_channels mc
            LEFT JOIN managed_channel_streams mcs
                ON mc.id = mcs.managed_channel_id AND {membership_clause}
             WHERE (mc.event_epg_group_id = ? OR mcs.source_group_id = ?)
               {_core_owner_clause(conn, "mc.")}
            {deleted_clause}
            ORDER BY mc.channel_number""",
        (group_id, group_id),
    )
    return [ManagedChannel.from_row(dict(row)) for row in cursor.fetchall()]


def get_deleted_source_ids_with_active_streams(conn: Connection) -> list[int]:
    """Find deleted sources that still feed active core channels."""
    rows = conn.execute(
        f"""SELECT DISTINCT mcs.source_group_id
            FROM managed_channel_streams mcs
            JOIN managed_channels mc ON mc.id = mcs.managed_channel_id
            LEFT JOIN event_epg_groups g ON g.id = mcs.source_group_id
            WHERE mcs.removed_at IS NULL AND mc.deleted_at IS NULL
              AND mcs.source_group_id IS NOT NULL AND g.id IS NULL
              {_core_owner_clause(conn, "mc.")}
            ORDER BY mcs.source_group_id"""
    )
    return [row[0] for row in rows]


def get_channels_pending_deletion(conn: Connection) -> list[ManagedChannel]:
    """Get channels past their scheduled delete time.

    Uses Python datetime comparison to handle ISO format with timezone properly,
    since SQLite's datetime('now') returns different format than stored values.

    Args:
        conn: Database connection

    Returns:
        List of ManagedChannel objects ready for deletion
    """

    from dateutil import parser

    # Get all active channels with scheduled_delete_at
    cursor = conn.execute(
        f"""SELECT * FROM managed_channels
           WHERE scheduled_delete_at IS NOT NULL
               AND deleted_at IS NULL
               {_core_owner_clause(conn)}
            ORDER BY scheduled_delete_at""",
    )

    now = now_user()
    pending = []

    for row in cursor.fetchall():
        channel = ManagedChannel.from_row(dict(row))
        if channel.scheduled_delete_at:
            try:
                # Parse the stored delete time (ISO format with timezone)
                delete_time = parser.parse(str(channel.scheduled_delete_at))
                if now >= delete_time:
                    pending.append(channel)
            except (ValueError, TypeError):
                # If parsing fails, skip this channel
                pass

    return pending


def get_all_managed_channels(
    conn: Connection,
    include_deleted: bool = False,
    sport: str | None = None,
    league: str | None = None,
    core_only: bool = False,
) -> list[ManagedChannel]:
    """Get all managed channels, optionally filtered by sport/league.

    Args:
        conn: Database connection
        include_deleted: Whether to include deleted channels
        sport: Optional sport filter
        league: Optional league filter

    Returns:
        List of ManagedChannel objects
    """
    conditions = []
    params: list = []

    if not include_deleted:
        conditions.append("deleted_at IS NULL")
    if core_only and _core_owner_clause(conn):
        conditions.append("plugin_id IS NULL")
    if sport:
        conditions.append("sport = ?")
        params.append(sport)
    if league:
        conditions.append("league = ?")
        params.append(league)

    where = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    sql = f"SELECT * FROM managed_channels{where} ORDER BY sport, league, channel_number"
    cursor = conn.execute(sql, params)
    return [ManagedChannel.from_row(dict(row)) for row in cursor.fetchall()]


def count_active_managed_channels(conn: Connection) -> int:
    """Count managed channels that are not deleted."""
    return conn.execute(
        "SELECT COUNT(*) FROM managed_channels WHERE deleted_at IS NULL"
    ).fetchone()[0]


def update_managed_channel(conn: Connection, channel_id: int, data: dict) -> bool:
    """Update managed channel fields.

    Args:
        conn: Database connection
        channel_id: Channel ID to update
        data: Fields to update

    Returns:
        True if updated, False if not found
    """
    if not data:
        return False

    if {
        "plugin_id",
        "plugin_logical_key",
        "plugin_adoption_key",
        "plugin_plan_generation",
    } & data.keys():
        raise ValueError("plugin ownership can only change through the adoption repository")

    # Serialize JSON fields
    for key in ["channel_profile_ids"]:
        if key in data and isinstance(data[key], (list, dict)):
            data[key] = json.dumps(data[key])

    set_clause = ", ".join(f"{k} = ?" for k in data.keys())
    values = list(data.values()) + [channel_id]

    cursor = conn.execute(
        f"UPDATE managed_channels SET {set_clause} WHERE id = ?",
        values,
    )
    if cursor.rowcount > 0:
        logger.debug("[UPDATED] Managed channel id=%d fields=%s", channel_id, list(data.keys()))
        return True
    return False


def mark_channel_deleted(
    conn: Connection,
    channel_id: int,
    reason: str | None = None,
    *,
    expected_channel: ManagedChannel | None = None,
) -> bool:
    """Mark a channel as deleted (soft delete).

    Args:
        conn: Database connection
        channel_id: Channel ID
        reason: Delete reason
        expected_channel: If set, require an active row with this Dispatcharr mapping

    Returns:
        True if updated, False if not found
    """
    query = """UPDATE managed_channels
               SET deleted_at = datetime('now'), delete_reason = ?
               WHERE id = ?"""
    params = (reason, channel_id)
    if expected_channel is not None:
        # The remote operation happened outside the transaction. Only retire
        # the active row if it still refers to the mapping we deleted.
        query += " AND deleted_at IS NULL AND dispatcharr_channel_id IS ?"
        params += (expected_channel.dispatcharr_channel_id,)
    cursor = conn.execute(query, params)
    if cursor.rowcount > 0:
        conn.execute(
            """UPDATE managed_channel_streams
               SET removed_at = datetime('now'),
                   remove_reason = COALESCE(?, 'channel_deleted')
               WHERE managed_channel_id = ? AND removed_at IS NULL""",
            (reason, channel_id),
        )
        logger.info("[DELETED] Managed channel id=%d reason=%s", channel_id, reason)
        return True
    return False


def mark_all_channels_deleted(conn: Connection) -> tuple[int, int]:
    """Mark all active managed channels as deleted (soft delete).

    Used by channel reset operations.

    Args:
        conn: Database connection

    Returns:
        Tuple of (count_before, rows_updated)
    """
    cursor = conn.execute("SELECT COUNT(*) FROM managed_channels WHERE deleted_at IS NULL")
    count_before = cursor.fetchone()[0]

    cursor = conn.execute(
        """UPDATE managed_channels
           SET deleted_at = CURRENT_TIMESTAMP
           WHERE deleted_at IS NULL"""
    )
    rows_updated = cursor.rowcount
    conn.execute(
        """UPDATE managed_channel_streams
           SET removed_at = CURRENT_TIMESTAMP,
               remove_reason = COALESCE(remove_reason, 'channel_deleted')
           WHERE removed_at IS NULL
             AND managed_channel_id IN (
                 SELECT id FROM managed_channels WHERE deleted_at IS NOT NULL
             )"""
    )
    conn.commit()

    logger.info(
        "Reset: marked %d managed_channels as deleted (had %d active records before)",
        rows_updated,
        count_before,
    )
    return count_before, rows_updated


def find_existing_channel(
    conn: Connection,
    event_id: str,
    event_provider: str,
    exception_keyword: str | None = None,
    stream_id: int | None = None,
    mode: str = "consolidate",
    feed_team_id: str | None = None,
) -> ManagedChannel | None:
    """Find existing channel by event identity (event-scoped).

    Channel identity: (event_id, event_provider, exception_keyword,
    feed_team_id, primary_stream_id).
    Searches across ALL source groups — channels are owned by events, not groups.

    Args:
        conn: Database connection
        event_id: Event ID
        event_provider: Provider name
        exception_keyword: Exception keyword for separate consolidation
        stream_id: Stream ID (for 'separate' mode)
        mode: Duplicate handling mode (consolidate, separate, ignore)
        feed_team_id: Feed team ID for feed separation (HOME/AWAY channels)

    Returns:
        Existing ManagedChannel or None
    """
    if mode == "separate":
        # In separate mode, each stream gets its own channel
        if stream_id:
            cursor = conn.execute(
                f"""SELECT * FROM managed_channels
                   WHERE event_id = ?
                     AND event_provider = ?
                     AND primary_stream_id = ?
                       AND deleted_at IS NULL{_core_owner_clause(conn)}""",
                (event_id, event_provider, stream_id),
            )
            row = cursor.fetchone()
            if row:
                return ManagedChannel.from_row(dict(row))
        return None

    elif mode == "ignore":
        # In ignore mode, first stream wins - just check if any channel exists
        cursor = conn.execute(
            f"""SELECT * FROM managed_channels
               WHERE event_id = ?
                 AND event_provider = ?
                   AND deleted_at IS NULL{_core_owner_clause(conn)}
               LIMIT 1""",
            (event_id, event_provider),
        )
        row = cursor.fetchone()
        if row:
            return ManagedChannel.from_row(dict(row))
        return None

    else:  # consolidate (default)
        # In consolidate mode, look for channel with same keyword + feed_team
        # Build WHERE clause dynamically based on nullable fields
        conditions = [
            "event_id = ?",
            "event_provider = ?",
            "deleted_at IS NULL",
        ]
        if _core_owner_clause(conn):
            conditions.append("plugin_id IS NULL")
        params: list = [event_id, event_provider]

        if exception_keyword:
            conditions.append("exception_keyword = ?")
            params.append(exception_keyword)
        else:
            conditions.append("exception_keyword IS NULL")

        # feed_team_id column may not exist yet (migration v69)
        # Check before adding to avoid OperationalError
        has_feed_col = _has_column(conn, "managed_channels", "feed_team_id")
        if has_feed_col:
            if feed_team_id:
                conditions.append("feed_team_id = ?")
                params.append(feed_team_id)
            else:
                conditions.append("feed_team_id IS NULL")

        where = " AND ".join(conditions)
        cursor = conn.execute(
            f"SELECT * FROM managed_channels WHERE {where}",
            params,
        )
        row = cursor.fetchone()
        if row:
            return ManagedChannel.from_row(dict(row))
        return None


def find_any_channel_for_event(
    conn: Connection,
    event_id: str,
    event_provider: str,
    exclude_group_id: int | None = None,
    exception_keyword: str | None = None,
    any_keyword: bool = False,
) -> ManagedChannel | None:
    """Find any existing channel for an event across all source groups.

    Checks if a channel already exists for this event, regardless of which
    group supplied the initial stream. Used during stream processing to
    consolidate streams onto existing event channels.

    Args:
        conn: Database connection
        event_id: Event ID
        event_provider: Provider name
        exclude_group_id: Optional source group ID to exclude from search
        exception_keyword: If set, match channels with this keyword
        any_keyword: If True, match any channel regardless of keyword

    Returns:
        First matching ManagedChannel or None if not found
    """
    params: list = [event_id, event_provider]

    sql = f"""SELECT * FROM managed_channels
             WHERE event_id = ?
               AND event_provider = ?
                 AND deleted_at IS NULL
                 {_core_owner_clause(conn)}"""

    if exclude_group_id:
        sql += " AND event_epg_group_id != ?"
        params.append(exclude_group_id)

    # Keyword filtering
    if not any_keyword:
        if exception_keyword:
            sql += " AND exception_keyword = ?"
            params.append(exception_keyword)
        else:
            sql += " AND (exception_keyword IS NULL OR exception_keyword = '')"
    # any_keyword=True: no keyword filter, match any channel

    sql += " ORDER BY created_at ASC LIMIT 1"

    cursor = conn.execute(sql, params)
    row = cursor.fetchone()
    if row:
        return ManagedChannel.from_row(dict(row))
    return None


def get_feed_separated_event_ids(conn: Connection) -> set[str]:
    """Event ids (segment-aware) that currently have a feed-separated channel.

    Across every source group: channel identity is event-scoped, so a game's
    feed channels routinely belong to a different group than the one asking
    (#828, #929).
    """
    rows = conn.execute(
        f"""SELECT DISTINCT event_id FROM managed_channels
            WHERE deleted_at IS NULL AND feed_team_id IS NOT NULL{_core_owner_clause(conn)}"""
    ).fetchall()
    return {str(row["event_id"]) for row in rows}
