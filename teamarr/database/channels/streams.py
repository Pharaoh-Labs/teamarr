"""Stream management operations for managed channels.

CRUD operations for managed_channel_streams table.
"""

import json
import logging
import re
from collections.abc import Iterable
from sqlite3 import Connection

from teamarr.database.aliases import list_aliases
from teamarr.dispatcharr.factory import get_dispatcharr_client

from .types import ManagedChannelStream

logger = logging.getLogger(__name__)

# Within a priority band, streams order by the id of the source that attached
# them, then by attach time (#1109). It used to be attach time alone, which
# was the Sources page drag order in disguise — the one place outside Stream
# Ordering that could change which feed a channel listed first. The page's
# arrangement is cosmetic now; this key is fixed and documented. A NULL
# source (a hand-attached stream) sorts after every sourced one.
_STREAM_ORDER = "priority, source_group_id IS NULL, source_group_id, added_at"


def add_stream_to_channel(
    conn: Connection,
    managed_channel_id: int,
    dispatcharr_stream_id: int,
    stream_name: str | None = None,
    priority: int = 0,
    **kwargs,
) -> int:
    """Add a stream to a managed channel.

    Args:
        conn: Database connection
        managed_channel_id: Channel ID
        dispatcharr_stream_id: Stream ID in Dispatcharr
        stream_name: Stream display name
        priority: Stream priority (0 = primary)
        **kwargs: Additional fields

    Returns:
        ID of created stream record
    """
    columns = ["managed_channel_id", "dispatcharr_stream_id", "priority"]
    values: list = [managed_channel_id, dispatcharr_stream_id, priority]

    if stream_name:
        columns.append("stream_name")
        values.append(stream_name)

    allowed_fields = [
        "source_group_id",
        "source_group_type",
        "m3u_account_id",
        "m3u_account_name",
        "exception_keyword",
        "match_type",
        "match_method",  # how matched ('epg', 'fuzzy', …); drives the epg_match ordering rule
        "epg_program_title",  # matched programme title|sub_title; exception keywords (#829)
        "feed_team_id",  # resolved feed/matched team; drives team_feed rules (#489)
        "feed_side",  # 'home'/'away'; NULL = unknown. Drives home_feed/away_feed rules (#533)
        "dispatcharr_channel_group",  # DP channel group; drives dispatcharr_group rule (ybt.3)
        "dispatcharr_channel_group_id",  # Stable DP channel group id for profile overrides
        "dispatcharr_source_channel_id",  # DP channel read from; dispatcharr_channel rule (#971)
        "m3u_group_id",  # the stream's M3U group; exception keyword sources (#893)
        "m3u_group_name",
        "attach_at",  # time-windowed membership (183.5); None = full-life
        "detach_at",
    ]

    for field_name in allowed_fields:
        if field_name in kwargs and kwargs[field_name] is not None:
            columns.append(field_name)
            values.append(kwargs[field_name])

    placeholders = ", ".join(["?"] * len(values))
    column_str = ", ".join(columns)

    cursor = conn.execute(
        f"INSERT INTO managed_channel_streams ({column_str}) VALUES ({placeholders})",
        values,
    )
    stream_id = cursor.lastrowid
    assert stream_id is not None  # just-inserted row always has a rowid
    logger.debug(
        "[ATTACHED] Stream %d to channel %d priority=%d",
        dispatcharr_stream_id,
        managed_channel_id,
        priority,
    )
    return stream_id


def remove_stream_from_channel(
    conn: Connection,
    managed_channel_id: int,
    dispatcharr_stream_id: int,
    reason: str | None = None,
) -> bool:
    """Soft-remove a stream from a channel.

    Args:
        conn: Database connection
        managed_channel_id: Channel ID
        dispatcharr_stream_id: Stream ID
        reason: Removal reason

    Returns:
        True if removed, False if not found
    """
    cursor = conn.execute(
        """UPDATE managed_channel_streams
           SET removed_at = datetime('now'),
               remove_reason = ?
           WHERE managed_channel_id = ?
             AND dispatcharr_stream_id = ?
             AND removed_at IS NULL""",
        (reason, managed_channel_id, dispatcharr_stream_id),
    )
    if cursor.rowcount > 0:
        logger.debug(
            "[DETACHED] Stream %d from channel %d reason=%s",
            dispatcharr_stream_id,
            managed_channel_id,
            reason,
        )
        return True
    return False


def get_channel_streams(
    conn: Connection,
    managed_channel_id: int,
    include_removed: bool = False,
) -> list[ManagedChannelStream]:
    """Get all streams for a channel.

    Args:
        conn: Database connection
        managed_channel_id: Channel ID
        include_removed: Whether to include removed streams

    Returns:
        List of ManagedChannelStream objects (ordered by priority)
    """
    if include_removed:
        cursor = conn.execute(
            f"""SELECT * FROM managed_channel_streams
               WHERE managed_channel_id = ?
               ORDER BY {_STREAM_ORDER}""",
            (managed_channel_id,),
        )
    else:
        cursor = conn.execute(
            f"""SELECT * FROM managed_channel_streams
               WHERE managed_channel_id = ? AND removed_at IS NULL
               ORDER BY {_STREAM_ORDER}""",
            (managed_channel_id,),
        )
    return [ManagedChannelStream.from_row(dict(row)) for row in cursor.fetchall()]


def stream_exists_on_channel(
    conn: Connection,
    managed_channel_id: int,
    dispatcharr_stream_id: int,
) -> bool:
    """Check if stream is attached to channel.

    Args:
        conn: Database connection
        managed_channel_id: Channel ID
        dispatcharr_stream_id: Stream ID

    Returns:
        True if stream exists on channel
    """
    cursor = conn.execute(
        """SELECT 1 FROM managed_channel_streams
           WHERE managed_channel_id = ?
             AND dispatcharr_stream_id = ?
             AND removed_at IS NULL""",
        (managed_channel_id, dispatcharr_stream_id),
    )
    return cursor.fetchone() is not None


# A stream the user took off one channel (#1173). The soft-removed row IS the
# exclusion: every path that would put the stream back on that channel asks
# stream_removed_by_user first, and the row goes when the channel does, so the
# exclusion never outlives the channel it was made on.
USER_REMOVED_REASON = "user_removed"


