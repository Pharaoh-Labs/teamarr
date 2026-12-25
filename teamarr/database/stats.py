"""Stats database operations.

Provides CRUD for processing_runs and stats_snapshots tables.
Centralized stats tracking for all processing operations.
"""

import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from sqlite3 import Connection
from typing import Literal

from teamarr.utilities.tz import now_utc, parse_db_timestamp, to_db_utc

logger = logging.getLogger(__name__)


# =============================================================================
# TYPES
# =============================================================================

# One generation, one row (#645). Groups no longer get their own sub-run rows;
# their breakdown lives in the full_epg row's extra_metrics["groups"].
RunType = Literal["full_epg"]
RunStatus = Literal["running", "completed", "failed", "partial", "cancelled"]


@dataclass
class ProcessingRun:
    """A processing run record."""

    id: int | None = None
    run_type: RunType = "full_epg"
    run_id: str | None = None
    group_id: int | None = None
    team_id: int | None = None

    started_at: datetime | None = field(default_factory=now_utc)
    completed_at: datetime | None = None
    duration_ms: int | None = None
    status: RunStatus = "running"
    error_message: str | None = None

    # Stream metrics
    streams_fetched: int = 0
    streams_matched: int = 0
    streams_unmatched: int = 0
    streams_cached: int = 0

    # Channel metrics
    channels_created: int = 0
    channels_updated: int = 0
    channels_deleted: int = 0
    channels_skipped: int = 0
    channels_errors: int = 0
    channels_active: int = 0  # Total active managed channels at end of run

    # Programme metrics
    programmes_total: int = 0
    programmes_events: int = 0
    programmes_pregame: int = 0
    programmes_postgame: int = 0
    programmes_idle: int = 0

    xmltv_size_bytes: int = 0

    # Extensible metrics
    extra_metrics: dict = field(default_factory=dict)

    def complete(self, status: RunStatus = "completed", error: str | None = None):
        """Mark run as complete and calculate duration."""
        self.completed_at = now_utc()
        self.status = status
        self.error_message = error
        if self.started_at:
            delta = self.completed_at - self.started_at
            self.duration_ms = int(delta.total_seconds() * 1000)

    def to_dict(self) -> dict:
        """Convert to dict for JSON serialization."""
        return {
            "id": self.id,
            "run_type": self.run_type,
            "run_id": self.run_id,
            "group_id": self.group_id,
            "team_id": self.team_id,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "duration_ms": self.duration_ms,
            "status": self.status,
            "error_message": self.error_message,
            "streams": {
                "fetched": self.streams_fetched,
                "matched": self.streams_matched,
                "unmatched": self.streams_unmatched,
                "cached": self.streams_cached,
            },
            "channels": {
                "created": self.channels_created,
                "updated": self.channels_updated,
                "deleted": self.channels_deleted,
                "skipped": self.channels_skipped,
                "active": self.channels_active,
                "errors": self.channels_errors,
            },
            "programmes": {
                "total": self.programmes_total,
                "events": self.programmes_events,
                "pregame": self.programmes_pregame,
                "postgame": self.programmes_postgame,
                "idle": self.programmes_idle,
            },
            "xmltv_size_bytes": self.xmltv_size_bytes,
            "extra_metrics": self.extra_metrics,
        }


@dataclass
class StatsSnapshot:
    """Aggregate stats snapshot."""

    id: int | None = None
    snapshot_type: str = "daily"
    period_start: datetime = field(default_factory=now_utc)
    period_end: datetime = field(default_factory=now_utc)

    total_runs: int = 0
    successful_runs: int = 0
    failed_runs: int = 0

    total_streams_matched: int = 0
    total_streams_unmatched: int = 0
    total_channels_created: int = 0
    total_programmes_generated: int = 0

    programmes_by_type: dict = field(default_factory=dict)

    avg_duration_ms: int = 0
    max_duration_ms: int = 0

    extra_stats: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        """Convert to dict for JSON serialization."""
        return {
            "id": self.id,
            "snapshot_type": self.snapshot_type,
            "period_start": self.period_start.isoformat() if self.period_start else None,
            "period_end": self.period_end.isoformat() if self.period_end else None,
            "total_runs": self.total_runs,
            "successful_runs": self.successful_runs,
            "failed_runs": self.failed_runs,
            "total_streams_matched": self.total_streams_matched,
            "total_streams_unmatched": self.total_streams_unmatched,
            "total_channels_created": self.total_channels_created,
            "total_programmes_generated": self.total_programmes_generated,
            "programmes_by_type": self.programmes_by_type,
            "avg_duration_ms": self.avg_duration_ms,
            "max_duration_ms": self.max_duration_ms,
            "extra_stats": self.extra_stats,
        }


# =============================================================================
# PROCESSING RUNS CRUD
# =============================================================================


