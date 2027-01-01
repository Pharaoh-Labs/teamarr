"""Stream match cache for EPG generation optimization.

Caches successful stream-to-event matches to avoid expensive matching
on every EPG generation run.

Fingerprint = hash(group_id + stream_id + stream_name)
When stream name changes, fingerprint changes -> fresh match occurs.

Usage:
    cache = StreamMatchCache(get_db)

    # Check cache before matching
    cached = cache.get(group_id, stream_id, stream_name)
    if cached:
        event_id, league, cached_data = cached
        # Use cached match, refresh dynamic fields only
    else:
        # Do full matching
        event = match_stream(stream_name)
        # Cache the result
        cache.set(group_id, stream_id, stream_name, event.id, league, event_data)
"""

import hashlib
import json
import logging
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from teamarr.core import Event
from teamarr.utilities.fuzzy_match import normalize_text

logger = logging.getLogger(__name__)


def compute_fingerprint(group_id: int, stream_id: int, stream_name: str) -> str:
    """Compute SHA256 fingerprint for cache lookup.

    Args:
        group_id: Event group ID
        stream_id: Stream ID from provider
        stream_name: Exact stream name

    Returns:
        16-character hex hash
    """
    key = f"{group_id}:{stream_id}:{stream_name}"
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def _names_a_surface(stream_name: str, phrases: set[str], codes: set[str]) -> bool:
    """Whether a stream name carries one of the surfaces, whole-word (#1153)."""
    if not stream_name:
        return False
    if phrases:
        padded = f" {normalize_text(stream_name)} "
        if any(f" {phrase} " in padded for phrase in phrases):
            return True
    if codes:
        for token in stream_name.split():
            if token.isalpha() and token.isupper() and 2 <= len(token) <= 5:
                if normalize_text(token) in codes:
                    return True
    return False


@dataclass
class StreamCacheEntry:
    """Cached match result."""

    event_id: str
    league: str
    cached_data: dict[str, Any]
    match_method: str | None = None
    user_corrected: bool = False


# Sentinel values for non-event cache entries
FAILED_MATCH_EVENT_ID = "__FAILED__"
# A user-selected skip is a pinned decision, unlike a transient failed match.
USER_SKIPPED_EVENT_ID = "__SKIPPED__"


