"""Persistence for the keyword channels of a managed team (#1289).

A team's main channel is one row of ``managed_team_channels``. Its keyword
channels ("Detroit Lions (Spanish)") live here, one row per team and keyword
label. The row is a reservation: it keeps the number and tvg-id while the
Dispatcharr channel comes and goes with the keyword streams, so
``dispatcharr_channel_id`` is NULL whenever the channel is not present.
"""

from __future__ import annotations

from dataclasses import dataclass
from sqlite3 import Connection


@dataclass(frozen=True)
class ManagedTeamKeywordChannel:
    id: int
    team_id: int
    exception_keyword: str
    tvg_id: str
    channel_number: str
    dispatcharr_channel_id: int | None
    dispatcharr_uuid: str | None
    sync_status: str
    sync_message: str | None
    last_verified_at: str | None

    @property
    def present(self) -> bool:
        """Whether the channel exists in Dispatcharr right now."""
        return self.dispatcharr_channel_id is not None


def _row_to_channel(row) -> ManagedTeamKeywordChannel:
    return ManagedTeamKeywordChannel(
        id=int(row["id"]),
        team_id=int(row["team_id"]),
        exception_keyword=row["exception_keyword"],
        tvg_id=row["tvg_id"],
        channel_number=str(row["channel_number"]),
        dispatcharr_channel_id=row["dispatcharr_channel_id"],
        dispatcharr_uuid=row["dispatcharr_uuid"],
        sync_status=row["sync_status"],
        sync_message=row["sync_message"],
        last_verified_at=row["last_verified_at"],
    )


def get_keyword_channel(
    conn: Connection, team_id: int, exception_keyword: str
) -> ManagedTeamKeywordChannel | None:
    row = conn.execute(
        "SELECT * FROM managed_team_keyword_channels "
        "WHERE team_id = ? AND exception_keyword = ? COLLATE NOCASE",
        (team_id, exception_keyword),
    ).fetchone()
    return _row_to_channel(row) if row else None


def list_keyword_channels(
    conn: Connection, team_id: int | None = None, *, present_only: bool = False
) -> list[ManagedTeamKeywordChannel]:
    """Keyword channels of one team, or of every team; reservations included
    unless ``present_only``."""
    if not _has_table(conn):
        return []
    where, params = [], []
    if team_id is not None:
        where.append("team_id = ?")
        params.append(team_id)
    if present_only:
        where.append("dispatcharr_channel_id IS NOT NULL")
    clause = f"WHERE {' AND '.join(where)}" if where else ""
    rows = conn.execute(
        f"SELECT * FROM managed_team_keyword_channels {clause} "  # noqa: S608 - fixed fragments
        "ORDER BY team_id, exception_keyword COLLATE NOCASE",
        params,
    ).fetchall()
    return [_row_to_channel(row) for row in rows]


def reserve_keyword_channel(
    conn: Connection,
    *,
    team_id: int,
    exception_keyword: str,
    tvg_id: str,
    channel_number: str,
) -> ManagedTeamKeywordChannel:
    """Return the team's reservation for a keyword, creating it if new.

    An existing reservation is returned as it is: its number and tvg-id are
    what make the channel come back as the same channel, so the values passed
    here are used only for a keyword the team has not had before.
    """
    conn.execute(
        "INSERT INTO managed_team_keyword_channels "
        "(team_id, exception_keyword, tvg_id, channel_number) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(team_id, exception_keyword COLLATE NOCASE) DO NOTHING",
        (team_id, exception_keyword, tvg_id, str(channel_number)),
    )
    channel = get_keyword_channel(conn, team_id, exception_keyword)
    assert channel is not None
    return channel


def set_keyword_channel_presence(
    conn: Connection,
    channel_id: int,
    *,
    dispatcharr_channel_id: int | None,
    dispatcharr_uuid: str | None,
    sync_status: str,
    sync_message: str | None = None,
) -> None:
    """Record that the channel was created in Dispatcharr, or (both ids None)
    removed from it. The reservation itself is kept either way."""
    conn.execute(
        "UPDATE managed_team_keyword_channels SET dispatcharr_channel_id = ?, "
        "dispatcharr_uuid = ?, sync_status = ?, sync_message = ?, "
        "last_verified_at = datetime('now'), updated_at = datetime('now') WHERE id = ?",
        (dispatcharr_channel_id, dispatcharr_uuid, sync_status, sync_message, channel_id),
    )


def set_keyword_channel_number(conn: Connection, channel_id: int, channel_number: str) -> None:
    conn.execute(
        "UPDATE managed_team_keyword_channels SET channel_number = ?, "
        "updated_at = datetime('now') WHERE id = ?",
        (str(channel_number), channel_id),
    )


def delete_keyword_channels(conn: Connection, team_id: int) -> int:
    """Drop every reservation of a team (the team was un-managed). The caller
    removes the Dispatcharr channels first."""
    if not _has_table(conn):
        return 0
    cursor = conn.execute("DELETE FROM managed_team_keyword_channels WHERE team_id = ?", (team_id,))
    return cursor.rowcount


def _has_table(conn: Connection) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' "
            "AND name = 'managed_team_keyword_channels'"
        ).fetchone()
    )


def reserved_keyword_numbers(conn: Connection) -> set[int]:
    """Whole numbers held by keyword channels, present in Dispatcharr or not.

    A reservation whose channel is away is invisible in Dispatcharr's own
    list, so anything that hands out numbers from the team range must add
    these. A decimal number (#1290) reserves nothing: it belongs to its main
    channel's number.
    """
    if not _has_table(conn):
        return set()
    numbers: set[int] = set()
    for row in conn.execute("SELECT channel_number FROM managed_team_keyword_channels"):
        try:
            value = float(row[0])
        except (TypeError, ValueError):
            continue
        if value == int(value):
            numbers.add(int(value))
    return numbers


def present_keyword_channel_ids(conn: Connection) -> set[int]:
    """Dispatcharr ids of keyword channels that exist right now."""
    if not _has_table(conn):
        return set()
    return {
        row[0]
        for row in conn.execute(
            "SELECT dispatcharr_channel_id FROM managed_team_keyword_channels "
            "WHERE dispatcharr_channel_id IS NOT NULL"
        )
    }


def wanted_keyword_channels(conn: Connection, now: str) -> set[tuple[int, str]]:
    """(team id, keyword label) for every keyword stream attached right now.

    ``now`` is a UTC ``YYYY-MM-DD HH:MM:SS`` string. A keyword channel exists
    only while one of these does: inside the stream's window, not removed.
    """
    rows = conn.execute(
        "SELECT DISTINCT team_id, exception_keyword FROM managed_team_channel_streams "
        "WHERE removed_at IS NULL AND exception_keyword IS NOT NULL "
        "AND (attach_at IS NULL OR attach_at = '' OR attach_at <= ?) "
        "AND (detach_at IS NULL OR detach_at > ?)",
        (now, now),
    ).fetchall()
    return {(int(row[0]), row[1]) for row in rows}