def stream_removed_by_user(
    conn: Connection,
    managed_channel_id: int,
    dispatcharr_stream_id: int,
) -> bool:
    """Whether the user removed this stream from this channel (#1173)."""
    cursor = conn.execute(
        """SELECT 1 FROM managed_channel_streams
           WHERE managed_channel_id = ?
             AND dispatcharr_stream_id = ?
             AND removed_at IS NOT NULL
             AND remove_reason = ?
           LIMIT 1""",
        (managed_channel_id, dispatcharr_stream_id, USER_REMOVED_REASON),
    )
    return cursor.fetchone() is not None


def get_user_removed_streams(
    conn: Connection,
    managed_channel_id: int,
) -> list[ManagedChannelStream]:
    """The streams the user removed from a channel, newest removal first (#1173).

    One entry per stream id.
    """
    cursor = conn.execute(
        """SELECT * FROM managed_channel_streams
           WHERE managed_channel_id = ?
             AND removed_at IS NOT NULL
             AND remove_reason = ?
           ORDER BY removed_at DESC, id DESC""",
        (managed_channel_id, USER_REMOVED_REASON),
    )
    seen: set[int] = set()
    streams = []
    for row in cursor.fetchall():
        stream = ManagedChannelStream.from_row(dict(row))
        if stream.dispatcharr_stream_id in seen:
            continue
        seen.add(stream.dispatcharr_stream_id)
        streams.append(stream)
    return streams


def get_user_removed_stream_ids(
    conn: Connection,
    managed_channel_ids: list[int],
) -> dict[int, set[int]]:
    """channel id -> stream ids the user removed from it (#1173). One query."""
    removed: dict[int, set[int]] = {}
    chunk = 500
    for start in range(0, len(managed_channel_ids), chunk):
        ids = managed_channel_ids[start : start + chunk]
        placeholders = ", ".join("?" * len(ids))
        cursor = conn.execute(
            f"""SELECT managed_channel_id, dispatcharr_stream_id
                FROM managed_channel_streams
                WHERE managed_channel_id IN ({placeholders})
                  AND removed_at IS NOT NULL
                  AND remove_reason = ?""",
            (*ids, USER_REMOVED_REASON),
        )
        for row in cursor.fetchall():
            removed.setdefault(row[0], set()).add(row[1])
    return removed


def restore_user_removed_stream(
    conn: Connection,
    managed_channel_id: int,
    dispatcharr_stream_id: int,
) -> bool:
    """Undo a user's removal: the stream is a member of the channel again (#1173).

    Only the newest removed row comes back, so a stream never returns as two
    members.
    """
    row = conn.execute(
        """SELECT id FROM managed_channel_streams
           WHERE managed_channel_id = ?
             AND dispatcharr_stream_id = ?
             AND removed_at IS NOT NULL
             AND remove_reason = ?
           ORDER BY removed_at DESC, id DESC
           LIMIT 1""",
        (managed_channel_id, dispatcharr_stream_id, USER_REMOVED_REASON),
    ).fetchone()
    if row is None:
        return False
    # Every marker for the pair is cleared; only the newest row is revived,
    # and only when the stream is not already a member.
    conn.execute(
        """UPDATE managed_channel_streams
           SET remove_reason = NULL
           WHERE managed_channel_id = ?
             AND dispatcharr_stream_id = ?
             AND removed_at IS NOT NULL
             AND remove_reason = ?""",
        (managed_channel_id, dispatcharr_stream_id, USER_REMOVED_REASON),
    )
    if not stream_exists_on_channel(conn, managed_channel_id, dispatcharr_stream_id):
        conn.execute(
            "UPDATE managed_channel_streams SET removed_at = NULL WHERE id = ?",
            (row[0],),
        )
    logger.debug(
        "[RESTORED] Stream %d on channel %d (user undo)",
        dispatcharr_stream_id,
        managed_channel_id,
    )
    return True


def compute_stream_priority_from_rules(
    conn: Connection,
    stream_name: str | None = None,
    m3u_account_name: str | None = None,
    source_group_id: int | None = None,
    match_type: str = "event",
    match_method: str | None = None,
    dispatcharr_channel_group: str | None = None,
    feed_team_id: str | None = None,
    feed_side: str | None = None,
    sport: str | None = None,
    league: str | None = None,
    dispatcharr_source_channel_id: int | None = None,
    season_type: str | None = None,
    has_local_broadcast: bool | None = None,
    *,
    ordering_cache: dict | None = None,
) -> int:
    """Compute priority for a stream based on ordering rules.

    If rules are defined, computes priority based on first matching rule.
    If no rules or no match, returns 999 (sort to end).

    Callers should pass every field they have (#379): rule types match on
    match_type (stream_type rules), match_method (epg_match rules),
    dispatcharr_channel_group (dispatcharr_group rules), feed_team_id
    (team_feed/not_team_feed rules, #489), and feed_side (home_feed/away_feed
    rules, #533), dispatcharr_source_channel_id (dispatcharr_channel rules,
    #971) — omitting them makes those rules silently non-matching at
    attach time, so the order pushed to Dispatcharr is wrong until the
    end-of-generation reorder pass corrects it.

    Args:
        conn: Database connection
        stream_name: Stream display name (for regex matching)
        m3u_account_name: M3U account name (for m3u type matching)
        source_group_id: Source group ID (for group type matching)
        match_type: 'event' or 'team' (for stream_type rules)
        match_method: 'epg', 'fuzzy', etc. (for epg_match rules)
        dispatcharr_channel_group: DP channel group name (for dispatcharr_group rules)
        feed_team_id: Resolved feed/matched team id (for team_feed rules)
        feed_side: 'home'/'away', or None = unknown (for home_feed/away_feed
            rules). Unknown matches neither rule — never coerced to a side.
        dispatcharr_source_channel_id: DP channel a channel-source stream was
            read from (for dispatcharr_channel rules)
        season_type / has_local_broadcast: The channel's game, for rules with
            an "Only when" condition (#539); None = unknown, condition unmet

    Returns:
        Computed priority (lower = higher priority)
    """
    from teamarr.database.channels.types import ManagedChannelStream
    from teamarr.services.stream_ordering import GameContext, get_stream_ordering_service

    ordering_service = get_stream_ordering_service(
        conn,
        sport,
        league,
        context=GameContext(season_type=season_type, has_local_broadcast=has_local_broadcast),
        cache=ordering_cache,
    )
    if not ordering_service.rules:
        # No rules - use sequential ordering (will be assigned by get_next_stream_priority)
        return None  # type: ignore

    # Create a temporary stream object for matching
    temp_stream = ManagedChannelStream(
        id=0,
        managed_channel_id=0,
        dispatcharr_stream_id=0,
        stream_name=stream_name,
        m3u_account_name=m3u_account_name,
        source_group_id=source_group_id,
        match_type=match_type,
        match_method=match_method,
        dispatcharr_channel_group=dispatcharr_channel_group,
        dispatcharr_source_channel_id=dispatcharr_source_channel_id,
        feed_team_id=feed_team_id,
        feed_side=feed_side,
    )

    return ordering_service.compute_priority(temp_stream)