class StreamMatchCache:
    """Manages stream fingerprint cache for EPG optimization.

    Stores successful stream-to-event matches with static event data.
    Dynamic fields (scores, status) are refreshed from API on each run.

    Features:
    - Match method tracking (alias, pattern, fuzzy, keyword)
    - User-corrected matches (pinned, never auto-purged)
    - Failed match caching (short TTL, user can override)
    """

    # Purge algorithmic entries not seen in this many generations
    PURGE_AFTER_GENERATIONS = 5

    # Purge failed match entries more aggressively
    PURGE_FAILED_AFTER_GENERATIONS = 2

    def __init__(self, get_connection: Callable):
        """Initialize cache with database connection factory.

        Args:
            get_connection: Function that returns a database connection
        """
        self._get_connection = get_connection
        self._session_conn = None
        self._stats = {
            "hits": 0,
            "misses": 0,
            "sets": 0,
            "purged": 0,
            "failed_cached": 0,
            "user_corrections": 0,
        }

    @contextmanager
    def session(self):
        """Reuse a single connection for a batch of cache operations.

        The matcher does 2-3 cache round-trips per stream; without this each
        one opens a fresh SQLite connection (+3 PRAGMAs). Writes commit once
        at session end (the factory's context exit). Not re-entrant and not
        thread-safe — the match loop runs on one thread.
        """
        with self._get_connection() as conn:
            self._session_conn = conn
            try:
                yield
            finally:
                self._session_conn = None

    def _commit(self, conn) -> None:
        """Commit this write, unless a session is batching them.

        ``session()`` pins one connection so a batch of cache operations shares
        it, and its context exit commits once. Every write method still called
        ``conn.commit()`` itself, so the batching only ever saved the connection
        setup — never the fsync. On a run that matches a couple of thousand
        streams that is a couple of thousand fsyncs, and on network-backed
        storage (the usual Kubernetes/NAS deployment) an fsync costs far more
        than the write it durably commits; it profiled as the single largest
        cost in the match phase (#742).

        Losing an uncommitted tail to a crash is acceptable here in a way it
        would not be elsewhere: this table is a cache, every entry is
        re-derivable by matching again, and a session that ends normally — the
        only way the match loop ends — commits.
        """
        if self._session_conn is None:
            conn.commit()

    @contextmanager
    def _conn(self):
        """Yield the session connection if one is pinned, else a fresh one."""
        if self._session_conn is not None:
            yield self._session_conn
        else:
            with self._get_connection() as conn:
                yield conn

    def get(
        self,
        group_id: int,
        stream_id: int,
        stream_name: str,
        include_failed: bool = False,
    ) -> StreamCacheEntry | None:
        """Look up cached match for a stream.

        Args:
            group_id: Event group ID
            stream_id: Stream ID
            stream_name: Exact stream name
            include_failed: If True, return failed match cache entries too

        Returns:
            StreamCacheEntry if found, None otherwise
        """
        fingerprint = compute_fingerprint(group_id, stream_id, stream_name)

        with self._conn() as conn:
            cursor = conn.execute(
                """
                SELECT event_id, league, cached_event_data, match_method, user_corrected
                FROM stream_match_cache
                WHERE fingerprint = ?
                """,
                (fingerprint,),
            )
            row = cursor.fetchone()

            if row:
                # Skip failed matches unless explicitly requested
                if row["event_id"] == FAILED_MATCH_EVENT_ID and not include_failed:
                    self._stats["misses"] += 1
                    return None

                self._stats["hits"] += 1
                logger.debug(
                    "[STREAM_CACHE_HIT] stream_id=%d event_id=%s", stream_id, row["event_id"]
                )

                # Parse cached_event_data if present
                cached_data = {}
                if row["cached_event_data"]:
                    try:
                        cached_data = json.loads(row["cached_event_data"])
                    except json.JSONDecodeError:
                        cached_data = {}

                return StreamCacheEntry(
                    event_id=row["event_id"],
                    league=row["league"],
                    cached_data=cached_data,
                    match_method=row["match_method"],
                    user_corrected=bool(row["user_corrected"]),
                )

            self._stats["misses"] += 1
            return None

    def is_user_corrected(
        self,
        group_id: int,
        stream_id: int,
        stream_name: str,
    ) -> bool:
        """Check if stream has a user-corrected match.

        User corrections are "pinned" and should take precedence.
        """
        entry = self.get(group_id, stream_id, stream_name, include_failed=True)
        return entry is not None and entry.user_corrected

    def is_failed_cached(
        self,
        group_id: int,
        stream_id: int,
        stream_name: str,
    ) -> bool:
        """Check if stream has a cached failed match."""
        entry = self.get(group_id, stream_id, stream_name, include_failed=True)
        return entry is not None and entry.event_id == FAILED_MATCH_EVENT_ID

    def set(
        self,
        group_id: int,
        stream_id: int,
        stream_name: str,
        event_id: str,
        league: str,
        cached_data: dict[str, Any],
        generation: int,
        match_method: str | None = None,
    ) -> bool:
        """Cache a successful stream-to-event match.

        Args:
            group_id: Event group ID
            stream_id: Stream ID
            stream_name: Exact stream name
            event_id: Matched event ID
            league: Detected league code
            cached_data: Dict with static event data for template vars
            generation: Current EPG generation counter
            match_method: How the match was made (alias, pattern, fuzzy, etc.)

        Returns:
            True if cached successfully
        """
        fingerprint = compute_fingerprint(group_id, stream_id, stream_name)
        cached_json = json.dumps(cached_data, default=_json_serializer)

        try:
            with self._conn() as conn:
                conn.execute(
                    """
                    INSERT INTO stream_match_cache
                        (fingerprint, group_id, stream_id, stream_name,
                         event_id, league, cached_event_data, last_seen_generation,
                         match_method, user_corrected,
                         created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    ON CONFLICT (fingerprint)
                    DO UPDATE SET
                        event_id = excluded.event_id,
                        league = excluded.league,
                        cached_event_data = excluded.cached_event_data,
                        last_seen_generation = excluded.last_seen_generation,
                        match_method = excluded.match_method,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE user_corrected = 0  -- Don't overwrite user corrections
                    """,
                    (
                        fingerprint,
                        group_id,
                        stream_id,
                        stream_name,
                        event_id,
                        league,
                        cached_json,
                        generation,
                        match_method,
                    ),
                )
                self._commit(conn)
                self._stats["sets"] += 1
                logger.debug(
                    "[STREAM_CACHE_SET] stream_id=%d event_id=%s method=%s",
                    stream_id,
                    event_id,
                    match_method,
                )
                return True
        except sqlite3.Error as e:
            logger.error("[STREAM_CACHE_ERROR] Set failed: %s", e)
            return False

    def set_failed(
        self,
        group_id: int,
        stream_id: int,
        stream_name: str,
        generation: int,
        reason: str | None = None,
        target_date: str | None = None,
    ) -> bool:
        """Cache a failed match attempt.

        Failed matches are cached with a shorter TTL
        (``PURGE_FAILED_AFTER_GENERATIONS``) to avoid re-attempting expensive
        matching every run for streams that never match.

        ``reason`` is stored so a cache hit can report the SAME
        ``FailedReason`` the real attempt produced (#754). Without it a hit
        would flatten every cached failure to one generic verdict and quietly
        wreck the failure taxonomy the UI reads — the same trap #747 hit with
        FIXTURE_NOT_IN_LEAGUE.

        Args:
            group_id: Event group ID
            stream_id: Stream ID
            stream_name: Exact stream name
            generation: Current EPG generation counter
            reason: The FailedReason value this attempt produced
            target_date: Optional ISO date string when the failure depends on
                the day's search window (e.g. NO_EVENT_FOUND, #1264)

        Returns:
            True if cached successfully
        """
        fingerprint = compute_fingerprint(group_id, stream_id, stream_name)
        payload: dict[str, Any] = {}
        if reason:
            payload["failed_reason"] = reason
        if target_date:
            payload["target_date"] = target_date
        failed_payload = json.dumps(payload) if payload else None

        try:
            with self._conn() as conn:
                conn.execute(
                    """
                    INSERT INTO stream_match_cache
                        (fingerprint, group_id, stream_id, stream_name,
                         event_id, league, cached_event_data, last_seen_generation,
                         match_method, user_corrected,
                         created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, '', ?, ?, 'no_match', 0,
                            CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    ON CONFLICT (fingerprint)
                    DO UPDATE SET
                        cached_event_data = excluded.cached_event_data,
                        last_seen_generation = excluded.last_seen_generation,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE user_corrected = 0  -- Don't overwrite user corrections
                    """,
                    (
                        fingerprint,
                        group_id,
                        stream_id,
                        stream_name,
                        FAILED_MATCH_EVENT_ID,
                        failed_payload,
                        generation,
                    ),
                )
                self._commit(conn)
                self._stats["failed_cached"] += 1
                logger.debug("[STREAM_CACHE_FAILED] stream_id=%d (no match)", stream_id)
                return True
        except sqlite3.Error as e:
            logger.error("[STREAM_CACHE_ERROR] Set failed match: %s", e)
            return False

    def set_user_correction(
        self,
        group_id: int,
        stream_id: int,
        stream_name: str,
        event_id: str | None,
        league: str | None,
        cached_data: dict[str, Any],
    ) -> bool:
        """Set a user-corrected match (pinned, never auto-purged).

        Args:
            group_id: Event group ID
            stream_id: Stream ID
            stream_name: Exact stream name
            event_id: Correct event ID, or None when the user explicitly skips
                the stream
            league: Correct league code
            cached_data: Event data for template vars

        Returns:
            True if saved successfully
        """
        fingerprint = compute_fingerprint(group_id, stream_id, stream_name)
        # SQLite NULL was previously used for skips.  The matcher could not
        # reconstruct an event from it and deleted the correction before
        # rematching.  Store a durable, explicit value instead.
        event_id = event_id if event_id is not None else USER_SKIPPED_EVENT_ID
        league = league or USER_SKIPPED_EVENT_ID
        cached_json = json.dumps(cached_data, default=_json_serializer)

        try:
            with self._conn() as conn:
                conn.execute(
                    """
                    INSERT INTO stream_match_cache
                        (fingerprint, group_id, stream_id, stream_name,
                         event_id, league, cached_event_data, last_seen_generation,
                         match_method, user_corrected, corrected_at,
                         created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'user_corrected', 1, CURRENT_TIMESTAMP,
                            CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    ON CONFLICT (fingerprint)
                    DO UPDATE SET
                        event_id = excluded.event_id,
                        league = excluded.league,
                        cached_event_data = excluded.cached_event_data,
                        match_method = 'user_corrected',
                        user_corrected = 1,
                        corrected_at = CURRENT_TIMESTAMP,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (
                        fingerprint,
                        group_id,
                        stream_id,
                        stream_name,
                        event_id,
                        league,
                        cached_json,
                    ),
                )
                self._commit(conn)
                self._stats["user_corrections"] += 1
                logger.info(
                    "[STREAM_CACHE_CORRECTED] stream_id=%d event_id=%s", stream_id, event_id
                )
                return True
        except sqlite3.Error as e:
            logger.error("[STREAM_CACHE_ERROR] Set user correction: %s", e)
            return False

    def remove_user_correction(
        self,
        group_id: int,
        stream_id: int,
        stream_name: str,
    ) -> bool:
        """Remove a user correction, allowing re-matching.

        Returns:
            True if removed successfully
        """
        fingerprint = compute_fingerprint(group_id, stream_id, stream_name)

        try:
            with self._conn() as conn:
                cursor = conn.execute(
                    """
                    DELETE FROM stream_match_cache
                    WHERE fingerprint = ? AND user_corrected = 1
                    """,
                    (fingerprint,),
                )
                self._commit(conn)
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.warning("[STREAM_CACHE_ERROR] Remove user correction: %s", e)
            return False

    def touch(
        self,
        group_id: int,
        stream_id: int,
        stream_name: str,
        generation: int,
    ) -> bool:
        """Update last_seen_generation for a cached entry.

        Call this when using a cached match to keep it fresh.

        Args:
            group_id: Event group ID
            stream_id: Stream ID
            stream_name: Exact stream name
            generation: Current EPG generation counter

        Returns:
            True if updated
        """
        fingerprint = compute_fingerprint(group_id, stream_id, stream_name)

        try:
            with self._conn() as conn:
                cursor = conn.execute(
                    """
                    UPDATE stream_match_cache
                    SET last_seen_generation = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE fingerprint = ?
                    """,
                    (generation, fingerprint),
                )
                self._commit(conn)
                return cursor.rowcount > 0
        except sqlite3.Error as e:
            logger.warning("[STREAM_CACHE_ERROR] Touch failed: %s", e)
            return False

    def purge_stale(self, current_generation: int) -> int:
        """Remove stale entries not seen recently.

        User-corrected entries are never purged (they are pinned).
        Failed matches have a shorter TTL than successful matches.

        Args:
            current_generation: Current EPG generation counter

        Returns:
            Number of entries purged
        """
        purged_total = 0

        try:
            with self._conn() as conn:
                # Purge stale failed matches (shorter TTL)
                # Never purge user corrections
                failed_threshold = current_generation - self.PURGE_FAILED_AFTER_GENERATIONS
                if failed_threshold >= 0:
                    cursor = conn.execute(
                        """
                        DELETE FROM stream_match_cache
                        WHERE last_seen_generation < ?
                          AND event_id = ?
                          AND user_corrected = 0
                        """,
                        (failed_threshold, FAILED_MATCH_EVENT_ID),
                    )
                    failed_purged = cursor.rowcount
                    if failed_purged > 0:
                        logger.debug("[STREAM_CACHE_PURGE] Removed %d stale failed", failed_purged)
                    purged_total += failed_purged

                # Purge stale successful matches (normal TTL)
                # Never purge user corrections
                success_threshold = current_generation - self.PURGE_AFTER_GENERATIONS
                if success_threshold >= 0:
                    cursor = conn.execute(
                        """
                        DELETE FROM stream_match_cache
                        WHERE last_seen_generation < ?
                          AND event_id != ?
                          AND user_corrected = 0
                        """,
                        (success_threshold, FAILED_MATCH_EVENT_ID),
                    )
                    success_purged = cursor.rowcount
                    if success_purged > 0:
                        logger.debug(
                            "[STREAM_CACHE_PURGE] Removed %d stale successful", success_purged
                        )
                    purged_total += success_purged

                self._commit(conn)

                if purged_total > 0:
                    self._stats["purged"] += purged_total
                    logger.info("[STREAM_CACHE_PURGE] Removed %d total stale entries", purged_total)

                return purged_total
        except sqlite3.Error as e:
            logger.warning("[STREAM_CACHE_ERROR] Purge failed: %s", e)
            return 0

    def delete(
        self,
        group_id: int,
        stream_id: int,
        stream_name: str,
        *,
        failed_only: bool = False,
    ) -> bool:
        """Delete a single cache entry.

        Use when a cached match is no longer valid (e.g., event became final).

        Args:
            group_id: Event group ID
            stream_id: Stream ID
            stream_name: Exact stream name
            failed_only: Preserve successful matches and user corrections.

        Returns:
            True if entry was deleted
        """
        fingerprint = compute_fingerprint(group_id, stream_id, stream_name)

        query = "DELETE FROM stream_match_cache WHERE fingerprint = ?"
        params = (fingerprint,)
        if failed_only:
            query += " AND event_id = ? AND user_corrected = 0"
            params += (FAILED_MATCH_EVENT_ID,)
        try:
            with self._conn() as conn:
                cursor = conn.execute(query, params)
                self._commit(conn)
                deleted = cursor.rowcount > 0
                if deleted:
                    logger.debug("[STREAM_CACHE_DELETE] stream_id=%d", stream_id)
                return deleted
        except sqlite3.Error as e:
            logger.warning("[STREAM_CACHE_ERROR] Delete failed: %s", e)
            return False

    def user_skipped_fingerprints(self, group_id: int) -> "set[str]":
        """Fingerprints of the streams a user skipped in a group (#869).

        One query per batch instead of one per stream: the matcher asks this
        once and checks membership before it routes anything. Rows written by
        older versions carry a NULL event id; both forms count.
        """
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    """
                    SELECT fingerprint FROM stream_match_cache
                    WHERE group_id = ? AND user_corrected = 1
                      AND (event_id IS NULL OR event_id = ?)
                    """,
                    (group_id, USER_SKIPPED_EVENT_ID),
                ).fetchall()
        except sqlite3.Error as e:
            logger.warning("[STREAM_CACHE_ERROR] Skip lookup failed: %s", e)
            return set()
        return {row["fingerprint"] for row in rows}

    def clear_failed(self, conn: sqlite3.Connection | None = None) -> int:
        """Drop every cached FAILURE, leaving successes and pins untouched (#757).

        Cached failures are derived from team identity, aliases and league
        membership, so any change to those invalidates them — and the way it
        fails is silent: the stale verdict short-circuits before the newly-fixed
        logic ever runs, so a user who adds an alias sees nothing happen and
        reasonably concludes the fix did not work.

        Successful matches are deliberately kept: they are validated on read,
        and clearing them would throw away the bulk of the cache for no
        correctness gain. User corrections are pinned and never cleared.

        A caller that is already inside a write transaction passes its own
        ``conn`` (#1197): the delete then rides that transaction and commits
        with it. Opening a second connection from inside one is not an option —
        the first holds the write lock, so the second waits out ``busy_timeout``
        and fails with "database is locked", and the clear silently never
        happens.

        Returns:
            Number of entries cleared
        """
        try:
            if conn is not None:
                return self._clear_failed_on(conn, commit=False)
            with self._conn() as own:
                return self._clear_failed_on(own, commit=True)
        except sqlite3.Error as e:
            logger.warning("[STREAM_CACHE_ERROR] Clear failed entries: %s", e)
            return 0

    def clear_group_verdicts(self, group_id: int, conn: sqlite3.Connection) -> int:
        """Drop one source's cached matches and failures, keeping the user's picks.

        For a change to how the source's stream names are READ (#1429, the
        day/month switch): every cached verdict was reached under the other
        reading, and a cached "no event found" or a match to an event on
        today's slate would replay it for the rest of the day. The delete
        rides the caller's transaction, for the reason `clear_failed` gives.
        """
        try:
            cursor = conn.execute(
                "DELETE FROM stream_match_cache WHERE group_id = ? AND user_corrected = 0",
                (group_id,),
            )
        except sqlite3.Error as e:
            logger.warning("[STREAM_CACHE_ERROR] Clear group verdicts failed: %s", e)
            return 0
        if cursor.rowcount:
            logger.info(
                "[STREAM_CACHE] Cleared %d cached verdict(s) for source %d after a setting change",
                cursor.rowcount,
                group_id,
            )
        return cursor.rowcount

    def _clear_failed_on(self, conn: sqlite3.Connection, *, commit: bool) -> int:
        cursor = conn.execute(
            """
            DELETE FROM stream_match_cache
            WHERE event_id = ? AND user_corrected = 0
            """,
            (FAILED_MATCH_EVENT_ID,),
        )
        cleared = cursor.rowcount
        if commit:
            self._commit(conn)
        if cleared:
            logger.info(
                "[STREAM_CACHE] Cleared %d cached failure(s) after a config change",
                cleared,
            )
        return cleared

    def clear_failed_naming(self, phrases: "Iterable[str]", codes: "Iterable[str]" = ()) -> int:
        """Drop the cached FAILURES whose stream name carries one of these surfaces (#1153).

        The schedule-taught lesson (#912) used to call ``clear_failed`` — every
        failed row — whenever any competitor was taught for the first time in
        the process. A restart re-teaches the whole schedule as news, and a
        tournament's daily draw brings new names every day, so on a real
        install the ~2,000 cached failures were wiped every two or three runs
        and re-scored from scratch each time. A newly taught team can only
        flip a verdict on a stream that could name it, so only those rows go.

        ``phrases`` are normalized whole-word surfaces (full name, short name,
        location, leading runs of the full name); ``codes`` are normalized
        abbreviations, honoured only where the stream writes them as codes —
        upper-case 2–5 letter tokens, the #799 rule — so DAY the code never
        matches "Day 1". User corrections are pinned and never cleared;
        successes are validated on read and left alone.

        Returns:
            Number of entries cleared
        """
        wanted = {p for p in (ph.strip() for ph in phrases) if p}
        wanted_codes = {c for c in (cd.strip() for cd in codes) if c}
        if not wanted and not wanted_codes:
            return 0
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    """
                    SELECT fingerprint, stream_name
                    FROM stream_match_cache
                    WHERE event_id = ? AND user_corrected = 0
                    """,
                    (FAILED_MATCH_EVENT_ID,),
                ).fetchall()
                doomed = [
                    row["fingerprint"]
                    for row in rows
                    if _names_a_surface(row["stream_name"], wanted, wanted_codes)
                ]
                for start in range(0, len(doomed), 500):
                    chunk = doomed[start : start + 500]
                    marks = ",".join("?" * len(chunk))
                    conn.execute(
                        f"DELETE FROM stream_match_cache WHERE fingerprint IN ({marks})",  # noqa: S608 — placeholders only
                        chunk,
                    )
                self._commit(conn)
                if doomed:
                    logger.info(
                        "[STREAM_CACHE] Cleared %d of %d cached failure(s) naming a newly "
                        "taught team",
                        len(doomed),
                        len(rows),
                    )
                return len(doomed)
        except sqlite3.Error as e:
            logger.warning("[STREAM_CACHE_ERROR] Clear failed entries by name: %s", e)
            return 0

    def clear_group(self, group_id: int) -> int:
        """Clear all cache entries for a specific group.

        Useful when group settings change significantly.

        Args:
            group_id: Event group ID to clear

        Returns:
            Number of entries cleared
        """
        try:
            with self._conn() as conn:
                cursor = conn.execute(
                    "DELETE FROM stream_match_cache WHERE group_id = ?",
                    (group_id,),
                )
                cleared = cursor.rowcount
                self._commit(conn)
                logger.info("[STREAM_CACHE_CLEAR] group=%d entries=%d", group_id, cleared)
                return cleared
        except sqlite3.Error as e:
            logger.warning("[STREAM_CACHE_ERROR] Clear group failed: %s", e)
            return 0

    def clear_all(self) -> int:
        """Clear entire cache.

        Returns:
            Number of entries cleared
        """
        try:
            with self._conn() as conn:
                cursor = conn.execute("DELETE FROM stream_match_cache")
                cleared = cursor.rowcount
                self._commit(conn)
                logger.info("[STREAM_CACHE_CLEAR] All entries cleared: %d", cleared)
                return cleared
        except sqlite3.Error as e:
            logger.warning("[STREAM_CACHE_ERROR] Clear all failed: %s", e)
            return 0

    def get_stats(self) -> dict[str, int]:
        """Get cache statistics for this session."""
        return self._stats.copy()

    def get_size(self) -> int:
        """Get total number of cached entries."""
        with self._conn() as conn:
            cursor = conn.execute("SELECT COUNT(*) FROM stream_match_cache")
            return cursor.fetchone()[0]


class NullStreamMatchCache(StreamMatchCache):
    """A match cache that remembers nothing, for matching with no side effects.

    Source discovery (#997) runs the real matcher over M3U groups that are not
    sources. Those streams belong to no source, so nothing about them may be
    read from or written to the cache: every lookup misses and every write is
    dropped. The one call that still reaches the real table is
    ``clear_failed_naming`` — the matcher clears the cached failures that name
    a team the schedule just taught it (#912, scoped in #1153), and that
    invalidation is owed to the real cache no matter which matcher instance
    did the learning.
    """

    @contextmanager
    def session(self):
        yield

    def get(self, *args, **kwargs) -> StreamCacheEntry | None:
        return None

    def is_user_corrected(self, *args, **kwargs) -> bool:
        return False

    def is_failed_cached(self, *args, **kwargs) -> bool:
        return False

    def set(self, *args, **kwargs) -> bool:
        return False

    def set_failed(self, *args, **kwargs) -> bool:
        return False

    def touch(self, *args, **kwargs) -> bool:
        return False

    def purge_stale(self, current_generation: int) -> int:
        return 0

    def delete(self, *args, **kwargs) -> bool:
        return False

    def user_skipped_fingerprints(self, group_id: int) -> "set[str]":
        return set()


def clear_group_match_data(get_db: Callable, group_id: int) -> tuple[int, int]:
    """Clear both the stream match cache and cached stream stats for one group.

    These are two halves of one intent ("redo this group from scratch on the next
    run"), so they live together here: a caller can't clear one and forget the
    other.

    Returns:
        (match_cache_entries_cleared, stream_stats_rows_cleared)
    """
    from teamarr.database.channels.streams import clear_stream_stats

    entries_cleared = StreamMatchCache(get_db).clear_group(group_id)
    with get_db() as conn:
        stats_cleared = clear_stream_stats(conn, group_id)
    return entries_cleared, stats_cleared


def clear_all_match_data(get_db: Callable) -> tuple[int, int]:
    """Clear the entire stream match cache and all cached stream stats.

    Returns:
        (match_cache_entries_cleared, stream_stats_rows_cleared)
    """
    from teamarr.database.channels.streams import clear_stream_stats

    entries_cleared = StreamMatchCache(get_db).clear_all()
    with get_db() as conn:
        stats_cleared = clear_stream_stats(conn)
    return entries_cleared, stats_cleared


def get_generation_counter(get_connection: Callable) -> int:
    """Get current EPG generation counter from settings."""
    try:
        with get_connection() as conn:
            cursor = conn.execute("SELECT epg_generation_counter FROM settings WHERE id = 1")
            row = cursor.fetchone()
            return row["epg_generation_counter"] if row else 0
    except sqlite3.Error:
        return 0


def increment_generation_counter(get_connection: Callable) -> int:
    """Increment and return the new EPG generation counter.

    Uses BEGIN EXCLUSIVE to ensure atomic UPDATE + SELECT.
    This prevents race conditions when multiple processes run EPG generation.
    """
    with get_connection() as conn:
        # Use exclusive transaction to ensure atomicity
        conn.execute("BEGIN EXCLUSIVE")
        try:
            conn.execute(
                """
                UPDATE settings
                SET epg_generation_counter = COALESCE(epg_generation_counter, 0) + 1
                WHERE id = 1
                """
            )
            cursor = conn.execute("SELECT epg_generation_counter FROM settings WHERE id = 1")
            row = cursor.fetchone()
            new_value = row["epg_generation_counter"] if row else 1
            conn.commit()
            logger.debug("[GENERATION] Counter incremented to %d", new_value)
            return new_value
        except Exception:
            conn.rollback()
            raise


def event_to_cache_data(event: Event) -> dict[str, Any]:
    """Convert Event to cacheable dict with static fields.

    Dynamic fields (scores, status) should be refreshed on each run
    via the single event endpoint.

    Args:
        event: Event to convert

    Returns:
        Dict suitable for JSON serialization
    """
    return asdict(event)


def _json_serializer(obj: Any) -> Any:
    """JSON serializer for datetime objects."""
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj)} is not JSON serializable")
