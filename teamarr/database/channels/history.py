"""Channel history and audit operations.

CRUD operations for managed_channel_history table.
"""

import logging
from sqlite3 import Connection

logger = logging.getLogger(__name__)


def log_channel_history(
    conn: Connection,
    managed_channel_id: int,
    change_type: str,
    change_source: str | None = None,
    field_name: str | None = None,
    old_value: str | None = None,
    new_value: str | None = None,
    notes: str | None = None,
) -> int:
    """Log a change to channel history.

    Args:
        conn: Database connection
        managed_channel_id: Channel ID
        change_type: Type of change (created, modified, deleted, etc.)
        change_source: Source of change (epg_generation, reconciliation, etc.)
        field_name: Field that changed (for modified)
        old_value: Previous value
        new_value: New value
        notes: Additional notes

    Returns:
        ID of history record
    """
    cursor = conn.execute(
        """INSERT INTO managed_channel_history
           (managed_channel_id, change_type, change_source, field_name, old_value, new_value, notes)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (managed_channel_id, change_type, change_source, field_name, old_value, new_value, notes),
    )
    logger.debug(
        "[HISTORY] channel_id=%d type=%s source=%s", managed_channel_id, change_type, change_source
    )
    new_id = cursor.lastrowid
    assert new_id is not None  # just-inserted row always has a rowid
    return new_id


def get_channel_history(
    conn: Connection,
    managed_channel_id: int,
    limit: int = 50,
) -> list[dict]:
    """Get history for a channel.

    Args:
        conn: Database connection
        managed_channel_id: Channel ID
        limit: Maximum records to return

    Returns:
        List of history records (newest first)
    """
    cursor = conn.execute(
        """SELECT * FROM managed_channel_history
           WHERE managed_channel_id = ?
           ORDER BY changed_at DESC
           LIMIT ?""",
        (managed_channel_id, limit),
    )
    return [dict(row) for row in cursor.fetchall()]


def cleanup_old_history(conn: Connection, retention_days: int = 90) -> int:
    """Delete history records older than retention period.

    Args:
        conn: Database connection
        retention_days: Days to keep

    Returns:
        Number of records deleted
    """
    cursor = conn.execute(
        """DELETE FROM managed_channel_history
           WHERE changed_at < datetime('now', ? || ' days')""",
        (f"-{retention_days}",),
    )
    if cursor.rowcount > 0:
        logger.info(
            "[CLEANUP] Deleted %d history records older than %d days",
            cursor.rowcount,
            retention_days,
        )
    return cursor.rowcount


# Channels per committed batch. Each takes its stream and history rows with it
# (ON DELETE CASCADE), about six stream rows a channel on a real install.
_PURGE_CHANNEL_BATCH = 500


def purge_deleted_channels(conn: Connection, retention_days: int = 90) -> int:
    """Delete channels that were deleted more than ``retention_days`` ago (#1392).

    A deleted channel is a row with ``deleted_at`` set, kept with every stream
    row it ever had so the Channels page can list it and its history. Nothing
    removed them: after eleven months one install held 29,344 deleted channels
    and 181,028 stream rows, 161 MiB of a 788 MiB database, against 84 stream
    rows on channels that still existed.

    The window is the channel history retention: the history is the only
    thing left to read on a deleted channel, so the channel goes when its last
    history row would. Stream and history rows go with it by cascade, which
    needs ``PRAGMA foreign_keys`` on (every application connection has it).
    A channel that still exists is never touched, whatever its age.

    Committed per batch like the run-detail purge: the first pass after an
    upgrade is the whole backlog, and one transaction over it would write all
    of it to the WAL. Never call with uncommitted work on ``conn``.

    Returns:
        Number of channels deleted.
    """
    cutoff = f"-{max(int(retention_days), 1)} days"
    deleted = 0
    while True:
        cursor = conn.execute(
            """DELETE FROM managed_channels WHERE id IN (
                   SELECT id FROM managed_channels
                   WHERE deleted_at IS NOT NULL AND deleted_at < datetime('now', ?)
                   LIMIT ?)""",
            (cutoff, _PURGE_CHANNEL_BATCH),
        )
        conn.commit()
        deleted += cursor.rowcount
        if cursor.rowcount < _PURGE_CHANNEL_BATCH:
            break
    return deleted