def get_next_stream_priority(conn: Connection, managed_channel_id: int) -> int:
    """Get the next available stream priority for a channel.

    Args:
        conn: Database connection
        managed_channel_id: Channel ID

    Returns:
        Next priority number (max + 1, or 0 if no streams)
    """
    cursor = conn.execute(
        """SELECT COALESCE(MAX(priority), -1) + 1 FROM managed_channel_streams
           WHERE managed_channel_id = ? AND removed_at IS NULL""",
        (managed_channel_id,),
    )
    return cursor.fetchone()[0]


def update_stream_name(
    conn: Connection,
    managed_channel_id: int,
    dispatcharr_stream_id: int,
    new_name: str,
) -> bool:
    """Update the stored stream name for an active stream record.

    Used when a stream's name changes but it's still matched to the same event
    (e.g., provider renamed the stream). Keeps the stream record in sync.

    Args:
        conn: Database connection
        managed_channel_id: Channel that owns the stream
        dispatcharr_stream_id: Stream ID in Dispatcharr
        new_name: New stream name to store

    Returns:
        True if updated, False if not found
    """
    cursor = conn.execute(
        """UPDATE managed_channel_streams
           SET stream_name = ?
           WHERE managed_channel_id = ? AND dispatcharr_stream_id = ? AND removed_at IS NULL""",
        (new_name, managed_channel_id, dispatcharr_stream_id),
    )
    if cursor.rowcount > 0:
        logger.debug(
            "Updated stream name for channel=%d stream=%d: %s",
            managed_channel_id,
            dispatcharr_stream_id,
            new_name,
        )
    return cursor.rowcount > 0


def update_stream_channel_source_group(
    conn: Connection,
    managed_channel_id: int,
    dispatcharr_stream_id: int,
    dispatcharr_channel_group_id: int,
    dispatcharr_source_channel_id: int | None = None,
) -> bool:
    """Backfill channel-source group metadata for an active stream.

    Only channel-source candidates supply this immutable Dispatcharr group id;
    ordinary M3U/name-matched streams must remain NULL. The source channel id
    (#971) rides along so streams attached before the column existed gain it;
    a missing one never clears a stored value.
    """
    cursor = conn.execute(
        """UPDATE managed_channel_streams
           SET dispatcharr_channel_group_id = ?,
               dispatcharr_source_channel_id = COALESCE(?, dispatcharr_source_channel_id)
           WHERE managed_channel_id = ? AND dispatcharr_stream_id = ? AND removed_at IS NULL""",
        (
            dispatcharr_channel_group_id,
            dispatcharr_source_channel_id,
            managed_channel_id,
            dispatcharr_stream_id,
        ),
    )
    return cursor.rowcount > 0


def update_stream_account_name(
    conn: Connection,
    managed_channel_id: int,
    dispatcharr_stream_id: int,
    account_name: str,
    account_id: int | None = None,
) -> bool:
    """Refresh the stored M3U account name (and optionally id) for an active stream.

    Self-heal for #297: rows attached before per-stream account resolution carry
    the group's single configured account name, mislabeling multi-login streams.
    Called each generation for already-attached streams; the WHERE guard makes it
    a no-op when the stored values already match.

    Returns:
        True if a row was updated (values actually changed), False otherwise
    """
    cursor = conn.execute(
        """UPDATE managed_channel_streams
           SET m3u_account_name = ?,
               m3u_account_id = COALESCE(?, m3u_account_id)
           WHERE managed_channel_id = ? AND dispatcharr_stream_id = ?
             AND removed_at IS NULL
             AND (m3u_account_name IS NOT ?
                  OR (? IS NOT NULL AND m3u_account_id IS NOT ?))""",
        (
            account_name,
            account_id,
            managed_channel_id,
            dispatcharr_stream_id,
            account_name,
            account_id,
            account_id,
        ),
    )
    if cursor.rowcount > 0:
        logger.debug(
            "Updated M3U account for channel=%d stream=%d: %s",
            managed_channel_id,
            dispatcharr_stream_id,
            account_name,
        )
    return cursor.rowcount > 0


def update_stream_feed_team(
    conn: Connection,
    managed_channel_id: int,
    dispatcharr_stream_id: int,
    feed_team_id: str,
) -> bool:
    """Backfill/refresh the resolved feed team of an attached stream (#489).

    Rows attached before the feed_team_id column existed carry NULL; called
    each generation for already-attached streams so team_feed/not_team_feed
    ordering rules see the resolved team without waiting for re-attach.
    Guarded on a resolved value — never nulls on a transient resolution miss.

    Returns:
        True if a row was updated (value actually changed), False otherwise
    """
    cursor = conn.execute(
        """UPDATE managed_channel_streams
           SET feed_team_id = ?
           WHERE managed_channel_id = ? AND dispatcharr_stream_id = ?
             AND removed_at IS NULL
             AND feed_team_id IS NOT ?""",
        (
            feed_team_id,
            managed_channel_id,
            dispatcharr_stream_id,
            feed_team_id,
        ),
    )
    if cursor.rowcount > 0:
        logger.debug(
            "[FEED] Stream %d on channel %d feed_team_id -> %s",
            dispatcharr_stream_id,
            managed_channel_id,
            feed_team_id,
        )
    return cursor.rowcount > 0


def update_stream_feed_side(
    conn: Connection,
    managed_channel_id: int,
    dispatcharr_stream_id: int,
    feed_side: str,
) -> bool:
    """Backfill/refresh the resolved feed side of an attached stream (#533).

    Rows attached before the feed_side column existed carry NULL (unknown);
    called each generation for already-attached streams so home_feed/away_feed
    ordering rules see the resolved side without waiting for re-attach.

    Guarded on a resolved value — the caller must not pass None. An unknown
    side is left as NULL rather than written, so a transient resolution miss
    can never overwrite a good row, and NULL keeps meaning "we don't know"
    instead of being confused with a negative answer.

    Returns:
        True if a row was updated (value actually changed), False otherwise
    """
    cursor = conn.execute(
        """UPDATE managed_channel_streams
           SET feed_side = ?
           WHERE managed_channel_id = ? AND dispatcharr_stream_id = ?
             AND removed_at IS NULL
             AND feed_side IS NOT ?""",
        (
            feed_side,
            managed_channel_id,
            dispatcharr_stream_id,
            feed_side,
        ),
    )
    if cursor.rowcount > 0:
        logger.debug(
            "[FEED] Stream %d on channel %d feed_side -> %s",
            dispatcharr_stream_id,
            managed_channel_id,
            feed_side,
        )
    return cursor.rowcount > 0