def create_run(
    conn: Connection,
    run_type: RunType,
    group_id: int | None = None,
    team_id: int | None = None,
) -> ProcessingRun:
    """Create a new processing run record.

    Returns a ProcessingRun with the database ID set.
    Call save_run() after processing to persist metrics.
    """
    run = ProcessingRun(
        run_type=run_type,
        run_id=str(uuid.uuid4()),
        group_id=group_id,
        team_id=team_id,
        started_at=now_utc(),
    )
    assert run.started_at is not None  # just set above

    cursor = conn.execute(
        """
        INSERT INTO processing_runs (
            run_type, run_id, group_id, team_id,
            started_at, status
        ) VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            run.run_type,
            run.run_id,
            run.group_id,
            run.team_id,
            # SQLite-canonical UTC so `started_at > datetime('now', ...)` guards
            # and comparisons against created_at stay plain string comparisons
            to_db_utc(run.started_at),
            run.status,
        ),
    )
    run.id = cursor.lastrowid
    conn.commit()

    return run


def save_run(conn: Connection, run: ProcessingRun) -> None:
    """Save/update a processing run with all metrics."""
    if run.id is None:
        raise ValueError("Run must have an ID (call create_run first)")

    conn.execute(
        """
        UPDATE processing_runs SET
            completed_at = ?,
            duration_ms = ?,
            status = ?,
            error_message = ?,
            streams_fetched = ?,
            streams_matched = ?,
            streams_unmatched = ?,
            streams_cached = ?,
            channels_created = ?,
            channels_updated = ?,
            channels_deleted = ?,
            channels_skipped = ?,
            channels_errors = ?,
            channels_active = ?,
            programmes_total = ?,
            programmes_events = ?,
            programmes_pregame = ?,
            programmes_postgame = ?,
            programmes_idle = ?,
            xmltv_size_bytes = ?,
            extra_metrics = ?
        WHERE id = ?
        """,
        (
            to_db_utc(run.completed_at),
            run.duration_ms,
            run.status,
            run.error_message,
            run.streams_fetched,
            run.streams_matched,
            run.streams_unmatched,
            run.streams_cached,
            run.channels_created,
            run.channels_updated,
            run.channels_deleted,
            run.channels_skipped,
            run.channels_errors,
            run.channels_active,
            run.programmes_total,
            run.programmes_events,
            run.programmes_pregame,
            run.programmes_postgame,
            run.programmes_idle,
            run.xmltv_size_bytes,
            json.dumps(run.extra_metrics),
            run.id,
        ),
    )
    conn.commit()


def get_run(conn: Connection, run_id: int) -> ProcessingRun | None:
    """Get a processing run by ID."""
    row = conn.execute("SELECT * FROM processing_runs WHERE id = ?", (run_id,)).fetchone()

    if not row:
        return None

    return _row_to_run(dict(row))


def get_recent_runs(
    conn: Connection,
    limit: int = 50,
    run_type: RunType | None = None,
    status: RunStatus | None = None,
) -> list[ProcessingRun]:
    """Get recent processing runs with optional filters.

    For full_epg runs, deduplicates runs that started in the same minute
    (handles case of multiple processes running in parallel).
    """
    # For full_epg runs, deduplicate by minute (take highest ID per minute)
    if run_type == "full_epg":
        query = """
            SELECT * FROM processing_runs
            WHERE run_type = 'full_epg'
            AND id IN (
                SELECT MAX(id) FROM processing_runs
                WHERE run_type = 'full_epg'
                GROUP BY strftime('%Y-%m-%d %H:%M', started_at)
            )
        """
        params = []

        if status:
            query += " AND status = ?"
            params.append(status)

        query += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)

        rows = conn.execute(query, params).fetchall()
        return [_row_to_run(dict(row)) for row in rows]

    # Standard query for other run types
    query = "SELECT * FROM processing_runs WHERE 1=1"
    params = []

    if run_type:
        query += " AND run_type = ?"
        params.append(run_type)

    if status:
        query += " AND status = ?"
        params.append(status)

    query += " ORDER BY created_at DESC LIMIT ?"
    params.append(limit)

    rows = conn.execute(query, params).fetchall()
    return [_row_to_run(dict(row)) for row in rows]


def _row_to_run(row: dict) -> ProcessingRun:
    """Convert database row to ProcessingRun."""
    return ProcessingRun(
        id=row["id"],
        run_type=row["run_type"],
        run_id=row.get("run_id"),
        group_id=row.get("group_id"),
        team_id=row.get("team_id"),
        started_at=parse_db_timestamp(row.get("started_at")),
        completed_at=parse_db_timestamp(row.get("completed_at")),
        duration_ms=row.get("duration_ms"),
        status=row.get("status", "completed"),
        error_message=row.get("error_message"),
        streams_fetched=row.get("streams_fetched", 0),
        streams_matched=row.get("streams_matched", 0),
        streams_unmatched=row.get("streams_unmatched", 0),
        streams_cached=row.get("streams_cached", 0),
        channels_created=row.get("channels_created", 0),
        channels_updated=row.get("channels_updated", 0),
        channels_deleted=row.get("channels_deleted", 0),
        channels_skipped=row.get("channels_skipped", 0),
        channels_errors=row.get("channels_errors", 0),
        channels_active=row.get("channels_active", 0),
        programmes_total=row.get("programmes_total", 0),
        programmes_events=row.get("programmes_events", 0),
        programmes_pregame=row.get("programmes_pregame", 0),
        programmes_postgame=row.get("programmes_postgame", 0),
        programmes_idle=row.get("programmes_idle", 0),
        xmltv_size_bytes=row.get("xmltv_size_bytes", 0),
        extra_metrics=json.loads(row.get("extra_metrics") or "{}"),
    )


# =============================================================================
# AGGREGATE STATS
# =============================================================================


def get_current_stats(conn: Connection) -> dict:
    """Get current aggregate stats (live, not from snapshot).

    This is the main stats endpoint - calculates everything on demand.
    """
    # Overall counts
    overall = conn.execute(
        """
        SELECT
            COUNT(*) as total_runs,
            SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) as successful,
            SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) as failed,
            SUM(streams_matched) as total_matched,
            SUM(streams_unmatched) as total_unmatched,
            SUM(streams_cached) as total_cached,
            SUM(channels_created) as total_channels_created,
            SUM(channels_deleted) as total_channels_deleted,
            SUM(programmes_total) as total_programmes,
            SUM(programmes_events) as total_events,
            SUM(programmes_pregame) as total_pregame,
            SUM(programmes_postgame) as total_postgame,
            SUM(programmes_idle) as total_idle,
            AVG(duration_ms) as avg_duration,
            MAX(duration_ms) as max_duration
        FROM processing_runs
        -- Only full EPG generations (the "Generate" runs) — the filter is
        -- kept as a guard against any legacy scoped rows (pre-#645
        -- event_group sub-runs) still in the table.
        WHERE run_type = 'full_epg'
        """
    ).fetchone()

    # Last 24 hours — created_at is SQLite CURRENT_TIMESTAMP (UTC, space
    # separator), so the cutoff must be in the same format to compare
    yesterday = to_db_utc(now_utc() - timedelta(days=1))
    last_24h = conn.execute(
        """
        SELECT
            COUNT(*) as runs,
            SUM(streams_matched) as matched,
            SUM(channels_created) as channels,
            SUM(programmes_total) as programmes
        FROM processing_runs
        WHERE created_at > ?
        """,
        (yesterday,),
    ).fetchone()

    # By run type
    by_type = {}
    type_rows = conn.execute(
        """
        SELECT run_type, COUNT(*) as count,
               SUM(programmes_total) as programmes
        FROM processing_runs
        GROUP BY run_type
        """
    ).fetchall()
    for row in type_rows:
        by_type[row["run_type"]] = {
            "runs": row["count"],
            "programmes": row["programmes"] or 0,
        }

    # Get last run date
    last_run_row = conn.execute(
        "SELECT completed_at FROM processing_runs ORDER BY created_at DESC LIMIT 1"
    ).fetchone()
    last_run_dt = parse_db_timestamp(last_run_row["completed_at"]) if last_run_row else None
    last_run = last_run_dt.isoformat() if last_run_dt else None

    # Lifetime accumulator: sums of full-EPG runs already pruned from
    # processing_runs (folded by cleanup_old_runs/clear_all_runs). Live sums
    # above only cover the retention window; totals below report both.
    lifetime = conn.execute("SELECT * FROM lifetime_stats WHERE id = 1").fetchone()

    def _lt(key: str) -> int:
        return (lifetime[key] if lifetime else 0) or 0

    # Return structure matching frontend StatsResponse interface
    return {
        "total_runs": (overall["total_runs"] or 0) + _lt("runs"),
        "successful_runs": (overall["successful"] or 0) + _lt("successful_runs"),
        "failed_runs": (overall["failed"] or 0) + _lt("failed_runs"),
        "last_24h": {
            "runs": last_24h["runs"] or 0,
            "successful": last_24h["runs"] or 0,  # Approximate
            "failed": 0,
            "programmes_generated": last_24h["programmes"] or 0,
            "streams_matched": last_24h["matched"] or 0,
            "channels_created": last_24h["channels"] or 0,
        },
        "totals": {
            "programmes_generated": (overall["total_programmes"] or 0) + _lt("programmes_total"),
            "streams_matched": (overall["total_matched"] or 0) + _lt("streams_matched"),
            "streams_unmatched": (overall["total_unmatched"] or 0) + _lt("streams_unmatched"),
            "streams_cached": (overall["total_cached"] or 0) + _lt("streams_cached"),
            "channels_created": (overall["total_channels_created"] or 0) + _lt("channels_created"),
            "channels_deleted": (overall["total_channels_deleted"] or 0) + _lt("channels_deleted"),
        },
        "by_type": {k: v["runs"] for k, v in by_type.items()},
        # Average over the retention window only (folded runs keep no durations)
        "avg_duration_ms": int(overall["avg_duration"] or 0),
        "last_run": last_run,
        "media_server_health": get_media_server_health(conn),
    }


# Consecutive failed refreshes before a media server is reported as failing.
# Hourly runs -> three hours of failures; one transient miss stays quiet.
MEDIA_SERVER_FAILING_THRESHOLD = 3
MEDIA_SERVER_HEALTH_LOOKBACK = 10


def media_server_health(
    runs: list[dict], threshold: int = MEDIA_SERVER_FAILING_THRESHOLD
) -> list[dict]:
    """Per-server refresh health from run dicts, newest first (#649).

    Each run's ``extra_metrics.media_servers`` holds one outcome per server
    (see generation._media_server_outcome). A server is ``failing`` once it
    has failed ``threshold`` consecutive runs counted from the newest run it
    appears in. Servers absent from the newest run (disabled/removed) are
    not reported.
    """
    latest_seen: dict[tuple[str, str], dict] = {}
    for run in runs:
        for o in (run.get("extra_metrics") or {}).get("media_servers") or []:
            key = (o.get("kind") or "", o.get("server") or "")
            state = latest_seen.get(key)
            if state is None:
                state = latest_seen[key] = {
                    "kind": key[0],
                    "server": key[1],
                    "consecutive_failures": 0,
                    "last_error": None,
                    "last_success_at": None,
                    "_streak_open": True,
                }
            if o.get("success"):
                state["_streak_open"] = False
                if state["last_success_at"] is None:
                    state["last_success_at"] = run.get("completed_at") or run.get("started_at")
            elif state["_streak_open"]:
                state["consecutive_failures"] += 1
                if state["last_error"] is None:
                    state["last_error"] = o.get("error")
    result = []
    for state in latest_seen.values():
        state.pop("_streak_open")
        state["failing"] = state["consecutive_failures"] >= threshold
        result.append(state)
    return result


def get_media_server_health(
    conn: Connection, lookback: int = MEDIA_SERVER_HEALTH_LOOKBACK
) -> list[dict]:
    """``media_server_health`` over the latest full_epg runs."""
    runs = get_recent_runs(conn, limit=lookback, run_type="full_epg")
    return media_server_health([r.to_dict() for r in runs])


def _fold_runs_into_lifetime(conn: Connection, where: str = "", params: tuple = ()) -> None:
    """Accumulate full-EPG run sums into lifetime_stats before rows are deleted.

    Only run_type='full_epg' rows are folded, matching the filter
    get_current_stats uses for its totals.
    """
    condition = f"run_type = 'full_epg' AND ({where})" if where else "run_type = 'full_epg'"
    row = conn.execute(
        f"""
        SELECT
            COUNT(*) as runs,
            SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) as successful,
            SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) as failed,
            SUM(streams_matched) as matched,
            SUM(streams_unmatched) as unmatched,
            SUM(streams_cached) as cached,
            SUM(channels_created) as created,
            SUM(channels_deleted) as deleted,
            SUM(programmes_total) as programmes,
            SUM(programmes_events) as events,
            SUM(programmes_pregame) as pregame,
            SUM(programmes_postgame) as postgame,
            SUM(programmes_idle) as idle
        FROM processing_runs WHERE {condition}
        """,
        params,
    ).fetchone()

    if not row or not row["runs"]:
        return

    conn.execute("INSERT OR IGNORE INTO lifetime_stats (id) VALUES (1)")
    conn.execute(
        """
        UPDATE lifetime_stats SET
            runs = runs + ?,
            successful_runs = successful_runs + ?,
            failed_runs = failed_runs + ?,
            streams_matched = streams_matched + ?,
            streams_unmatched = streams_unmatched + ?,
            streams_cached = streams_cached + ?,
            channels_created = channels_created + ?,
            channels_deleted = channels_deleted + ?,
            programmes_total = programmes_total + ?,
            programmes_events = programmes_events + ?,
            programmes_pregame = programmes_pregame + ?,
            programmes_postgame = programmes_postgame + ?,
            programmes_idle = programmes_idle + ?
        WHERE id = 1
        """,
        (
            row["runs"] or 0,
            row["successful"] or 0,
            row["failed"] or 0,
            row["matched"] or 0,
            row["unmatched"] or 0,
            row["cached"] or 0,
            row["created"] or 0,
            row["deleted"] or 0,
            row["programmes"] or 0,
            row["events"] or 0,
            row["pregame"] or 0,
            row["postgame"] or 0,
            row["idle"] or 0,
        ),
    )


# Per-stream detail tables, purged in committed batches (#906).
_DETAIL_TABLES = ("epg_matched_streams", "epg_failed_matches")
_DETAIL_DELETE_BATCH = 20_000


def _delete_run_details(conn: Connection, run_filter: str = "", params: tuple = ()) -> int:
    """Delete detail rows of the runs selected by ``run_filter``, in batches.

    Keyed on ``run_id`` (indexed) rather than the rows' own ``created_at``
    (not indexed — a full scan of the largest tables in the database), and
    committed per batch: one transaction over millions of rows writes them
    all to the WAL before it can checkpoint, and on a volume with less free
    space than that the purge aborted with the disk full — a first purge
    after the retention window shrinks is exactly that size. Batches let the
    WAL checkpoint and be reused, so it stays a few MB regardless of backlog.

    ``run_filter`` is a WHERE clause over ``processing_runs`` (empty = every
    run). Commits as it goes — never call with uncommitted work on ``conn``.
    """
    runs = f"SELECT id FROM processing_runs {run_filter}"
    deleted = 0
    for table in _DETAIL_TABLES:
        while True:
            cursor = conn.execute(
                f"DELETE FROM {table} WHERE id IN "
                f"(SELECT id FROM {table} WHERE run_id IN ({runs}) LIMIT ?)",
                (*params, _DETAIL_DELETE_BATCH),
            )
            conn.commit()
            deleted += cursor.rowcount
            if cursor.rowcount < _DETAIL_DELETE_BATCH:
                break
    return deleted


def cleanup_old_run_details(conn: Connection, days: int = 7) -> int:
    """Delete per-stream match/failure rows of runs older than ``days`` (#906).

    The run rows (``processing_runs``: counts, durations, status) are kept —
    only their drill-down detail goes, so the history table still shows what
    each older run did without the per-stream rows behind it. Those rows are
    the bulk of the database (69% on a real install: one row per stream per
    run, ~35× redundant because the same stream fails the same way every
    run), and the multiplier is the generation interval, so a short schedule
    needs a short detail window.

    Returns:
        Number of detail rows deleted (matched + failed).
    """
    cutoff = to_db_utc(now_utc() - timedelta(days=days))
    return _delete_run_details(conn, "WHERE created_at < ?", (cutoff,))


def cleanup_old_runs(conn: Connection, days: int = 30) -> int:
    """Delete processing runs older than specified days.

    Full-EPG run sums are folded into lifetime_stats first so all-time
    totals survive the rolling retention window. Per-stream detail rows go
    with the run — purged in batches first, so the run delete's cascade has
    nothing left to carry in its one transaction; see cleanup_old_run_details
    for the shorter detail window.
    """
    cutoff = to_db_utc(now_utc() - timedelta(days=days))
    _delete_run_details(conn, "WHERE created_at < ?", (cutoff,))
    _fold_runs_into_lifetime(conn, "created_at < ?", (cutoff,))
    cursor = conn.execute("DELETE FROM processing_runs WHERE created_at < ?", (cutoff,))
    conn.commit()
    return cursor.rowcount


def clear_all_runs(conn: Connection) -> int:
    """Delete all processing runs (lifetime totals are preserved via fold)."""
    _delete_run_details(conn)
    _fold_runs_into_lifetime(conn)
    cursor = conn.execute("DELETE FROM processing_runs")
    conn.commit()
    return cursor.rowcount


# =============================================================================
# MATCHED/FAILED STREAM DETAILS
# =============================================================================


@dataclass
class MatchedStream:
    """A successfully matched stream."""

    run_id: int
    group_id: int
    group_name: str
    stream_id: int | None
    stream_name: str
    event_id: str
    event_name: str | None
    event_date: str | None
    detected_league: str | None
    home_team: str | None
    away_team: str | None
    from_cache: bool = False
    # Exclusion info (matched but not included due to league filter etc)
    excluded: bool = False
    exclusion_reason: str | None = None  # e.g. 'excluded_league', 'wrong_date'
    # Enhanced matching info (Phase 7)
    match_method: str | None = None  # cache, user_corrected, alias, pattern, fuzzy, keyword
    confidence: float | None = None  # Match confidence 0.0-1.0
    origin_match_method: str | None = None  # For cache hits: original method (fuzzy, alias, etc.)
    # Feed separation (Phase 1 detection result)
    feed_hint: str | None = None  # "home", "away", or None


@dataclass
class FailedMatch:
    """A stream that failed to match."""

    run_id: int
    group_id: int
    group_name: str
    stream_id: int | None
    stream_name: str
    reason: str  # unmatched, excluded_league, filtered_include, filtered_exclude
    exclusion_reason: str | None = None
    detail: str | None = None
    # Enhanced matching info (Phase 7) - what we extracted before failing
    parsed_team1: str | None = None  # Team name extracted from stream
    parsed_team2: str | None = None  # Opponent name extracted from stream
    detected_league: str | None = None  # League hint detected (if any)


def save_matched_streams(conn: Connection, streams: list[MatchedStream]) -> int:
    """Bulk save matched streams for a run.

    Returns number of rows inserted.
    """
    if not streams:
        return 0

    cursor = conn.executemany(
        """
        INSERT INTO epg_matched_streams (
            run_id, group_id, group_name, stream_id, stream_name,
            event_id, event_name, event_date, detected_league,
            home_team, away_team, from_cache, excluded, exclusion_reason,
            match_method, confidence, origin_match_method, feed_hint
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                s.run_id,
                s.group_id,
                s.group_name,
                s.stream_id,
                s.stream_name,
                s.event_id,
                s.event_name,
                s.event_date,
                s.detected_league,
                s.home_team,
                s.away_team,
                1 if s.from_cache else 0,
                1 if s.excluded else 0,
                s.exclusion_reason,
                s.match_method,
                s.confidence,
                s.origin_match_method,
                s.feed_hint,
            )
            for s in streams
        ],
    )
    conn.commit()
    return cursor.rowcount


