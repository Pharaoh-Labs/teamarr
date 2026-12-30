"""Team cache database queries.

Simple queries for the team_cache table.
Used by providers to look up team names without going through consumers layer.
"""

import logging
import sqlite3
from sqlite3 import Connection

from teamarr.core.sports import get_sport_display_names_from_db

logger = logging.getLogger(__name__)


def invalidate_team_identity_caches(
    *, clear_failed: bool = True, conn: Connection | None = None
) -> None:
    """Drop every in-memory cache derived from ``team_cache``.

    Call this after any write to the table. Two caches read from it and neither
    re-checks the source per use:

    * The matcher's ``TeamIdentityIndex`` (#609) — process-wide behind a TTL.
      This one **vetoes**: a stale league membership makes the fixture gate
      return ``FIXTURE_NOT_IN_LEAGUE``, which is a silently missing match, the
      failure class epic goax exists to keep at zero. Before the index was
      shared it was rebuilt per event group, so a refresh was always visible to
      the very next generation; without this call it would not be for up to the
      TTL window.
    * ``_TEAM_IDENTITY_MEMO`` in services/sports_data — short_name/abbreviation
      backfill for display. Stale values here are cosmetic, but they come from
      the same rows, so they are dropped together rather than leaving callers to
      remember which caches are which.

    One PERSISTED cache is dropped too when ``clear_failed`` is left on (#757):
    the negative match cache's failed entries. They are the same hazard as the
    index above and for the same reason — a cached ``FIXTURE_NOT_IN_LEAGUE``
    short-circuits before the newly-refreshed identity is ever consulted, so the
    refresh appears to do nothing for up to its TTL. Successful matches are left
    alone; they are validated on read.

    That full clear is for USER-DRIVEN changes with no diff to scope by: an
    alias edit, a league reset. The cache refresh passes ``clear_failed=False``
    and does its own scoped clear through ``clear_failed_matches_naming``
    (#1184): it rewrites every league's rows on every container start and once
    a day, and a wipe each time cost two or three runs of re-scoring ~2,000
    never-matching streams on a real install, for a refresh that usually
    changed nothing.

    A caller inside an open write transaction MUST pass its ``conn`` (#1197).
    The full clear used to open a second connection unconditionally; from
    inside the league reset's transaction that connection waited out
    ``busy_timeout`` on the caller's write lock, failed with "database is
    locked", and the warning below was the only trace — the reset never
    cleared a cached failure. With ``conn`` the delete rides the caller's
    transaction and commits with it.

    Imports are function-local: both consumers import from this module, so
    module-level imports would be circular.
    """
    from teamarr.consumers.matching.team_matcher import reset_identity_index_cache
    from teamarr.services.sports_data import clear_team_identity_memo

    reset_identity_index_cache()
    clear_team_identity_memo()
    if not clear_failed:
        return
    from teamarr.consumers.stream_match_cache import StreamMatchCache
    from teamarr.database.connection import get_db

    try:
        StreamMatchCache(get_db).clear_failed(conn=conn)
    except Exception as e:  # noqa: BLE001 — invalidation must never break a refresh
        logger.warning("[TEAM_CACHE] Could not clear cached failures: %s", e)


TeamIdentityRow = tuple[str, str | None, str | None, str, str]
"""``(team_name, team_short_name, team_abbrev, league, sport)`` — one cached team."""


def read_team_identity_rows(
    conn: Connection, provider: str | None = None, league: str | None = None
) -> set[TeamIdentityRow]:
    """Snapshot the identity surfaces of the cached teams, for a before/after diff (#1184).

    Both refresh save paths rewrite ``team_cache`` by delete-then-insert, so
    the only way to know what a refresh CHANGED is to read the rows on either
    side of it. A renamed team shows up as a new tuple; a removed team shows
    up as nothing, which is right — a team that is gone cannot make a failing
    stream match.
    """
    sql = "SELECT team_name, team_short_name, team_abbrev, league, sport FROM team_cache"
    clauses: list[str] = []
    params: list[str] = []
    if provider is not None:
        clauses.append("provider = ?")
        params.append(provider)
    if league is not None:
        clauses.append("league = ?")
        params.append(league)
    if clauses:
        sql += " WHERE " + " AND ".join(clauses)
    return {
        (r["team_name"], r["team_short_name"], r["team_abbrev"], r["league"], r["sport"])
        for r in conn.execute(sql, params).fetchall()
        if r["team_name"]
    }