def update_stream_priority(
    conn: Connection,
    stream_db_id: int,
    new_priority: int,
) -> bool:
    """Update the priority of a stream.

    Args:
        conn: Database connection
        stream_db_id: Stream record ID in managed_channel_streams
        new_priority: New priority value

    Returns:
        True if updated, False if not found
    """
    cursor = conn.execute(
        """UPDATE managed_channel_streams
           SET priority = ?
           WHERE id = ?""",
        (new_priority, stream_db_id),
    )
    return cursor.rowcount > 0


def update_stream_window(
    conn: Connection,
    managed_channel_id: int,
    dispatcharr_stream_id: int,
    attach_at: str | None,
    detach_at: str | None,
) -> bool:
    """Refresh the time-window (attach_at/detach_at) of an attached stream.

    Used by epic teamarr-183.5 (bead teamarr-095): the window is recomputed
    every generation run from the fresh EPG program slot + current buffers, so a
    change to epg_stream_pre/post_buffer_minutes takes effect on already-attached
    streams instead of only at first attach. Targets the active (not removed) row.

    Returns True if a row was updated (i.e. the values actually changed), False
    otherwise.
    """
    cursor = conn.execute(
        """UPDATE managed_channel_streams
           SET attach_at = ?, detach_at = ?
           WHERE managed_channel_id = ?
             AND dispatcharr_stream_id = ?
             AND removed_at IS NULL
             AND (attach_at IS NOT ? OR detach_at IS NOT ?)""",
        (
            attach_at,
            detach_at,
            managed_channel_id,
            dispatcharr_stream_id,
            attach_at,
            detach_at,
        ),
    )
    if cursor.rowcount > 0:
        logger.debug(
            "[WINDOW] Stream %d on channel %d window -> attach=%s detach=%s",
            dispatcharr_stream_id,
            managed_channel_id,
            attach_at,
            detach_at,
        )
        return True
    return False


def update_stream_program_title(
    conn: Connection,
    managed_channel_id: int,
    dispatcharr_stream_id: int,
    epg_program_title: str,
) -> bool:
    """Refresh the matched EPG programme text of an attached stream (#829).

    Keyword enforcement re-checks exception keywords from the stored row, so
    the programme text must follow the guide: a stream attached before the
    column existed, or whose best programme for the event changed, would
    otherwise be judged on stale text. Targets the active row; returns True
    when the value actually changed.
    """
    cursor = conn.execute(
        """UPDATE managed_channel_streams
           SET epg_program_title = ?
           WHERE managed_channel_id = ?
             AND dispatcharr_stream_id = ?
             AND removed_at IS NULL
             AND epg_program_title IS NOT ?""",
        (epg_program_title, managed_channel_id, dispatcharr_stream_id, epg_program_title),
    )
    return cursor.rowcount > 0


def update_stream_m3u_group(
    conn: Connection,
    managed_channel_id: int,
    dispatcharr_stream_id: int,
    m3u_group_id: int,
    m3u_group_name: str | None,
) -> bool:
    """Backfill/refresh the M3U group of an attached stream (#893).

    Keyword enforcement re-checks exception keywords from the stored row, so a
    keyword that matches on M3U group needs the group there. Rows attached
    before the columns existed carry NULL until the next generation that sees
    the stream. A NULL name (the groups list failed to load) keeps the stored
    name while the id is unchanged. Targets the active row; returns True when
    a value changed.
    """
    cursor = conn.execute(
        """UPDATE managed_channel_streams
           SET m3u_group_name = CASE
                   WHEN :name IS NULL AND m3u_group_id IS :id THEN m3u_group_name
                   ELSE :name
               END,
               m3u_group_id = :id
           WHERE managed_channel_id = :channel_id
             AND dispatcharr_stream_id = :stream_id
             AND removed_at IS NULL
             AND (m3u_group_id IS NOT :id
                  OR (:name IS NOT NULL AND m3u_group_name IS NOT :name))""",
        {
            "id": m3u_group_id,
            "name": m3u_group_name,
            "channel_id": managed_channel_id,
            "stream_id": dispatcharr_stream_id,
        },
    )
    return cursor.rowcount > 0


def get_stored_m3u_group_names(conn: Connection) -> dict[int, str]:
    """M3U group id -> name as stored on active stream rows (#893).

    Stands in for Dispatcharr's groups list when that request fails, and
    names rows attached while it was failing. Later rows win.
    """
    rows = conn.execute(
        """SELECT m3u_group_id, m3u_group_name FROM managed_channel_streams
           WHERE removed_at IS NULL
             AND m3u_group_id IS NOT NULL
             AND m3u_group_name IS NOT NULL
           ORDER BY id"""
    ).fetchall()
    return {row["m3u_group_id"]: row["m3u_group_name"] for row in rows}


def reorder_channel_streams(
    conn: Connection,
    managed_channel_id: int,
) -> int:
    """Reorder streams on a channel based on stream ordering rules.

    Fetches stream ordering rules from settings and recomputes priority
    for all active streams on the channel.

    Args:
        conn: Database connection
        managed_channel_id: Channel ID

    Returns:
        Number of streams reordered
    """
    from teamarr.services.stream_ordering import GameContext, get_stream_ordering_service

    # Get current streams
    streams = get_channel_streams(conn, managed_channel_id)
    if not streams:
        return 0

    channel = conn.execute(
        "SELECT * FROM managed_channels WHERE id = ?", (managed_channel_id,)
    ).fetchone()
    ordering_service = get_stream_ordering_service(
        conn,
        channel["sport"] if channel else None,
        channel["league"] if channel else None,
        context=GameContext.from_channel(channel),
    )
    if not ordering_service.rules:
        # No rules defined - skip reordering
        return 0

    # Compute priorities and update
    updated_count = 0
    for stream in streams:
        new_priority = ordering_service.compute_priority(stream)
        if stream.priority != new_priority:
            update_stream_priority(conn, stream.id, new_priority)
            updated_count += 1
            logger.debug(
                "[REORDER] Stream %d priority %d -> %d",
                stream.dispatcharr_stream_id,
                stream.priority,
                new_priority,
            )

    if updated_count > 0:
        logger.info(
            "[REORDER] Reordered %d/%d streams on channel %d",
            updated_count,
            len(streams),
            managed_channel_id,
        )

    return updated_count


