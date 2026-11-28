"""Broadcaster teams: which team a channel belongs to (#1172).

A regional sports network matched to a game through the guide usually gives
feed identification nothing to read: its stream name is the channel name, and
the provider's own broadcast list often leaves that side empty. A row here
says so once — "Space City Home Network" is the Rockets' channel — and feed
identification reads it before the provider's list and team-name detection
(``StreamMatching._resolve_feed_teams``): the row is the user's own statement,
and the list is matched loosely by name.

A row only names a team's feed inside a game the stream was already matched
to. It never decides which game a stream carries.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from sqlite3 import Connection

logger = logging.getLogger(__name__)

# Shorter than this once normalised, a text matches too much to mean a channel
# (same floor as the provider's broadcaster names).
MIN_MATCH_TEXT_LENGTH = 3


class InvalidBroadcasterTeam(ValueError):
    """The row cannot be saved; the message says why."""


@dataclass(frozen=True)
class BroadcasterRule:
    """One row, ready to compare with a matched stream.

    ``teams`` holds ``(provider, sport, provider_team_id)``. Provider team ids
    are unique only within a sport (#687), so the sport is part of the
    identity; it is None when the row's league is unknown, which then
    compares on provider and id alone.
    """

    match_text: str
    text_norm: str
    teams: frozenset[tuple[str, str | None, str]]

    def selects(self, provider: str | None, sport: str | None, team_id: str | None) -> bool:
        if not team_id:
            return False
        for key_provider, key_sport, key_id in self.teams:
            if key_id != str(team_id):
                continue
            if provider and key_provider != provider:
                continue
            if key_sport is None or sport is None or key_sport == sport:
                return True
        return False


def normalize_match_text(text: str) -> str:
    """The form a text is compared in: the same one broadcaster names use."""
    from teamarr.utilities.fuzzy_match import normalize_text

    return normalize_text((text or "").lower())


def _parse_key(key: str) -> tuple[str, str, str] | None:
    parts = [part.strip() for part in str(key).split(":")]
    if len(parts) != 3 or not all(parts):
        return None
    return parts[0], parts[1].lower(), parts[2]


def _validated(match_text: str, team_keys: list[str]) -> tuple[str, list[str]]:
    text = (match_text or "").strip()
    if len(normalize_match_text(text)) < MIN_MATCH_TEXT_LENGTH:
        raise InvalidBroadcasterTeam(
            f"The channel text needs at least {MIN_MATCH_TEXT_LENGTH} letters or digits"
        )
    keys: list[str] = []
    for key in team_keys or []:
        parsed = _parse_key(key)
        if parsed is None:
            raise InvalidBroadcasterTeam(f"'{key}' is not a team (expected provider:league:id)")
        joined = ":".join(parsed)
        if joined not in keys:
            keys.append(joined)
    if not keys:
        raise InvalidBroadcasterTeam("Pick at least one team")
    return text, keys


def _team_names(conn: Connection, keys: list[str]) -> dict[str, str]:
    """Display names for team keys, from the team cache; a key not found is absent."""
    names: dict[str, str] = {}
    for key in keys:
        parsed = _parse_key(key)
        if parsed is None:
            continue
        provider, league, team_id = parsed
        try:
            row = conn.execute(
                "SELECT team_name FROM team_cache "
                "WHERE provider = ? AND league = ? AND provider_team_id = ? LIMIT 1",
                (provider, league, team_id),
            ).fetchone()
        except Exception:  # noqa: BLE001 - names are a label, never a gate
            row = None
        if row and row[0]:
            names[key] = row[0]
    return names


def _row_to_dict(conn: Connection, row) -> dict:
    try:
        keys = [str(key) for key in json.loads(row["team_keys"] or "[]")]
    except (TypeError, ValueError):
        keys = []
    names = _team_names(conn, keys)
    return {
        "id": row["id"],
        "match_text": row["match_text"],
        "team_keys": keys,
        "teams": [{"key": key, "name": names.get(key)} for key in keys],
    }


def list_broadcaster_teams(conn: Connection) -> list[dict]:
    rows = conn.execute(
        "SELECT id, match_text, team_keys FROM broadcaster_teams "
        "ORDER BY match_text COLLATE NOCASE, id"
    ).fetchall()
    return [_row_to_dict(conn, row) for row in rows]


def get_broadcaster_team(conn: Connection, row_id: int) -> dict | None:
    row = conn.execute(
        "SELECT id, match_text, team_keys FROM broadcaster_teams WHERE id = ?", (row_id,)
    ).fetchone()
    return _row_to_dict(conn, row) if row else None


def create_broadcaster_team(conn: Connection, match_text: str, team_keys: list[str]) -> dict:
    text, keys = _validated(match_text, team_keys)
    cursor = conn.execute(
        "INSERT INTO broadcaster_teams (match_text, team_keys) VALUES (?, ?)",
        (text, json.dumps(keys)),
    )
    logger.info("[FEED] Broadcaster team added: '%s' -> %d team(s)", text, len(keys))
    row_id = cursor.lastrowid
    created = get_broadcaster_team(conn, row_id) if row_id is not None else None
    if created is None:
        raise InvalidBroadcasterTeam("The row could not be saved")
    return created


def update_broadcaster_team(
    conn: Connection, row_id: int, match_text: str, team_keys: list[str]
) -> dict | None:
    text, keys = _validated(match_text, team_keys)
    cursor = conn.execute(
        "UPDATE broadcaster_teams SET match_text = ?, team_keys = ?, "
        "updated_at = CURRENT_TIMESTAMP WHERE id = ?",
        (text, json.dumps(keys), row_id),
    )
    if cursor.rowcount == 0:
        return None
    return get_broadcaster_team(conn, row_id)


def delete_broadcaster_team(conn: Connection, row_id: int) -> bool:
    return conn.execute("DELETE FROM broadcaster_teams WHERE id = ?", (row_id,)).rowcount > 0


def load_broadcaster_rules(conn: Connection) -> list[BroadcasterRule]:
    """Every row as a rule for feed identification. Unreadable = no rules.

    A database without the table (older schema, a minimal test fixture) and a
    row that no longer parses both read as nothing, so identification falls
    through to the steps it already had.
    """
    try:
        rows = conn.execute("SELECT match_text, team_keys FROM broadcaster_teams").fetchall()
    except Exception:  # noqa: BLE001 - the table is optional input
        return []
    sports: dict[str, str | None] = {}

    def league_sport(league: str) -> str | None:
        if league not in sports:
            sport = None
            for query in (
                "SELECT sport FROM leagues WHERE league_code = ?",
                "SELECT sport FROM league_cache WHERE league_slug = ? LIMIT 1",
            ):
                try:
                    hit = conn.execute(query, (league,)).fetchone()
                except Exception:  # noqa: BLE001 - try the next source
                    hit = None
                if hit and hit[0]:
                    sport = hit[0]
                    break
            sports[league] = sport
        return sports[league]

    rules: list[BroadcasterRule] = []
    for row in rows:
        text_norm = normalize_match_text(row[0])
        if len(text_norm) < MIN_MATCH_TEXT_LENGTH:
            continue
        try:
            keys = json.loads(row[1] or "[]")
        except (TypeError, ValueError):
            continue
        teams = set()
        for key in keys:
            parsed = _parse_key(key)
            if parsed is not None:
                provider, league, team_id = parsed
                teams.add((provider, league_sport(league), team_id))
        if teams:
            rules.append(BroadcasterRule(row[0], text_norm, frozenset(teams)))
    return rules