def save_failed_matches(conn: Connection, failures: list[FailedMatch]) -> int:
    """Bulk save failed matches for a run.

    Returns number of rows inserted.
    """
    if not failures:
        return 0

    cursor = conn.executemany(
        """
        INSERT INTO epg_failed_matches (
            run_id, group_id, group_name, stream_id, stream_name,
            reason, exclusion_reason, detail, parsed_team1, parsed_team2, detected_league
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            (
                f.run_id,
                f.group_id,
                f.group_name,
                f.stream_id,
                f.stream_name,
                f.reason,
                f.exclusion_reason,
                f.detail,
                f.parsed_team1,
                f.parsed_team2,
                f.detected_league,
            )
            for f in failures
        ],
    )
    conn.commit()
    return cursor.rowcount


def get_matched_streams(
    conn: Connection,
    run_id: int | None = None,
    group_id: int | None = None,
    limit: int = 500,
) -> list[dict]:
    """Get matched streams, optionally filtered by run or group.

    If run_id is None, gets from the most recent full_epg run.
    """
    run_id = run_id if run_id is not None else _latest_run_id(conn)
    if run_id is None:
        return []

    # Alias detected_league as league for frontend compatibility
    query = """SELECT id, run_id, group_id, group_name, stream_id, stream_name,
               event_id, event_name, event_date, home_team, away_team,
               detected_league AS league, from_cache, excluded, exclusion_reason,
               match_method, confidence, origin_match_method, created_at
               FROM epg_matched_streams WHERE run_id = ?"""
    params: list = [run_id]

    if group_id is not None:
        query += " AND group_id = ?"
        params.append(group_id)

    query += " ORDER BY group_id, stream_name LIMIT ?"
    params.append(limit)

    rows = conn.execute(query, params).fetchall()
    # Convert from_cache and excluded from SQLite integer (0/1) to boolean
    return [
        {
            **dict(row),
            "from_cache": bool(row["from_cache"]),
            "excluded": bool(row["excluded"]) if row["excluded"] is not None else False,
        }
        for row in rows
    ]


def get_failed_matches(
    conn: Connection,
    run_id: int | None = None,
    group_id: int | None = None,
    reason: str | None = None,
    limit: int = 500,
) -> list[dict]:
    """Get failed matches, optionally filtered by run, group, or reason.

    If run_id is None, gets from the most recent full_epg run.
    """
    run_id = run_id if run_id is not None else _latest_run_id(conn)
    if run_id is None:
        return []

    query = "SELECT * FROM epg_failed_matches WHERE run_id = ?"
    params: list = [run_id]

    if group_id is not None:
        query += " AND group_id = ?"
        params.append(group_id)

    if reason is not None:
        query += " AND reason = ?"
        params.append(reason)

    query += " ORDER BY group_id, stream_name LIMIT ?"
    params.append(limit)

    rows = conn.execute(query, params).fetchall()
    return [dict(row) for row in rows]


def get_match_stats_summary(conn: Connection, run_id: int | None = None) -> dict:
    """Get match statistics summary for a run.

    Returns breakdown by group and reason.
    """
    run_id = run_id if run_id is not None else _latest_run_id(conn)
    if run_id is None:
        return {"run_id": None, "matched": {}, "failed": {}}

    # Get run info
    run_row = conn.execute(
        """
        SELECT id, run_id, started_at, completed_at, status,
               streams_fetched, streams_matched, streams_unmatched, streams_cached
        FROM processing_runs WHERE id = ?
        """,
        (run_id,),
    ).fetchone()

    if not run_row:
        return {"run_id": None, "matched": {}, "failed": {}}

    # Matched by group
    matched_by_group = conn.execute(
        """
        SELECT group_id, group_name, COUNT(*) as count,
               SUM(CASE WHEN from_cache = 1 THEN 1 ELSE 0 END) as from_cache
        FROM epg_matched_streams
        WHERE run_id = ?
        GROUP BY group_id
        """,
        (run_id,),
    ).fetchall()

    # Matched by league
    matched_by_league = conn.execute(
        """
        SELECT detected_league, COUNT(*) as count
        FROM epg_matched_streams
        WHERE run_id = ?
        GROUP BY detected_league
        """,
        (run_id,),
    ).fetchall()

    # Failed by reason
    failed_by_reason = conn.execute(
        """
        SELECT reason, COUNT(*) as count
        FROM epg_failed_matches
        WHERE run_id = ?
        GROUP BY reason
        """,
        (run_id,),
    ).fetchall()

    # Failed by group
    failed_by_group = conn.execute(
        """
        SELECT group_id, group_name, COUNT(*) as count
        FROM epg_failed_matches
        WHERE run_id = ?
        GROUP BY group_id
        """,
        (run_id,),
    ).fetchall()

    # Calculate match rate
    total_matched = run_row["streams_matched"] or 0
    total_unmatched = run_row["streams_unmatched"] or 0
    total_eligible = total_matched + total_unmatched
    match_rate = (total_matched / total_eligible * 100) if total_eligible > 0 else 0

    started_dt = parse_db_timestamp(run_row["started_at"])
    completed_dt = parse_db_timestamp(run_row["completed_at"])

    return {
        "run_id": run_id,
        "uuid": run_row["run_id"],
        "started_at": started_dt.isoformat() if started_dt else None,
        "completed_at": completed_dt.isoformat() if completed_dt else None,
        "status": run_row["status"],
        "totals": {
            "fetched": run_row["streams_fetched"] or 0,
            "matched": total_matched,
            "unmatched": total_unmatched,
            "cached": run_row["streams_cached"] or 0,
            "match_rate": round(match_rate, 1),
        },
        "matched": {
            "total": total_matched,
            "by_group": [
                {
                    "group_id": r["group_id"],
                    "group_name": r["group_name"],
                    "count": r["count"],
                    "from_cache": r["from_cache"],
                }
                for r in matched_by_group
            ],
            "by_league": {r["detected_league"]: r["count"] for r in matched_by_league},
        },
        "failed": {
            "total": total_unmatched,
            "by_reason": {r["reason"]: r["count"] for r in failed_by_reason},
            "by_group": [
                {
                    "group_id": r["group_id"],
                    "group_name": r["group_name"],
                    "count": r["count"],
                }
                for r in failed_by_group
            ],
        },
    }


def _latest_run_id(conn: Connection) -> int | None:
    """id of the most recent full_epg run, or None if there has never been one."""
    row = conn.execute(
        "SELECT id FROM processing_runs WHERE run_type = 'full_epg' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    return row["id"] if row else None


def get_live_xmltv_content(conn: Connection) -> dict[str, list[str]]:
    """Get XMLTV content for live stats calculation.

    Returns team and event XMLTV content separately for the live stats
    endpoint to parse.

    Args:
        conn: Database connection

    Returns:
        Dict with 'team' and 'event' keys, each containing list of XMLTV content strings
    """
    team_content = []
    cursor = conn.execute("""
        SELECT x.xmltv_content
        FROM team_epg_xmltv x
        JOIN teams t ON x.team_id = t.id
        WHERE t.active = 1
        AND x.xmltv_content IS NOT NULL AND x.xmltv_content != ''
    """)
    for row in cursor.fetchall():
        if row["xmltv_content"]:
            team_content.append(row["xmltv_content"])

    event_content = []
    cursor = conn.execute("""
        SELECT x.xmltv_content FROM event_epg_xmltv x
        JOIN event_epg_groups g ON x.group_id = g.id
        WHERE g.enabled = 1
        AND x.xmltv_content IS NOT NULL AND x.xmltv_content != ''
    """)
    for row in cursor.fetchall():
        if row["xmltv_content"]:
            event_content.append(row["xmltv_content"])

    return {"team": team_content, "event": event_content}


def get_last_run_kpis(conn: Connection) -> dict | None:
    """Get headline figures from the latest full_epg run (any status).

    Used by the homepage widget KPI payload (#463). Latest run regardless of
    status so a failed generation surfaces as last_run_status=failed instead
    of silently showing the previous success.

    Returns:
        Dict with status, completed_at (aware datetime or None),
        streams_matched, streams_unmatched, programmes_total —
        or None if no full_epg run exists.
    """
    row = conn.execute(
        """
        SELECT status, completed_at, streams_matched, streams_unmatched,
               programmes_total
        FROM processing_runs
        WHERE run_type = 'full_epg'
        ORDER BY id DESC
        LIMIT 1
        """
    ).fetchone()
    if not row:
        return None
    return {
        "status": row["status"],
        "completed_at": parse_db_timestamp(row["completed_at"]),
        "streams_matched": row["streams_matched"],
        "streams_unmatched": row["streams_unmatched"],
        "programmes_total": row["programmes_total"],
    }


def get_generation_outcomes(conn: Connection) -> tuple[dict | None, dict | None]:
    """Return the last finished full run and last success, independent of history limits."""
    rows = conn.execute("""
        WITH latest AS (
            SELECT id, status, started_at, completed_at, duration_ms
            FROM processing_runs
            WHERE run_type = 'full_epg' AND status IN ('completed', 'failed', 'cancelled')
            ORDER BY id DESC LIMIT 1
        ),
        previous_success AS (
            SELECT id, status, started_at, completed_at, duration_ms
            FROM processing_runs
            WHERE run_type = 'full_epg' AND status = 'completed'
              AND id < (SELECT id FROM latest WHERE status <> 'completed')
            ORDER BY id DESC LIMIT 1
        )
        SELECT * FROM latest
        UNION ALL
        SELECT * FROM previous_success
        ORDER BY id DESC
        """).fetchall()
    if not rows:
        return None, None

    outcomes = [
        {
            "status": row["status"],
            "finished_at": parse_db_timestamp(row["completed_at"] or row["started_at"]),
            "duration_ms": row["duration_ms"],
        }
        for row in rows
    ]
    last = outcomes[0]
    if last["status"] == "completed":
        return last, last
    return last, outcomes[1] if len(outcomes) > 1 else None


def get_epg_analysis_stats(conn: Connection) -> dict | None:
    """Get programme counts from the latest full_epg run.

    Used by the EPG analysis endpoint to override XML-parsed counts
    with more accurate DB stats.

    Args:
        conn: Database connection

    Returns:
        Dict with programme counts or None if no completed run
    """
    row = conn.execute(
        """
        SELECT programmes_total, programmes_events, programmes_pregame,
               programmes_postgame, programmes_idle
        FROM processing_runs
        WHERE status = 'completed' AND run_type = 'full_epg'
        ORDER BY id DESC
        LIMIT 1
        """
    ).fetchone()
    if not row:
        return None
    return {
        "programmes_total": row["programmes_total"],
        "programmes_events": row["programmes_events"],
        "programmes_pregame": row["programmes_pregame"],
        "programmes_postgame": row["programmes_postgame"],
        "programmes_idle": row["programmes_idle"],
    }


def cleanup_stuck_runs(conn: Connection) -> int:
    """Mark stuck 'running' runs as failed.

    This handles runs that were interrupted by app restarts or crashes.
    Called on app startup to clean up any orphaned runs.

    Returns number of runs cleaned up.
    """
    cursor = conn.execute(
        """
        UPDATE processing_runs
        SET status = 'failed',
            completed_at = datetime('now'),
            error_message = 'Run interrupted (app restart or crash)'
        WHERE status = 'running'
        """
    )
    conn.commit()
    count = cursor.rowcount
    if count > 0:
        logger.info("[STATS] Cleaned up %d stuck processing run(s)", count)
    return count


# Minimum post-filter streams before a source's match rate is reported at all
# (#657). Measured on a 447-source install: 131 sources matched nothing, but
# 72 of those had fewer than five streams to match — a single unmatched stream
# is not evidence of anything. At >=10 the list is 41, which is a list a human
# can actually read.
MATCHING_MIN_STREAMS = 10
# Below this share matched, a source that IS matching is worth a second look.
MATCHING_DEGRADED_RATE = 0.5
# Longest evidence list. Sources are ranked by stream count, so the cap keeps
# the biggest offenders and reports the rest as a count.
MATCHING_EVIDENCE_LIMIT = 10


def source_matching_health(
    runs: list[dict],
    *,
    min_streams: int = MATCHING_MIN_STREAMS,
    degraded_rate: float = MATCHING_DEGRADED_RATE,
) -> list[dict]:
    """Per-source match rates from the newest completed run (#657).

    Reads ``extra_metrics.groups``, the per-source breakdown that #645 moved
    onto the parent ``full_epg`` row when per-group sub-runs were retired. Runs
    without it (in progress, or written before v90) contribute nothing, so this
    returns [] rather than guessing from the legacy ``event_group`` rows.

    The denominator is ``matched + unmatched`` — post-filter streams, i.e. the
    ones matching was actually asked about. ``fetched`` is pre-filter and would
    make an off-season source look broken: "USA | NFL Teams Backup" fetches 34
    streams in August and legitimately offers none of them to the matcher.
    Sources with a zero denominator are therefore absent from the result, not
    reported at 0%.

    Returned newest-run-only and sorted by stream count descending, so a caller
    that truncates keeps the sources with the most at stake.
    """
    groups: list[dict] = []
    for run in runs:
        if run.get("run_type") != "full_epg":
            continue
        found = (run.get("extra_metrics") or {}).get("groups")
        if found:
            groups = found
            break

    health = []
    for group in groups:
        matched = group.get("matched") or 0
        streams = matched + (group.get("unmatched") or 0)
        if streams < min_streams:
            continue
        rate = matched / streams
        health.append(
            {
                "id": group.get("id"),
                "name": group.get("name"),
                "matched": matched,
                "streams": streams,
                "rate": round(rate, 3),
                "zero": matched == 0,
                "degraded": 0 < rate < degraded_rate,
            }
        )
    health.sort(key=lambda item: item["streams"], reverse=True)
    return health


def mark_matched_streams_excluded(
    conn: Connection,
    run_id: int,
    group_id: int,
    pairs: list[tuple[int, str]],
    reason: str,
) -> int:
    """Flag already-saved matched rows as excluded, with the reason.

    Match details are written before the steps that can still drop a matched
    stream (feed-separation policy, #828); this records that verdict on the
    same rows so Run History shows why the stream is on no channel.
    ``pairs`` are (stream_id, event_id).
    """
    if not pairs:
        return 0
    cursor = conn.executemany(
        """UPDATE epg_matched_streams
           SET excluded = 1, exclusion_reason = ?
           WHERE run_id = ? AND group_id = ? AND stream_id = ? AND event_id = ?""",
        [(reason, run_id, group_id, stream_id, event_id) for stream_id, event_id in pairs],
    )
    conn.commit()
    return cursor.rowcount