# Dispatcharr's by-ids endpoint is requested with page_size=1000, so a longer id
# list would be silently truncated at the page boundary — every stream past the
# first thousand would keep whatever stats it already had, which reads as "the
# refresh ran" rather than as an error. Chunk to match.
STATS_BATCH_SIZE = 1000


def get_active_dispatcharr_stream_ids(conn: Connection) -> list[int]:
    """Distinct Dispatcharr stream ids attached to channels Teamarr still owns.

    The population an ordering pass is about to score: streams still on a
    channel (``removed_at IS NULL``) whose channel has not been soft-deleted.
    Distinct because one stream is routinely attached to several event channels
    and only needs fetching once.
    """
    cursor = conn.execute(
        """SELECT DISTINCT s.dispatcharr_stream_id
           FROM managed_channels mc
           CROSS JOIN managed_channel_streams s ON s.managed_channel_id = mc.id
           WHERE s.removed_at IS NULL
             AND mc.deleted_at IS NULL
             AND s.dispatcharr_stream_id IS NOT NULL"""
    )
    return [row[0] for row in cursor.fetchall()]


def refresh_stream_stats_bulk(conn: Connection, stream_ids: list[int]) -> int:
    """Fetch and cache stream_stats for many Dispatcharr streams in one pass.

    Pulls from Dispatcharr's ``/api/channels/streams/by-ids/`` endpoint in
    chunks of ``STATS_BATCH_SIZE`` and writes the ``stream_stats`` /
    ``stream_stats_updated_at`` columns. Streams Dispatcharr has not probed
    return ``stream_stats=null`` and are left unchanged rather than blanked —
    absent stats and stats that read zero mean different things to a
    ``stats_metric`` rule, and only one of them is true.

    The write is keyed on ``dispatcharr_stream_id`` alone, not on a channel: a
    stream sitting on six event channels is fetched once and lands on all six
    rows. That is the whole reason this exists next to the per-channel call —
    ordering a full catalogue through the single-channel path costs one HTTP
    round trip per channel, which is why the ordering pass never made it.

    Args:
        conn: Database connection
        stream_ids: Dispatcharr stream ids to refresh

    Returns:
        Number of distinct streams whose stats were written
    """
    ids = sorted({int(sid) for sid in stream_ids if sid is not None})
    if not ids:
        return 0

    client = get_dispatcharr_client()
    if client is None:
        return 0

    updated = 0
    for start in range(0, len(ids), STATS_BATCH_SIZE):
        chunk = ids[start : start + STATS_BATCH_SIZE]
        stats_list = client.get_stream_stats_by_ids(chunk)
        if not stats_list:
            continue
        for entry in stats_list:
            sid = entry.get("id")
            raw_stats = entry.get("stream_stats")
            updated_at = entry.get("stream_stats_updated_at")
            if sid is None or raw_stats is None:
                continue
            stats_json = json.dumps(raw_stats) if isinstance(raw_stats, dict) else raw_stats
            result = conn.execute(
                """UPDATE managed_channel_streams
                   SET stream_stats = ?, stream_stats_updated_at = ?
                   WHERE dispatcharr_stream_id = ? AND removed_at IS NULL""",
                (stats_json, updated_at, sid),
            )
            if result.rowcount > 0:
                updated += 1

    if updated:
        logger.debug(
            "[STREAM STATS] Updated stats for %d/%d stream(s) in %d batch(es)",
            updated,
            len(ids),
            (len(ids) + STATS_BATCH_SIZE - 1) // STATS_BATCH_SIZE,
        )
    return updated


def fetch_stream_stats_by_ids(stream_ids: list[int], db_factory=None) -> dict[int, dict]:
    """Live ``stream_stats`` for Dispatcharr stream ids, keyed by stream id.

    Read-only counterpart of :func:`refresh_stream_stats_bulk` for streams that
    have no ``managed_channel_streams`` row to cache on — managed team channel
    streams live in their own table (#890). Chunked like the bulk refresh.
    Streams Dispatcharr has not probed are omitted, so a ``stats_metric`` rule
    sees them as absent rather than zero. Makes network calls — keep it out of
    per-channel DB loops (#735).
    """
    ids = sorted({int(sid) for sid in stream_ids if sid is not None})
    if not ids:
        return {}
    client = get_dispatcharr_client(db_factory)
    if client is None:
        return {}
    stats: dict[int, dict] = {}
    for start in range(0, len(ids), STATS_BATCH_SIZE):
        for entry in client.get_stream_stats_by_ids(ids[start : start + STATS_BATCH_SIZE]) or ():
            sid = entry.get("id")
            raw = entry.get("stream_stats")
            if sid is None or raw is None:
                continue
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    continue
            if isinstance(raw, dict):
                stats[int(sid)] = raw
    return stats


def refresh_stream_stats(conn: Connection, managed_channel_id: int) -> int:
    """Fetch and cache stream_stats from Dispatcharr for a managed channel's active streams.

    Thin wrapper over :func:`refresh_stream_stats_bulk` scoped to one channel's
    streams. Those streams may also be attached elsewhere, so the refresh can
    touch rows on other channels too — that is a strictly fresher cache for the
    same single fetch, never a stale one.

    Args:
        conn: Database connection
        managed_channel_id: Managed channel whose streams should be refreshed

    Returns:
        Number of streams whose stats were updated
    """

    cursor = conn.execute(
        """SELECT dispatcharr_stream_id FROM managed_channel_streams
           WHERE managed_channel_id = ? AND removed_at IS NULL""",
        (managed_channel_id,),
    )
    stream_ids = [row[0] for row in cursor.fetchall()]
    if not stream_ids:
        return 0

    return refresh_stream_stats_bulk(conn, stream_ids)


