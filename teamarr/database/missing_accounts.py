"""Sources whose M3U account is gone from Dispatcharr (#1405).

When an M3U account is removed from Dispatcharr its channel groups stay
behind as empty groups, so the missing-source check (which asks only whether
the group exists) kept every source of that account marked present. The
sources read nothing, warned on every run and never retired.

Each generation run that reads Dispatcharr's account list records, per account
a source is bound to, how many runs in a row the account was absent. From
``ACCOUNT_ABSENT_RUNS_BEFORE_PROMPT`` on, the account's sources that read
nothing carry ``event_epg_groups.account_missing`` and the Sources page asks
whether to remove them. Nothing here deletes on its own: the flag is separate
from ``source_missing`` precisely so the *delete after N days missing* setting
never reads it.

No account name is stored in the table: the name shown comes from the
sources' own ``m3u_account_name``.
"""

import logging
from sqlite3 import Connection

logger = logging.getLogger(__name__)

# Runs in a row an account must be absent before its sources are flagged. One
# absent read can be a Dispatcharr restart or an account being re-imported.
ACCOUNT_ABSENT_RUNS_BEFORE_PROMPT = 3

_SOURCES = "COALESCE(is_channel_source, 0) = 0 AND m3u_account_id IS NOT NULL"


def record_account_presence(
    conn: Connection,
    live_account_ids: set[int],
    live_account_names: set[str],
) -> None:
    """Count one more absent run for every bound account Dispatcharr does not list.

    Call only with a list that was read successfully and is not empty. An
    account whose stored name matches a live account is being healed by name
    (a re-import gets a new id) and is not absent. An account that is listed
    again, or that no source is bound to any more, loses its row, which also
    forgets a "keep": the next disappearance is a new event.
    """
    bound: dict[int, set[str]] = {}
    for account_id, name in conn.execute(
        f"SELECT m3u_account_id, m3u_account_name FROM event_epg_groups WHERE {_SOURCES}"
    ).fetchall():
        bound.setdefault(account_id, set())
        if name:
            bound[account_id].add(name)

    absent = {
        account_id
        for account_id, names in bound.items()
        if account_id not in live_account_ids and not (names & live_account_names)
    }
    known = {row[0] for row in conn.execute("SELECT m3u_account_id FROM m3u_account_absences")}
    for account_id in known - absent:
        conn.execute("DELETE FROM m3u_account_absences WHERE m3u_account_id = ?", (account_id,))
    for account_id in absent:
        conn.execute(
            """
            INSERT INTO m3u_account_absences (m3u_account_id, absent_runs, first_absent_at)
            VALUES (?, 1, datetime('now'))
            ON CONFLICT(m3u_account_id) DO UPDATE SET absent_runs = absent_runs + 1
            """,
            (account_id,),
        )


def flag_account_missing_sources(conn: Connection, groups_still_carried: set[int]) -> int:
    """Set ``account_missing`` on the sources of long-absent accounts that read nothing.

    ``groups_still_carried`` are the M3U group ids some account still carries.
    A source on one keeps reading that account's streams through the
    vanished-account fallback (#628), so it is working and is left alone. A
    group with no account left, or one that is gone altogether, reads nothing.
    Returns how many sources carry the flag afterwards.
    """
    absent = [
        row[0]
        for row in conn.execute(
            "SELECT m3u_account_id FROM m3u_account_absences WHERE absent_runs >= ?",
            (ACCOUNT_ABSENT_RUNS_BEFORE_PROMPT,),
        )
    ]
    flagged: list[int] = []
    if absent:
        marks = ",".join("?" * len(absent))
        for source_id, group_id in conn.execute(
            f"SELECT id, m3u_group_id FROM event_epg_groups "
            f"WHERE {_SOURCES} AND m3u_account_id IN ({marks})",
            absent,
        ).fetchall():
            if group_id not in groups_still_carried:
                flagged.append(source_id)
    conn.execute("UPDATE event_epg_groups SET account_missing = 0 WHERE account_missing = 1")
    for source_id in flagged:
        conn.execute("UPDATE event_epg_groups SET account_missing = 1 WHERE id = ?", (source_id,))
    return len(flagged)