def clear_failed_matches_naming(
    teams: "set[TeamIdentityRow] | list[TeamIdentityRow]",
    db_factory=None,
) -> int:
    """Drop the cached failures whose stream name carries one of these teams (#1184).

    The refresh-path counterpart of the schedule-taught clear (#1153): a team
    the cache did not have before can only flip a verdict on a stream that
    could name it, so only those rows go. ``teams`` is the set difference of
    two ``read_team_identity_rows`` snapshots; an empty set clears nothing.

    A team also flips verdicts on streams that name it through a sibling row
    (#1408): a school's hockey row answers to the football spelling of its
    name, so adding the hockey row can turn a cached failure on "UMass" into a
    match. The siblings of an added row are cleared too, and only those.
    """
    if not teams:
        return 0
    from teamarr.consumers.matching.team_matcher import _team_surfaces
    from teamarr.consumers.stream_match_cache import StreamMatchCache
    from teamarr.database.connection import get_db

    teams = set(teams) | sibling_rows(db_factory or get_db, teams)
    phrases: set[str] = set()
    codes: set[str] = set()
    for name, short_name, abbrev, league, sport in teams:
        team_phrases, team_codes = _team_surfaces((name, short_name, abbrev, None, league, sport))
        phrases |= team_phrases
        codes |= team_codes
    try:
        return StreamMatchCache(db_factory or get_db).clear_failed_naming(phrases, codes)
    except Exception as e:  # noqa: BLE001 — invalidation must never break a refresh
        logger.warning("[TEAM_CACHE] Could not clear cached failures by name: %s", e)
        return 0