def get_stream_match_details(
    conn: Connection, pairs: list[tuple[int, int]]
) -> dict[tuple[int, int], dict]:
    """Fetch cached match details for (source_group_id, stream_id) pairs.

    Reads stream_match_cache to explain how a stream matched its event: the
    matched event name/league, the finer match method, and any user correction.
    Returns the most recent entry per pair. Pairs with no cache row (e.g. EPG or
    dedicated/exact matches, which don't use the fingerprint cache) are absent.

    Each value dict has: event_name, league, match_method, user_corrected,
    corrected_at, created_at, aliases (list of {alias, team} for alias matches),
    patterns (list of {token, team} for pattern matches).
    """
    if not pairs:
        return {}

    group_ids = {g for g, _ in pairs}
    stream_ids = {s for _, s in pairs}
    gp = ",".join("?" * len(group_ids))
    sp = ",".join("?" * len(stream_ids))
    rows = conn.execute(
        f"""SELECT group_id, stream_id, stream_name, event_id, league,
                   cached_event_data, match_method, user_corrected, corrected_at,
                   created_at
            FROM stream_match_cache
            WHERE group_id IN ({gp}) AND stream_id IN ({sp})
            ORDER BY updated_at ASC""",
        [*group_ids, *stream_ids],
    ).fetchall()

    wanted = set(pairs)
    aliases_by_league: dict[str, list] = {}  # memoize per league within this call
    out: dict[tuple[int, int], dict] = {}
    for r in rows:
        key = (r["group_id"], r["stream_id"])
        if key not in wanted or r["event_id"] == "__FAILED__":
            continue
        data = {}
        event_name = None
        if r["cached_event_data"]:
            try:
                data = json.loads(r["cached_event_data"])
                event_name = data.get("name") or data.get("short_name")
            except (ValueError, AttributeError):
                data = {}
        # Newer rows overwrite older ones (rows are ordered oldest-first).
        out[key] = {
            "event_name": event_name,
            "league": r["league"],
            "match_method": r["match_method"],
            "user_corrected": bool(r["user_corrected"]),
            "corrected_at": r["corrected_at"],
            "created_at": r["created_at"],
            "aliases": _reconstruct_aliases(conn, r, data, aliases_by_league),
            "patterns": _reconstruct_patterns(r, data),
        }
    return out


def _reconstruct_aliases(
    conn: Connection, row, event_data: dict, cache: dict[str, list]
) -> list[dict]:
    """Find which user-defined alias(es) produced an alias match, for display.

    Returns [{alias, team}] for aliases whose text appears in the cached stream
    name and whose team is one of the matched event's teams. Non-alias matches
    return []. Best-effort (substring match), purely informational.
    """
    if row["match_method"] != "alias" or not event_data:
        return []

    home = event_data.get("home_team") or {}
    away = event_data.get("away_team") or {}
    team_ids = {str(home.get("id")), str(away.get("id"))} - {"None"}
    if not team_ids:
        return []
    league = (row["league"] or "").lower()
    if league not in cache:
        cache[league] = list_aliases(conn, league=league)
    name_lower = (row["stream_name"] or "").lower()
    return [
        {"alias": a.alias, "team": a.team_name}
        for a in cache[league]
        if str(a.team_id) in team_ids and a.alias.lower() in name_lower
    ]


def _reconstruct_patterns(row, event_data: dict) -> list[dict]:
    """Find which team-name form produced a pattern match, for display.

    Returns [{token, team}] for the matched event's teams whose name / short
    name / abbreviation appears in the cached stream name. Non-pattern matches
    return []. Best-effort and purely informational: the longest (most specific)
    form is preferred, and abbreviations match only on a word boundary to avoid
    short-token false positives.
    """
    if row["match_method"] != "pattern" or not event_data:
        return []
    name_lower = (row["stream_name"] or "").lower()
    if not name_lower:
        return []

    out: list[dict] = []
    for side in ("home_team", "away_team"):
        team = event_data.get(side) or {}
        team_name = team.get("name")
        if not team_name:
            continue
        token = None
        for cand in (team.get("name"), team.get("short_name")):
            if cand and cand.lower() in name_lower:
                token = cand
                break
        if not token:
            abbr = team.get("abbreviation")
            if abbr and re.search(rf"\b{re.escape(abbr.lower())}\b", name_lower):
                token = abbr
        if token:
            out.append({"token": token, "team": team_name})
    return out


def clear_stream_stats(conn: Connection, group_id: int | None = None) -> int:
    """Null cached stream stats so they're freshly pulled from Dispatcharr next run.

    Called when a group's match cache is cleared. With ``group_id`` set, scopes to
    streams sourced from that event group (managed_channel_streams.source_group_id);
    with ``group_id=None``, clears every active stream (the clear-all path). The
    "already null" guard keeps the returned count to rows that actually changed.

    Args:
        conn: Database connection
        group_id: Event group ID to scope to, or None to clear all active streams

    Returns:
        Number of stream rows whose stats were cleared
    """
    where = (
        "removed_at IS NULL AND (stream_stats IS NOT NULL OR stream_stats_updated_at IS NOT NULL)"
    )
    params: tuple = ()
    if group_id is not None:
        where = "source_group_id = ? AND " + where
        params = (group_id,)
    cursor = conn.execute(
        f"UPDATE managed_channel_streams "
        f"SET stream_stats = NULL, stream_stats_updated_at = NULL WHERE {where}",
        params,
    )
    return cursor.rowcount


# Every scan of "the streams on live channels" starts from the channels
# (#1321 sweep). Deleted channels keep their stream rows, with removed_at still
# NULL, so the rows of live channels are a sliver of the table: on a real
# install 84 of 97,910. Joined the other way round SQLite walked all of them
# and probed the channel for each (45 ms a scan, several scans a run, growing
# with every channel ever made); CROSS JOIN pins the order to channels first
# (0.1 ms). The two ordered scans return the same rows in the same order; the
# DISTINCT id list has no ORDER BY and is consumed as a set.
_LIVE_CHANNEL_STREAMS = (
    "CROSS JOIN managed_channel_streams ON managed_channel_streams.managed_channel_id = mc.id"
)


def get_all_channel_streams(
    conn: Connection,
    channel_ids: list[int] | None = None,
) -> dict[int, list[ManagedChannelStream]]:
    """Every active stream on every managed channel, grouped by channel id.

    The bulk form of :func:`get_channel_streams` (#735). Callers that walk all
    managed channels — stream ordering, the post-run audit — were issuing one
    query per channel; on an install with several hundred channels that is a
    few thousand round trips through SQLite for data one scan already has.

    Channels with no active streams are simply absent, matching what the
    per-channel call returns for them (an empty list).

    Returns:
        ``{managed_channel_id: [ManagedChannelStream, ...]}`` in priority order.
    """
    if channel_ids == []:
        return {}
    if channel_ids is not None:
        placeholders = ", ".join("?" for _ in channel_ids)
        cursor = conn.execute(
            f"""SELECT * FROM managed_channel_streams
               WHERE removed_at IS NULL AND managed_channel_id IN ({placeholders})
               ORDER BY managed_channel_id, {_STREAM_ORDER}""",
            channel_ids,
        )
    else:
        cursor = conn.execute(
            f"""SELECT managed_channel_streams.* FROM managed_channels mc
               {_LIVE_CHANNEL_STREAMS}
               WHERE managed_channel_streams.removed_at IS NULL
                 AND mc.deleted_at IS NULL
               ORDER BY managed_channel_streams.managed_channel_id, {_STREAM_ORDER}""",
        )
    grouped: dict[int, list[ManagedChannelStream]] = {}
    for row in cursor.fetchall():
        stream = ManagedChannelStream.from_row(dict(row))
        grouped.setdefault(stream.managed_channel_id, []).append(stream)
    return grouped