def get_missing_accounts(conn: Connection) -> list[dict]:
    """Absent accounts with flagged sources, for the Sources page.

    One entry per account: its id, the name its sources remember, when it was
    first found absent, whether the user chose to keep its sources, and the
    sources themselves.
    """
    accounts: dict[int, dict] = {}
    for row in conn.execute(
        f"""
        SELECT g.id, g.name, g.display_name, g.m3u_group_name, g.m3u_account_id,
               g.m3u_account_name, g.enabled, g.managed,
               a.absent_runs, a.first_absent_at, a.dismissed_at
        FROM event_epg_groups g
        JOIN m3u_account_absences a ON a.m3u_account_id = g.m3u_account_id
        WHERE g.account_missing = 1 AND {_SOURCES.replace("m3u_account_id", "g.m3u_account_id")}
        ORDER BY g.name
        """
    ).fetchall():
        entry = accounts.setdefault(
            row["m3u_account_id"],
            {
                "account_id": row["m3u_account_id"],
                "account_name": None,
                "absent_runs": row["absent_runs"],
                "first_absent_at": _iso(row["first_absent_at"]),
                "dismissed": row["dismissed_at"] is not None,
                "sources": [],
            },
        )
        if row["m3u_account_name"] and not entry["account_name"]:
            entry["account_name"] = row["m3u_account_name"]
        entry["sources"].append(
            {
                "id": row["id"],
                "name": row["display_name"] or row["name"],
                "m3u_group_name": row["m3u_group_name"],
                "enabled": bool(row["enabled"]),
                "managed": bool(row["managed"]),
            }
        )
    return sorted(accounts.values(), key=lambda a: (a["account_name"] or "", a["account_id"]))


def keep_missing_account(conn: Connection, account_id: int) -> bool:
    """The user chose to keep an absent account's sources: stop asking.

    The sources keep their flag and stay listed with the remove action, so a
    mistaken "keep" is undone from the same list.
    """
    cursor = conn.execute(
        "UPDATE m3u_account_absences SET dismissed_at = datetime('now') "
        "WHERE m3u_account_id = ? AND dismissed_at IS NULL",
        (account_id,),
    )
    return cursor.rowcount > 0


def remove_missing_account(conn: Connection, account_id: int) -> dict:
    """Delete an absent account's flagged sources and its discovery candidates.

    The candidates are deleted, not dismissed: a dismissal is matched by group
    name, and it would hide every one of these groups if the account were
    added again. Only sources carrying the flag go, so one that still reads
    another account's streams in a shared group stays. Refused (nothing
    removed) for an account that is not recorded as absent.
    """
    from teamarr.database.groups import delete_group

    recorded = conn.execute(
        "SELECT 1 FROM m3u_account_absences WHERE m3u_account_id = ? AND absent_runs >= ?",
        (account_id, ACCOUNT_ABSENT_RUNS_BEFORE_PROMPT),
    ).fetchone()
    if not recorded:
        return {"sources_removed": 0, "candidates_removed": 0, "found": False}

    source_ids = [
        row[0]
        for row in conn.execute(
            f"SELECT id FROM event_epg_groups WHERE {_SOURCES} "
            "AND m3u_account_id = ? AND account_missing = 1",
            (account_id,),
        )
    ]
    removed = sum(1 for source_id in source_ids if delete_group(conn, source_id))
    candidates = conn.execute(
        "DELETE FROM source_candidates WHERE m3u_account_id = ?", (account_id,)
    ).rowcount
    left = conn.execute(
        f"SELECT COUNT(*) FROM event_epg_groups WHERE {_SOURCES} AND m3u_account_id = ?",
        (account_id,),
    ).fetchone()[0]
    if not left:
        conn.execute("DELETE FROM m3u_account_absences WHERE m3u_account_id = ?", (account_id,))
    logger.info(
        "[MISSING_ACCOUNT] Removed %d source(s) and %d discovery candidate(s) of M3U account %s",
        removed,
        candidates,
        account_id,
    )
    return {"sources_removed": removed, "candidates_removed": candidates, "found": True}


def _iso(value: str | None) -> str | None:
    """Naive-UTC column to offset-bearing ISO for the browser (#511)."""
    if not value:
        return None
    from teamarr.utilities.tz import parse_db_timestamp

    try:
        parsed = parse_db_timestamp(value)
    except (ValueError, TypeError):
        return None
    return parsed.isoformat() if parsed else None