def get_team_name_by_id(
    conn: Connection,
    provider_team_id: str,
    league: str,
    provider: str = "tsdb",
) -> str | None:
    """Get team name from provider team ID.

    Uses seeded/cached data instead of making API calls.
    This is critical for TSDB performance - avoids 2 API calls per lookup.

    Args:
        conn: Database connection
        provider_team_id: Team ID from the provider
        league: League slug to search in
        provider: Provider name (default 'tsdb')

    Returns:
        Team name if found, None otherwise
    """
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT team_name FROM team_cache
        WHERE provider_team_id = ? AND league = ? AND provider = ?
        """,
        (provider_team_id, league, provider),
    )
    row = cursor.fetchone()
    return row["team_name"] if row else None


def get_team_identity(
    conn: Connection,
    provider: str,
    provider_team_id: str,
    league: str,
) -> dict | None:
    """Look up canonical team identity from the cache.

    Returns the team_name / team_abbrev / team_short_name fields seeded by the
    cache refresh, which pull from each provider's `/teams` endpoint (where
    short_name and abbreviation are reliably populated). Used by the service
    layer to backfill events whose teams came from a degraded endpoint
    (e.g. ESPN's summary endpoint, which omits shortDisplayName).
    """
    cursor = conn.execute(
        """
        SELECT team_name, team_abbrev, team_short_name, logo_url
        FROM team_cache
        WHERE provider = ? AND provider_team_id = ? AND league = ?
        """,
        (provider, provider_team_id, league),
    )
    row = cursor.fetchone()
    if not row:
        return None
    return {
        "name": row["team_name"],
        "abbreviation": row["team_abbrev"],
        "short_name": row["team_short_name"],
        "logo_url": row["logo_url"],
    }


def get_team_leagues_from_cache(
    conn: Connection,
    provider: str,
    provider_team_id: str,
    sport: str,
) -> list[str]:
    """Get all leagues a team appears in from the cache for a given sport.

    Args:
        conn: Database connection
        provider: Provider name (e.g., 'espn')
        provider_team_id: Provider's team ID
        sport: Sport name

    Returns:
        List of distinct league codes
    """
    cursor = conn.execute(
        "SELECT DISTINCT league FROM team_cache WHERE provider = ? AND provider_team_id = ? AND sport = ?",  # noqa: E501
        (provider, provider_team_id, sport),
    )
    return [row["league"] for row in cursor.fetchall()]


def load_team_links(conn: Connection) -> list[tuple[str, str, str, str, str]]:
    """Every cached team as (provider, provider_team_id, team_name, league, sport).

    The provider's own id for each row, for the identity index (#1408). ESPN
    files one school under one id in every sport and changes only the short
    name between them ("UMass" in football, "Massachusetts" in hockey), so the
    id is what says two rows are the same team. An install or test table
    without the id columns simply contributes no links.
    """
    try:
        cursor = conn.execute(
            """
            SELECT DISTINCT provider, provider_team_id, team_name, league, sport
            FROM team_cache
            WHERE team_name IS NOT NULL AND team_name != ''
              AND provider IS NOT NULL AND provider_team_id IS NOT NULL
              AND provider_team_id != ''
            """
        )
    except sqlite3.OperationalError:
        return []
    return [
        (r["provider"], r["provider_team_id"], r["team_name"], r["league"], r["sport"])
        for r in cursor.fetchall()
    ]


def sibling_rows(
    db_factory, teams: "set[TeamIdentityRow] | list[TeamIdentityRow]"
) -> set[TeamIdentityRow]:
    """The cached teams that share a provider id with one of ``teams`` (#1408).

    Rows that are themselves in ``teams`` are left out: the caller already
    handles them.
    """
    wanted = set(teams)
    siblings: set[TeamIdentityRow] = set()
    try:
        with db_factory() as conn:
            for name, _short_name, _abbrev, league, sport in wanted:
                rows = conn.execute(
                    """
                    SELECT DISTINCT c.team_name, c.team_short_name, c.team_abbrev,
                                    c.league, c.sport
                    FROM team_cache c
                    JOIN team_cache a
                      ON a.provider = c.provider AND a.provider_team_id = c.provider_team_id
                    WHERE a.team_name = ? AND a.league = ? AND a.sport = ?
                    """,
                    (name, league, sport),
                ).fetchall()
                siblings.update(
                    (
                        r["team_name"],
                        r["team_short_name"],
                        r["team_abbrev"],
                        r["league"],
                        r["sport"],
                    )
                    for r in rows
                )
    except sqlite3.Error:
        return siblings
    return siblings - wanted


def load_team_identities(conn: Connection) -> list[tuple[str, str | None, str | None, str, str]]:
    """Every cached team as (name, short_name, abbrev, league, sport).

    Feeds the matcher's identity index (epic goax): resolving a stream side to
    the real teams that bear that name is what lets the matcher ask "do these
    two actually play each other?" instead of "does this string look close
    enough?". Deliberately unfiltered — the whole point is to see leagues the
    user has NOT configured, so an NHL stream can be recognised as NHL by an
    MLB-scoped source and rejected.
    """
    cursor = conn.execute(
        """
        SELECT DISTINCT team_name, team_short_name, team_abbrev, league, sport
        FROM team_cache
        WHERE team_name IS NOT NULL AND team_name != ''
        """
    )
    return [
        (r["team_name"], r["team_short_name"], r["team_abbrev"], r["league"], r["sport"])
        for r in cursor.fetchall()
    ]


def search_teams(
    conn: Connection,
    query: str,
    league: str | None = None,
    sport: str | None = None,
    limit: int = 50,
) -> list[dict]:
    """Search for teams in the cache by name.

    Matches against team_name (LIKE), team_abbrev (exact), and
    team_short_name (LIKE).

    Args:
        conn: Database connection
        query: Search query (case-insensitive)
        league: Optional league filter
        sport: Optional sport filter
        limit: Max results (default 50)

    Returns:
        List of matching team dicts
    """
    q_lower = query.lower().strip()

    sql = """
        SELECT team_name, team_abbrev, team_short_name, provider,
               provider_team_id, league, sport, logo_url
        FROM team_cache
        WHERE (LOWER(team_name) LIKE ?
               OR LOWER(team_abbrev) = ?
               OR LOWER(team_short_name) LIKE ?)
    """
    params: list = [f"%{q_lower}%", q_lower, f"%{q_lower}%"]

    if league:
        sql += " AND league = ?"
        params.append(league)
    if sport:
        sql += " AND sport = ?"
        params.append(sport)

    sql += " ORDER BY team_name LIMIT ?"
    params.append(limit)

    rows = conn.execute(sql, params).fetchall()
    return [
        {
            "name": row["team_name"],
            "abbrev": row["team_abbrev"],
            "short_name": row["team_short_name"],
            "provider": row["provider"],
            "team_id": row["provider_team_id"],
            "league": row["league"],
            "sport": row["sport"],
            "logo_url": row["logo_url"],
        }
        for row in rows
    ]


def list_sports(conn: Connection) -> dict[str, str]:
    """Get all sport codes and their display names.

    Args:
        conn: Database connection

    Returns:
        Dict mapping sport codes to display names
    """
    names = get_sport_display_names_from_db(conn)  # sport naming applied (#691)
    return dict(sorted(names.items(), key=lambda item: item[1]))


def get_league_teams(conn: Connection, league_slug: str) -> list[dict]:
    """Get all teams for a specific league from the cache.

    Args:
        conn: Database connection
        league_slug: League identifier (e.g., 'nfl', 'eng.1')

    Returns:
        List of team dicts
    """
    cursor = conn.execute(
        """
        SELECT id, team_name, team_abbrev, team_short_name, provider,
               provider_team_id, league, sport, logo_url
        FROM team_cache
        WHERE league = ?
        ORDER BY team_name
        """,
        (league_slug,),
    )
    return [
        {
            "id": row["id"],
            "team_name": row["team_name"],
            "team_abbrev": row["team_abbrev"],
            "team_short_name": row["team_short_name"],
            "provider": row["provider"],
            "provider_team_id": row["provider_team_id"],
            "league": row["league"],
            "sport": row["sport"],
            "logo_url": row["logo_url"],
        }
        for row in cursor.fetchall()
    ]


def get_team_leagues(conn: Connection, provider: str, provider_team_id: str) -> list[str]:
    """Get all leagues a team plays in (distinct league slugs).

    Args:
        conn: Database connection
        provider: Provider name ('espn' or 'tsdb')
        provider_team_id: Team ID from the provider

    Returns:
        List of distinct league slugs
    """
    cursor = conn.execute(
        """
        SELECT DISTINCT league
        FROM team_cache
        WHERE provider = ? AND provider_team_id = ?
        """,
        (provider, provider_team_id),
    )
    return [row["league"] for row in cursor.fetchall()]


def get_team_picker_leagues(conn: Connection) -> list[dict]:
    """Get all leagues from team_cache for the TeamPicker component.

    Returns unique leagues from team_cache with their sports.
    Leagues that exist in the configured leagues table sort first.

    Args:
        conn: Database connection

    Returns:
        List of league dicts with sport, provider, team_count, is_configured, name, logo_url
    """

    sport_display_names = get_sport_display_names_from_db(conn)

    cursor = conn.execute(
        """
        SELECT
            tc.league,
            tc.sport,
            tc.provider,
            COUNT(*) as team_count,
            CASE WHEN l.league_code IS NOT NULL THEN 1 ELSE 0 END as is_configured,
            COALESCE(l.display_name, lc.league_name, UPPER(tc.league)) as display_name,
            l.logo_url as configured_logo_url,
            lc.logo_url as cached_logo_url
        FROM team_cache tc
        LEFT JOIN leagues l ON l.league_code = tc.league
        LEFT JOIN league_cache lc ON lc.league_slug = tc.league
        GROUP BY tc.league, tc.sport, tc.provider
        ORDER BY
            is_configured DESC,
            tc.sport,
            display_name
        """
    )

    return [
        {
            "slug": row["league"],
            "sport": row["sport"],
            "sport_display_name": sport_display_names.get(row["sport"], row["sport"].title()),
            "provider": row["provider"],
            "team_count": row["team_count"],
            "is_configured": bool(row["is_configured"]),
            "name": row["display_name"],
            "logo_url": row["configured_logo_url"] or row["cached_logo_url"],
        }
        for row in cursor.fetchall()
    ]


def get_league_info(conn: Connection, league_slug: str) -> dict | None:
    """Get info for a specific league from team_cache.

    Args:
        conn: Database connection
        league_slug: League identifier (e.g., 'nfl', 'eng.1')

    Returns:
        League info dict or None if not found
    """
    row = conn.execute(
        """
        SELECT league, provider, sport, COUNT(*) as team_count
        FROM team_cache
        WHERE league = ?
        GROUP BY league, provider, sport
        """,
        (league_slug,),
    ).fetchone()

    if not row:
        return None

    # Get league name from league_cache if available
    league_name = league_slug.upper()
    name_row = conn.execute(
        "SELECT league_name FROM league_cache WHERE league_slug = ?",
        (league_slug,),
    ).fetchone()
    if name_row:
        league_name = name_row["league_name"]

    return {
        "slug": row["league"],
        "provider": row["provider"],
        "name": league_name,
        "sport": row["sport"],
        "team_count": row["team_count"],
    }


def load_label_surfaces(conn: Connection) -> list[str]:
    """Competition, sport and conference names, for extraction refinement (#799).

    The identity index strips provider junk from an extracted side only across
    a real boundary — punctuation, a digit — or when the bare words touching
    the team name are a label the app itself knows: a league's display name
    or alias ("EFL Championship"), a sport ("Soccer"), a conference from the
    provider group cache ("Big Ten"). Read from the tables that already hold
    them; a database without one of them (tests, a pre-#91 install) simply
    contributes fewer labels.
    """
    labels: list[str] = []
    queries = (
        "SELECT display_name, league_alias FROM leagues",
        "SELECT display_name FROM sports",
        "SELECT DISTINCT group_name, group_abbrev FROM provider_group_cache",
    )
    for query in queries:
        try:
            rows = conn.execute(query).fetchall()
        except sqlite3.OperationalError:
            continue
        for row in rows:
            labels.extend(value for value in tuple(row) if value)
    # Include provider sport aliases (e.g., "Ice Hockey", "Rugby League") so
    # extraction refinement recognizes them as sport boundaries even when the
    # sports table only stores the canonical display_name ("Hockey", #1299).
    from teamarr.core.sports import SPORT_ALIASES

    labels.extend(SPORT_ALIASES.keys())
    return labels