def stream_ordering_enabled(conn: Connection) -> bool:
    """Whether Teamarr orders a channel's streams at all (#1321). Default True.

    Off, the order Dispatcharr holds is somebody else's (another tool, the
    user) and every writer of a channel's stream list goes through
    :func:`keep_remote_order`. A database without the column or the row reads
    as on: ordering is the behaviour every install had before the switch.
    """
    try:
        row = conn.execute("SELECT stream_ordering_enabled FROM settings WHERE id = 1").fetchone()
    except Exception:  # noqa: BLE001 - an unreadable setting keeps ordering on
        return True
    if not row or row[0] is None:
        return True
    return bool(row[0])


def keep_remote_order(
    remote: Iterable[int], wanted: Iterable[int], known: set[int] | None = None
) -> list[int]:
    """The list to send when Teamarr must not order a channel (#1321).

    ``remote`` is what Dispatcharr holds, in its order; ``wanted`` is the set
    Teamarr wants on the channel, in priority order. Streams on both keep
    Dispatcharr's order, a stream Teamarr no longer wants is dropped, and a
    wanted stream Dispatcharr lacks goes at the end. When the two hold the
    same streams the result IS ``remote``, so a caller that pushes only on a
    difference never pushes for order alone.

    ``known`` is every stream Teamarr has a row for on this channel, live or
    removed, and is given only when streams Teamarr did not add are to stay
    (:func:`keeps_unmanaged_streams`): a remote stream outside it was put
    there by someone else and keeps its place. A stream Teamarr took off (a
    closed slot, the user's Remove, a stream that is gone) has a row, so it is
    still dropped. ``None`` drops every stream that is not wanted.
    """
    wanted = list(dict.fromkeys(wanted))
    wanted_set = set(wanted)
    kept = [
        stream_id
        for stream_id in dict.fromkeys(remote)
        if stream_id in wanted_set or (known is not None and stream_id not in known)
    ]
    kept_set = set(kept)
    return kept + [stream_id for stream_id in wanted if stream_id not in kept_set]


def keeps_unmanaged_streams(conn: Connection) -> bool:
    """Whether a stream Teamarr did not add stays on a channel (#1321).

    Read only with ordering off: with it on Teamarr has no rank for a stream
    it knows nothing about, so the list it sends is its own. Default False.
    """
    if stream_ordering_enabled(conn):
        return False
    try:
        row = conn.execute("SELECT keep_unmanaged_streams FROM settings WHERE id = 1").fetchone()
    except Exception:  # noqa: BLE001 - an unreadable setting keeps today's behaviour
        return False
    return bool(row and row[0])


def known_stream_ids(conn: Connection, managed_channel_id: int) -> set[int] | None:
    """`known` for :func:`keep_remote_order` on one event channel; None when
    streams Teamarr did not add are removed."""
    if not keeps_unmanaged_streams(conn):
        return None
    rows = conn.execute(
        "SELECT DISTINCT dispatcharr_stream_id FROM managed_channel_streams "
        "WHERE managed_channel_id = ?",
        (managed_channel_id,),
    ).fetchall()
    return {row[0] for row in rows}


def get_all_known_stream_ids(conn: Connection) -> dict[int, set[int]] | None:
    """:func:`known_stream_ids` for every live channel in one scan."""
    if not keeps_unmanaged_streams(conn):
        return None
    known: dict[int, set[int]] = {}
    for row in conn.execute(
        "SELECT mc.id, mcs.dispatcharr_stream_id FROM managed_channels mc "
        "CROSS JOIN managed_channel_streams mcs ON mcs.managed_channel_id = mc.id "
        "WHERE mc.deleted_at IS NULL"
    ):
        known.setdefault(row[0], set()).add(row[1])
    return known


def channel_for_stream_edit(channel_manager, channel_id: int, ordering_on: bool):
    """The Dispatcharr channel a stream list is about to be built on (#1321).

    With ordering on, the cached channel: Teamarr owns the order and the
    end-of-run pass converges it. With ordering off the list being edited is
    somebody else's order, so it is read from Dispatcharr now — the cache is
    as old as the start of the run, and an edit built on it would send back
    an order another tool has since changed. ``None`` when it cannot be read.
    """
    if ordering_on:
        return channel_manager.get_channel(channel_id)
    return channel_manager.get_channel(channel_id, use_cache=False)


def ordering_on_for(db_factory) -> bool:
    """`stream_ordering_enabled` for a caller that holds no connection."""
    try:
        with db_factory() as conn:
            return stream_ordering_enabled(conn)
    except Exception:  # noqa: BLE001 - an unreadable setting keeps ordering on
        return True


def max_streams_per_channel(conn: Connection) -> int:
    """The stream limit per channel (#1170). 0 = unlimited.

    Read straight from the settings row: the readers below call it once per
    scan, and a database without the column or the row (older schema, a
    minimal test fixture) reads as unlimited. With stream ordering switched
    off (#1321) there is no "best N" to keep, so the limit reads as none.
    """
    if not stream_ordering_enabled(conn):
        return 0
    try:
        row = conn.execute("SELECT max_streams_per_channel FROM settings WHERE id = 1").fetchone()
    except Exception:  # noqa: BLE001 - an unreadable setting means no limit
        return 0
    try:
        return max(int(row[0] or 0), 0) if row else 0
    except (TypeError, ValueError):
        return 0


def apply_stream_cap(
    ordered: list[tuple[int, bool]], max_streams: int, keep: int | None = None
) -> list[int]:
    """The streams that stay on a channel under the limit (#1170).

    ``ordered`` is the channel's active streams in priority order, each with
    whether it is outside the count. The best ``max_streams`` counted streams
    stay; a stream carrying an exception keyword is never counted and never
    dropped. ``keep`` (the stream the live-event pin holds at #1, #232) is
    never dropped either, but it is counted like any other stream when it
    ranks inside the limit: a channel holds N streams, and N + 1 only while
    the stream being watched ranks below them. Counting it as an extra every
    time put one more stream on every live channel than the audit and
    reconciliation expected, which they reported as drift on each run (found
    on the first live test). Order is preserved. ``max_streams`` 0 = no limit.
    """
    if max_streams <= 0:
        return [stream_id for stream_id, _ in ordered]
    kept: list[int] = []
    counted = 0
    for stream_id, outside_count in ordered:
        if outside_count:
            kept.append(stream_id)
        elif counted < max_streams:
            kept.append(stream_id)
            counted += 1
        elif stream_id == keep:
            kept.append(stream_id)
    return kept


def with_live_pin(capped: list[int], active: list[int], remote_top: int | None) -> list[int]:
    """``capped`` with the live-pinned stream restored, for comparing with Dispatcharr.

    While an event is live the pin keeps Dispatcharr's slot 1 where it is, and
    the limit never drops that stream (#1170). A comparison that expected the
    bare capped list would call it drift when the stream ranks below the limit.
    This is the same list ``apply_stream_cap(..., keep=remote_top)`` yields, as
    a set: the ordering pass and the comparisons must agree. ``active`` is the channel's
    unlimited active list; a slot-1 stream that is not in it is not ours.
    """
    if remote_top is None or remote_top in capped or remote_top not in active:
        return capped
    return [remote_top, *capped]


def stream_held_back_by_limit(conn: Connection, managed_channel_id: int, stream_id: int) -> bool:
    """Whether a live stream is off its channel only because of the limit (#1170).

    Such a stream is missing from Dispatcharr on purpose, so a path that
    repairs "the database has it, Dispatcharr does not" must not push it back.
    False without a limit, and for a stream that is not active on the channel.
    """
    max_streams = max_streams_per_channel(conn)
    if max_streams <= 0:
        return False
    if stream_id in get_ordered_stream_ids(conn, managed_channel_id, max_streams=max_streams):
        return False
    return stream_id in get_ordered_stream_ids(conn, managed_channel_id, max_streams=0)


# A stream outside the count: it carries an exception keyword (#1170).
_OUTSIDE_COUNT = (
    "(managed_channel_streams.exception_keyword IS NOT NULL "
    "AND managed_channel_streams.exception_keyword != '')"
)


def get_all_ordered_stream_ids(
    conn: Connection,
    now: str | None = None,
    *,
    max_streams: int | None = None,
    keep: dict[int, int] | None = None,
) -> dict[int, list[int]]:
    """The ACTIVE, priority-ordered stream ids for every managed channel.

    The bulk form of :func:`get_ordered_stream_ids` (#735), running the exact
    same window predicate in one scan so the two cannot drift apart. Pass an
    explicit ``now`` to evaluate every channel's attach/detach window at ONE
    instant — walking channels one at a time re-reads the clock per channel, so
    a long ordering pass could open a window partway through and treat two
    channels sharing a stream inconsistently.

    The stream limit (#1170) is applied here, so every reader of "the set we
    push" agrees on it. ``max_streams`` None reads the setting; 0 returns the
    unlimited list. ``keep`` maps a channel to the stream its live pin holds.

    Returns:
        ``{managed_channel_id: [dispatcharr_stream_id, ...]}``; channels whose
        active set is empty are absent (callers read them as an empty list).
    """
    if max_streams is None:
        max_streams = max_streams_per_channel(conn)
    now_expr = "datetime('now')" if now is None else "?"
    params: tuple = () if now is None else (now, now)
    # The keyword flag is read only under a limit: with none, every stream
    # stays and a database without the column reads as before.
    outside_count = _OUTSIDE_COUNT if max_streams > 0 else "0"
    cursor = conn.execute(
        f"""SELECT managed_channel_streams.managed_channel_id,
                  managed_channel_streams.dispatcharr_stream_id,
                  {outside_count}
           FROM managed_channels mc
           {_LIVE_CHANNEL_STREAMS}
           WHERE managed_channel_streams.removed_at IS NULL
             AND mc.deleted_at IS NULL
             AND (managed_channel_streams.attach_at IS NULL
                  OR (managed_channel_streams.attach_at <= {now_expr}
                      AND {now_expr} < managed_channel_streams.detach_at))
           ORDER BY managed_channel_streams.managed_channel_id, {_STREAM_ORDER}""",
        params,
    )
    rows_by_channel: dict[int, list[tuple[int, bool]]] = {}
    for channel_id, stream_id, outside_count in cursor.fetchall():
        rows_by_channel.setdefault(channel_id, []).append((stream_id, bool(outside_count)))
    keep = keep or {}
    return {
        channel_id: apply_stream_cap(rows, max_streams, keep.get(channel_id))
        for channel_id, rows in rows_by_channel.items()
    }


def get_ordered_stream_ids(
    conn: Connection,
    managed_channel_id: int,
    now: str | None = None,
    *,
    max_streams: int | None = None,
    keep: int | None = None,
) -> list[int]:
    """Get the ACTIVE stream IDs for a channel in priority order.

    This is the set pushed to Dispatcharr. It honors time-windowed membership
    (epic teamarr-183.5): a stream is active when it has no window
    (attach_at IS NULL — full-life, the default) OR the current time is inside
    its window (attach_at <= now < detach_at). Out-of-window time-shared linear
    streams are excluded so they swap out of the channel until their next slot.

    Args:
        conn: Database connection
        managed_channel_id: Channel ID
        now: UTC "YYYY-MM-DD HH:MM:SS" timestamp for window gating. Defaults to
            SQLite datetime('now') (UTC). Pass explicitly for deterministic tests
            and to share one instant across a generation run.
        max_streams: The stream limit (#1170). None reads the setting; 0
            returns the unlimited list.
        keep: The stream the live pin holds at #1; never dropped by the limit.

    Returns:
        List of dispatcharr_stream_id values in priority order
    """
    if max_streams is None:
        max_streams = max_streams_per_channel(conn)
    now_expr = "datetime('now')" if now is None else "?"
    params: tuple = (managed_channel_id,) if now is None else (managed_channel_id, now, now)
    outside_count = _OUTSIDE_COUNT if max_streams > 0 else "0"
    cursor = conn.execute(
        f"""SELECT dispatcharr_stream_id, {outside_count} FROM managed_channel_streams
           WHERE managed_channel_id = ? AND removed_at IS NULL
             AND (attach_at IS NULL
                  OR (attach_at <= {now_expr} AND {now_expr} < detach_at))
           ORDER BY {_STREAM_ORDER}""",
        params,
    )
    rows = [(row[0], bool(row[1])) for row in cursor.fetchall()]
    return apply_stream_cap(rows, max_streams, keep)
