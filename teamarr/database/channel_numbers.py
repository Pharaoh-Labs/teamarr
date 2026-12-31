"""Channel numbering and range management.

Channels are numbered inside *lanes*: pinned blocks (numbering_exceptions, #333)
for a team / league / sport, and the default lane — the global channel range —
for everything else. The stability mode (compact / gap / strict) is applied
inside each lane by the placement cores at the bottom of this module.

Sort order is always: priority team → sport_priority → league_priority →
event_time → event_id. Priorities come from channel_sort_priorities (drag-drop UI).

Manual mode (per-league starts) was retired in v88; its league starts were
migrated to league-scoped pinned blocks. See
docs/reference/architecture/channel-numbering.md.
"""

import logging
import sqlite3
from datetime import datetime
from sqlite3 import Connection

from teamarr.database.priority_teams import get_priority_team_match_keys
from teamarr.database.sort_priorities import get_all_sort_priorities
from teamarr.utilities.playoffs import block_season

logger = logging.getLogger(__name__)

MAX_CHANNEL = 999999  # Effectively no limit per Dispatcharr update

# Assign a channel its number and mark it sticky (gap/strict modes).
_SET_NUMBER_LOCKED_SQL = (
    "UPDATE managed_channels SET channel_number = ?, channel_number_locked = 1 WHERE id = ?"
)
# Lock a channel in place without changing its number.
_LOCK_SQL = "UPDATE managed_channels SET channel_number_locked = 1 WHERE id = ?"


# =============================================================================
# Settings Accessors
# =============================================================================


def get_global_channel_range(conn: Connection) -> tuple[int, int | None]:
    """Get global channel range settings.

    Returns:
        Tuple of (range_start, range_end). range_end may be None (no limit).
    """
    cursor = conn.execute(
        "SELECT channel_range_start, channel_range_end FROM settings WHERE id = 1"
    )
    row = cursor.fetchone()
    if not row:
        return 101, None
    return row["channel_range_start"] or 101, row["channel_range_end"]


def get_global_consolidation_mode(conn: Connection) -> str:
    """Get the global stream consolidation mode.

    Returns:
        'consolidate' or 'separate'
    """
    try:
        cursor = conn.execute("SELECT global_consolidation_mode FROM settings WHERE id = 1")
        row = cursor.fetchone()
    except sqlite3.OperationalError:
        return "consolidate"
    if not row or not row["global_consolidation_mode"]:
        return "consolidate"
    mode = row["global_consolidation_mode"]
    return mode if mode in ("consolidate", "separate") else "consolidate"


def get_channel_stability_settings(conn: Connection) -> dict:
    """Get channel numbering stability settings.

    Stability mode governs how *existing* channel numbers behave across runs
    (AUTO mode only — MANUAL keeps its per-league sequential behavior):

    - 'compact': re-sort everyone into contiguous priority order every run (legacy).
    - 'gap':     sticky; new channels slot into a free number in their sorted
                 neighbourhood (gap_size spacing) or append; existing channels
                 never move except at the daily reset.
    - 'strict':  sticky; new channels append to the end of the used range so they
                 never displace anyone; gaps reclaimed only at the daily reset.

    Returns:
        Dict with keys: mode, gap_size, reset_enabled, reset_time, last_reset_at
    """
    defaults = {
        "mode": "compact",
        "gap_size": 3,
        "reset_enabled": True,
        "reset_time": "04:00",
        "last_reset_at": None,
    }
    try:
        cursor = conn.execute(
            """SELECT channel_stability_mode, channel_gap_size,
                      channel_daily_reset_enabled, channel_daily_reset_time,
                      last_channel_reset_at
               FROM settings WHERE id = 1"""
        )
        row = cursor.fetchone()
    except sqlite3.OperationalError:
        return defaults

    if not row:
        return defaults

    mode = row["channel_stability_mode"] or "compact"
    if mode not in ("compact", "gap", "strict"):
        mode = "compact"

    try:
        gap = int(row["channel_gap_size"]) if row["channel_gap_size"] else 3
    except (ValueError, TypeError):
        gap = 3
    gap = max(1, gap)

    reset_enabled = row["channel_daily_reset_enabled"]
    reset_enabled = True if reset_enabled is None else bool(reset_enabled)

    return {
        "mode": mode,
        "gap_size": gap,
        "reset_enabled": reset_enabled,
        "reset_time": row["channel_daily_reset_time"] or "04:00",
        "last_reset_at": row["last_channel_reset_at"],
    }


def is_sticky_mode(conn: Connection) -> bool:
    """True when channels should be sticky (gap/strict stability mode).

    Used to skip the mid-run reassign passes: in sticky modes the only place
    numbers are (re)assigned is the single end-of-run pass, which also pushes to
    Dispatcharr, so intermediate passes would write DB numbers that never sync.
    """
    return get_channel_stability_settings(conn)["mode"] in ("gap", "strict")


def should_run_channel_reset(conn: Connection) -> bool:
    """Whether the daily full re-layout should run on this generation.

    True only for gap/strict modes when the reset is enabled and this is the
    first generation at/after the configured local reset time today. This is
    how the reset "fits into generation windows" — no separate scheduler.
    """
    settings = get_channel_stability_settings(conn)
    if settings["mode"] == "compact":
        return False

    # An explicitly armed re-grid (manual button or auto-armed by a gap-size /
    # stability-mode / sort-priority change) runs on the very next generation,
    # bypassing both the daily time gate and the reset_enabled toggle.
    if _relayout_pending(conn):
        return True

    if not settings["reset_enabled"]:
        return False

    from datetime import time as _time

    try:
        hh, mm = str(settings["reset_time"]).split(":")
        boundary_time = _time(int(hh), int(mm))
    except (ValueError, AttributeError):
        boundary_time = _time(4, 0)

    now = datetime.now()
    boundary = datetime.combine(now.date(), boundary_time)
    if now < boundary:
        return False

    last = settings["last_reset_at"]
    if not last:
        return True
    try:
        last_dt = datetime.fromisoformat(last)
    except (ValueError, TypeError):
        return True
    return last_dt < boundary


def _mark_channel_reset(conn: Connection) -> None:
    """Record that the full re-layout has run: reset the daily gate and clear any
    armed one-shot re-grid flag."""
    if _table_has_column(conn, "settings", "force_channel_relayout_pending"):
        conn.execute(
            "UPDATE settings SET last_channel_reset_at = ?, "
            "force_channel_relayout_pending = 0 WHERE id = 1",
            (datetime.now().isoformat(),),
        )
    else:
        conn.execute(
            "UPDATE settings SET last_channel_reset_at = ? WHERE id = 1",
            (datetime.now().isoformat(),),
        )


def _relayout_pending(conn: Connection) -> bool:
    """True if a one-shot full re-layout has been armed (manual "Re-grid now" or
    auto-armed by a gap-size / stability-mode / sort-priority change)."""
    if not _table_has_column(conn, "settings", "force_channel_relayout_pending"):
        return False
    try:
        row = conn.execute(
            "SELECT force_channel_relayout_pending FROM settings WHERE id = 1"
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return bool(row and row[0])


def arm_channel_relayout(conn: Connection) -> bool:
    """Arm a one-shot full re-layout to run on the next generation.

    Used by the manual "Re-grid now" action and auto-armed when a setting that
    only takes effect at re-layout changes (gap size, stability mode, sort
    priority) — existing locked channels otherwise keep their numbers until the
    daily reset. No-op (returns False) if the column is absent on an
    un-reconciled DB / partial test schema.
    """
    if not _table_has_column(conn, "settings", "force_channel_relayout_pending"):
        return False
    conn.execute("UPDATE settings SET force_channel_relayout_pending = 1 WHERE id = 1")
    return True


def clear_channel_relayout(conn: Connection) -> bool:
    """Clear an armed one-shot re-layout.

    Used when leaving the sticky modes (switching to compact): the armed flag
    would otherwise linger invisibly — should_run_channel_reset ignores it in
    compact mode — and read as still-queued state. Returns False if the column
    is absent on an un-reconciled DB / partial test schema.
    """
    if not _table_has_column(conn, "settings", "force_channel_relayout_pending"):
        return False
    conn.execute("UPDATE settings SET force_channel_relayout_pending = 0 WHERE id = 1")
    return True


def _table_has_column(conn: Connection, table: str, column: str) -> bool:
    """Return True if `table` has `column` (defensive for un-reconciled DBs/tests)."""
    try:
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.OperationalError:
        return False
    return column in cols


# =============================================================================
# Channel Number Allocation
# =============================================================================


def _get_all_used_channels(conn: Connection) -> set[int]:
    """Get all channel numbers used by enabled groups.

    Returns:
        Set of all used channel numbers across all groups.
    """
    plugin_clause = (
        " OR mc.plugin_id IS NOT NULL"
        if _table_has_column(conn, "managed_channels", "plugin_id")
        else ""
    )
    cursor = conn.execute(
        f"""SELECT mc.channel_number
           FROM managed_channels mc
           LEFT JOIN event_epg_groups g ON mc.event_epg_group_id = g.id
            WHERE (g.enabled = 1 OR mc.event_epg_group_id IS NULL{plugin_clause})
             AND mc.deleted_at IS NULL"""
    )

    used_set = set()
    for row in cursor.fetchall():
        if row["channel_number"]:
            try:
                used_set.add(int(float(row["channel_number"])))
            except (ValueError, TypeError):
                pass
    return used_set


def get_next_channel_number(
    conn: Connection,
    league: str | None = None,
    external_occupied: set[int] | None = None,
    *,
    sport: str | None = None,
    home_team: str | None = None,
    away_team: str | None = None,
    season_type: str | None = None,
    segment: str | None = None,
    exception_keyword: str | None = None,
    event_id: str | None = None,
    feed_team_id: str | None = None,
) -> int | str | None:
    """Get the next available channel number for a new channel.

    With keyword sub-channels on (#1290) and ``event_id`` given, a keyword
    channel whose main channel already has a number gets that number plus its
    decimal (``'5012.1'``) and no slot is taken.

    Resolves the channel's lane (a pinned block for its team / league / sport,
    else the global range — #333) and returns the first free number from that
    lane's start. Full priority ordering happens in the end-of-run
    ``reassign_all_channels`` pass.

    Args:
        conn: Database connection
        league: League code for the event
        external_occupied: Channel numbers occupied by non-Teamarr channels (#146)
        sport / home_team / away_team / season_type / segment / exception_keyword:
            Lane resolution keys (team pins match either side)

    Returns:
        Next available channel number, or None if the lane (and, for a bounded
        block, the default lane it overflows into) is exhausted
    """
    from teamarr.database.numbering_exceptions import LaneResolver

    resolver = LaneResolver.load(conn, _default_lane(conn))
    lane = resolver.resolve(
        sport,
        league,
        home_team,
        away_team,
        season_type,
        segment=segment,
        exception_keyword=exception_keyword,
        channel_kind="event",
    )

    if exception_keyword and event_id and keyword_sub_channels_enabled(conn, "event"):
        main_lane = resolver.resolve(
            sport,
            league,
            home_team,
            away_team,
            season_type,
            segment=segment,
            exception_keyword=None,
            channel_kind="event",
        )
        if main_lane.id == lane.id:
            sub_number = _new_sub_channel_number(
                conn, event_id, feed_team_id, exception_keyword, league
            )
            if sub_number is not None:
                return sub_number

    used_set = _get_all_used_channels(conn)
    if external_occupied:
        used_set |= external_occupied

    num = _first_free(lane.start, _lane_end(conn, lane), used_set)
    if num is None and not lane.is_default:
        # Bounded block is full — overflow into the default lane.
        logger.warning(
            "[CHANNEL_NUM] Pinned block %d-%s is full; overflowing to default range",
            lane.start,
            lane.end,
        )
        default = resolver.default
        num = _first_free(default.start, _lane_end(conn, default), used_set)
    if num is None:
        logger.warning(
            "[CHANNEL_NUM] No available channels (lane start %d, league=%s)",
            lane.start,
            league,
        )
    return num


def _default_lane(conn: Connection):
    """The global channel range as a Lane (the lane unmatched channels use)."""
    from teamarr.database.numbering_exceptions import Lane

    range_start, range_end = get_global_channel_range(conn)
    return Lane(id=None, start=range_start, end=range_end)


def _lane_end(conn: Connection, lane) -> int:
    """Inclusive last number a lane may use.

    A pinned block without an explicit end spills forward without limit (it sits
    outside the global range by design); the default lane honours the global
    range end.
    """
    if lane.end is not None:
        return min(int(lane.end), MAX_CHANNEL)
    if lane.is_default:
        _, range_end = get_global_channel_range(conn)
        return range_end if range_end else MAX_CHANNEL
    return MAX_CHANNEL


def _first_free(start: int, end: int, used: set[int]) -> int | None:
    """Lowest number in [start, end] not in ``used``."""
    num = start
    while num in used:
        num += 1
        if num > end:
            return None
    return num if num <= end else None


def _channel_order_mode(conn: Connection) -> str:
    """'sport_league' or 'start_time' (#934); the former on any doubt."""
    if not _table_has_column(conn, "settings", "channel_order_mode"):
        return "sport_league"
    row = conn.execute("SELECT channel_order_mode FROM settings WHERE id = 1").fetchone()
    return "start_time" if row and row["channel_order_mode"] == "start_time" else "sport_league"


def get_all_channels_sorted(conn: Connection) -> list[dict]:
    """Get all active channels sorted by sport/league/time/event_id.

    Fetches all active channels from enabled groups and sorts them according
    to the sort_priorities table and event start times.

    Sort order:
    0. Priority team (followed teams float to the very top — channel_priority_teams)
    1. Sport priority (from channel_sort_priorities, lower = earlier)
    2. League priority (from channel_sort_priorities, lower = earlier)
    3. Event start time (earlier = earlier)
    4. Event ID (deterministic for same time)
    5. Main channel before keyword channels

    With ``channel_order_mode = 'start_time'`` (#934, opt-in) start time moves
    ahead of the sport and league order: priority teams (everything) → start
    time → sport → league. Feeds and keyword variants of one game still sit
    together, since they share its start time and event id.

    Returns:
        List of channel dicts with sort-relevant fields, ordered globally
    """
    time_first = _channel_order_mode(conn) == "start_time"

    # 1. Get sort priorities (normalize to lowercase for case-insensitive matching)
    priorities = get_all_sort_priorities(conn)
    sport_order = {p.sport.lower(): p.sort_priority for p in priorities if p.league_code is None}
    league_order = {
        (p.sport.lower(), p.league_code.lower() if p.league_code else None): p.sort_priority
        for p in priorities
        if p.league_code is not None
    }

    # Priority teams: {(sport_lower, team_name_lower): scope}; a channel floats
    # when either its home or away team matches one. The scope decides *where*
    # the float tier slots into the key: 'all' ahead of sport order, 'sport'
    # ahead of league order within its sport, 'league' ahead of time within its
    # league (see channel_priority_teams).
    priority_keys = get_priority_team_match_keys(conn)

    # 2. Get all channels from enabled groups with event info.
    # channel_number_locked may be absent on un-reconciled DBs / partial test
    # schemas — fall back to 0 (treated as not-yet-placed) when missing.
    locked_col = (
        "mc.channel_number_locked"
        if _table_has_column(conn, "managed_channels", "channel_number_locked")
        else "0 AS channel_number_locked"
    )
    season_col = (
        "mc.season_type"
        if _table_has_column(conn, "managed_channels", "season_type")
        else "NULL AS season_type"
    )
    tournament_col = (
        "mc.tournament_id"
        if _table_has_column(conn, "managed_channels", "tournament_id")
        else "NULL AS tournament_id"
    )
    segment_col = (
        "mc.segment"
        if _table_has_column(conn, "managed_channels", "segment")
        else "NULL AS segment"
    )
    plugin_clause = (
        " OR mc.plugin_id IS NOT NULL"
        if _table_has_column(conn, "managed_channels", "plugin_id")
        else ""
    )
    feed_col = (
        "mc.feed_team_id"
        if _table_has_column(conn, "managed_channels", "feed_team_id")
        else "NULL AS feed_team_id"
    )
    cursor = conn.execute(f"""
        SELECT
            mc.id,
            {feed_col},
            mc.dispatcharr_channel_id,
            mc.channel_number,
            {locked_col},
            mc.channel_name,
            mc.event_epg_group_id,
            mc.primary_stream_id,
            mc.event_id,
            mc.sport,
            mc.league,
            mc.home_team,
            mc.away_team,
            mc.event_date,
            mc.exception_keyword,
            mc.created_at,
            {season_col},
            {tournament_col},
            {segment_col}
        FROM managed_channels mc
        LEFT JOIN event_epg_groups g ON mc.event_epg_group_id = g.id
        WHERE (g.enabled = 1 OR mc.event_epg_group_id IS NULL{plugin_clause})
          AND mc.deleted_at IS NULL
    """)

    channels = []
    for row in cursor.fetchall():
        channels.append(
            {
                "id": row["id"],
                "dispatcharr_channel_id": row["dispatcharr_channel_id"],
                "channel_number": row["channel_number"],
                "channel_number_locked": row["channel_number_locked"],
                "channel_name": row["channel_name"],
                "event_epg_group_id": row["event_epg_group_id"],
                "primary_stream_id": row["primary_stream_id"],
                "event_id": row["event_id"],
                "sport": row["sport"],
                "league": row["league"],
                "home_team": row["home_team"],
                "away_team": row["away_team"],
                "event_date": row["event_date"],
                "exception_keyword": row["exception_keyword"],
                "created_at": row["created_at"],
                "season_type": row["season_type"],
                # What a pinned block's season condition is compared with
                # (#1412): "playoff" for a postseason playoff game.
                "block_season": block_season(
                    row["season_type"], row["league"], row["tournament_id"]
                ),
                "segment": row["segment"],
                "feed_team_id": row["feed_team_id"],
            }
        )

    # 3. Sort by: priority team (all) → sport → priority team (sport) → league →
    #    priority team (league) → time → event_id → keyword
    def sort_key(ch):
        sport = ch.get("sport") or ""
        league = ch.get("league") or ""
        event_date_str = ch.get("event_date")
        event_id = ch.get("event_id") or ""
        keyword = ch.get("exception_keyword") or ""

        sport_lower = sport.lower()
        league_lower = league.lower()

        # Priority-team tiers (0 = priority, 1 = normal), one per scope: match
        # either team by name within sport; the broadest matching scope wins.
        home = (ch.get("home_team") or "").lower()
        away = (ch.get("away_team") or "").lower()
        sides = ((sport_lower, home), (sport_lower, away))
        scopes = {priority_keys[k] for k in sides if k in priority_keys}
        all_tier = 0 if "all" in scopes else 1
        sport_tier = 0 if scopes & {"all", "sport"} else 1
        league_tier = 0 if scopes else 1

        sport_pri = sport_order.get(sport_lower, 9999)
        league_pri = league_order.get((sport_lower, league_lower), 9999)

        # Parse event date
        if event_date_str:
            try:
                if "T" in str(event_date_str):
                    event_date = datetime.fromisoformat(str(event_date_str).replace("Z", "+00:00"))
                else:
                    event_date = datetime.strptime(str(event_date_str), "%Y-%m-%d %H:%M:%S")
                event_date = event_date.replace(tzinfo=None)
            except (ValueError, TypeError):
                event_date = datetime.max
        else:
            event_date = datetime.max

        # Main channel (no keyword) sorts before keyword channels
        keyword_sort = (0, "") if not keyword else (1, keyword)

        if time_first:
            # "Everything" priority teams still lead; the sport- and
            # league-scoped tiers break ties among games starting together.
            return (
                all_tier,
                event_date,
                sport_pri,
                sport_tier,
                league_pri,
                league_tier,
                str(event_id),
                keyword_sort,
            )
        return (
            all_tier,
            sport_pri,
            sport_tier,
            league_pri,
            league_tier,
            event_date,
            str(event_id),
            keyword_sort,
        )

    sorted_channels = sorted(channels, key=sort_key)

    logger.debug(
        "[CHANNEL_SORT] Global sort: %d channels, %d sport priorities, "
        "%d league priorities, %d priority teams",
        len(sorted_channels),
        len(sport_order),
        len(league_order),
        len(priority_keys),
    )

    return sorted_channels


def reassign_all_channels(
    conn: Connection,
    external_occupied: set[int] | None = None,
    force_reset: bool = False,
) -> dict:
    """Reassign all active channel numbers, lane by lane.

    Every channel resolves to one lane — a pinned block (#333) or the default
    global range — and the stability mode is applied *inside* each lane:

        - compact: sequential numbers from the lane start by sort priority.
        - gap/strict: sticky — locked channels keep their number; only unplaced
          channels are assigned. A full re-layout runs only when force_reset=True
          (the daily reset window).

    Pinned lanes are placed first in ascending start order, then the default
    lane. All lanes share one set of used numbers (plus external channels), so a
    block that outgrows its space spills forward and later lanes skip over it.
    A block with an explicit end overflows into the default lane instead.

    With no pinned blocks there is exactly one lane and this is the pre-#333
    allocator unchanged (see tests/lifecycle/test_numbering_lanes.py).

    Args:
        conn: Database connection
        external_occupied: Channel numbers occupied by non-Teamarr channels (#146)
        force_reset: When True (gap/strict only), perform the full re-layout that
            re-grids every channel by priority — the one time existing channels move.

    Returns:
        Dict with statistics: channels_processed, channels_moved, drift_details
    """
    from teamarr.database.numbering_exceptions import LaneResolver

    stability = get_channel_stability_settings(conn)
    smode = stability["mode"]
    gap_size = stability["gap_size"]
    ext = set(external_occupied or ())

    sorted_channels = get_all_channels_sorted(conn)
    if not sorted_channels:
        logger.info("[CHANNEL_SORT] No channels to reassign")
        return {"channels_processed": 0, "channels_moved": 0, "drift_details": []}

    resolver = LaneResolver.load(conn, _default_lane(conn))
    lanes = resolver.lanes()

    def lane_of(ch: dict):
        return resolver.resolve(
            ch.get("sport"),
            ch.get("league"),
            ch.get("home_team"),
            ch.get("away_team"),
            ch.get("block_season"),
            segment=ch.get("segment"),
            exception_keyword=ch.get("exception_keyword"),
            channel_kind="event",
        )

    # (#1290) Keyword channels placed as sub-channels take no slot: they leave
    # the list here and get their main channel's number plus a decimal below.
    sub_channels: list[tuple[dict, dict, int]] = []
    handed_over: list[dict] = []
    if keyword_sub_channels_enabled(conn, "event"):
        sorted_channels, sub_channels, handed_over = _split_sub_channels(
            conn,
            sorted_channels,
            lambda ch: lane_of(ch).id,
            hand_over=smode in ("gap", "strict"),
        )

    # Partition the globally sorted list by lane, preserving sort order within each.
    by_lane: dict[int | None, list[dict]] = {lane.id: [] for lane in lanes}
    for ch in sorted_channels:
        by_lane[lane_of(ch).id].append(ch)

    sticky = smode in ("gap", "strict")
    used: set[int] = set(ext)
    if sticky and not force_reset:
        # Locked channels that are still valid in *their own* lane are fixed
        # anchors for every lane's placement — seed them before placing anything.
        for lane in lanes:
            lo, hi = lane.start, _lane_end(conn, lane)
            for ch in by_lane[lane.id]:
                num = _channel_num_as_int(ch["channel_number"])
                if ch.get("channel_number_locked") and num is not None:
                    if num not in ext and lo <= num <= hi:
                        used.add(num)

    totals = {"channels_processed": 0, "channels_moved": 0, "drift_details": []}
    default_lane = resolver.default
    for lane in lanes:
        channels = by_lane[lane.id]
        if not channels:
            continue
        start, end = lane.start, _lane_end(conn, lane)
        if not sticky:
            result, leftover = _place_compact(conn, channels, start, end, used)
        elif force_reset:
            result, leftover = _place_reset(conn, channels, smode, gap_size, start, end, used)
        else:
            result, leftover = _place_sticky(conn, channels, smode, gap_size, start, end, used, ext)
        _merge(totals, result)
        if leftover and not lane.is_default and lane.end is not None:
            # Bounded block overflowed — its remaining channels take the tail of the
            # default lane (in their sort order) rather than being left unnumbered.
            logger.warning(
                "[CHANNEL_SORT] Pinned block %d-%d full; %d channel(s) overflow to default range",
                lane.start,
                lane.end,
                len(leftover),
            )
            by_lane[default_lane.id].extend(leftover)

    if sticky and force_reset:
        _mark_channel_reset(conn)

    totals["drift_details"].extend(handed_over)
    _merge(totals, _number_sub_channels(conn, sub_channels))

    if len(lanes) > 1:
        logger.info(
            "[CHANNEL_SORT] Lanes: %d pinned + default; %d channels processed, %d moved",
            len(lanes) - 1,
            totals["channels_processed"],
            totals["channels_moved"],
        )
    return totals


def keyword_sub_channels_enabled(conn: Connection, kind: str) -> bool:
    """Whether keyword channels of ``kind`` ('event' or 'team') are sub-channels (#1290)."""
    try:
        row = conn.execute(
            f"SELECT keyword_sub_channels_{kind} AS on_ FROM settings WHERE id = 1"
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return bool(row and row["on_"])


def sub_channel_positions(conn: Connection) -> dict[str, int]:
    """Keyword label (lowercased) to its decimal, from the Exception Keywords list order.

    The first keyword that makes its own channel (Sub-Consolidate or Separate,
    or a keyword channel on team channels alone, #1347; never a keyword that is
    Ignore everywhere) is ``.1``, the second ``.2``.
    A disabled keyword keeps its place, so switching one off does not move the
    others. Only nine fit in one decimal digit (``.10`` is ``.1``): a keyword
    past the ninth has no entry and its channel keeps a whole number. Race
    feeds are not in this list and are never sub-channels.
    """
    from teamarr.database.exception_keywords import get_all_keywords
    from teamarr.utilities.channel_numbers import MAX_SUB_CHANNEL

    try:
        keywords = get_all_keywords(conn, include_disabled=True)
    except sqlite3.OperationalError:
        return {}
    positions: dict[str, int] = {}
    for keyword in keywords:
        label = (keyword.label or "").strip().lower()
        if not keyword.makes_a_channel or not label or label in positions:
            continue
        if len(positions) >= MAX_SUB_CHANNEL:
            break
        positions[label] = len(positions) + 1
    return positions


def _race_feed_labels(conn: Connection, league: str | None, cache: dict) -> set[str]:
    key = (league or "").lower()
    if key not in cache:
        try:
            from teamarr.database.race_feeds import race_feed_keywords

            cache[key] = {(k.label or "").strip().lower() for k in race_feed_keywords(conn, league)}
        except sqlite3.OperationalError:
            cache[key] = set()
    return cache[key]


def _new_sub_channel_number(
    conn: Connection,
    event_id: str,
    feed_team_id: str | None,
    exception_keyword: str,
    league: str | None,
) -> str | None:
    """The decimal number for a keyword channel about to be created, or None.

    None when the keyword has no decimal, the event has no numbered main
    channel yet, or another channel of the event already holds that decimal;
    the caller then takes a whole number and the numbering pass settles it.
    """
    from teamarr.utilities.channel_numbers import (
        format_channel_number,
        sub_channel_number,
        whole_channel_number,
    )

    label = exception_keyword.strip().lower()
    position = sub_channel_positions(conn).get(label)
    if position is None or label in _race_feed_labels(conn, league, {}):
        return None
    try:
        rows = conn.execute(
            """SELECT channel_number, exception_keyword FROM managed_channels
               WHERE event_id = ? AND IFNULL(feed_team_id, '') = ?
                 AND deleted_at IS NULL
               ORDER BY created_at, id""",
            (event_id, str(feed_team_id or "")),
        ).fetchall()
    except sqlite3.OperationalError:
        return None
    parent = next(
        (
            whole_channel_number(row["channel_number"])
            for row in rows
            if not (row["exception_keyword"] or "").strip()
            and whole_channel_number(row["channel_number"]) is not None
        ),
        None,
    )
    if parent is None:
        return None
    target = sub_channel_number(parent, position)
    if any(format_channel_number(row["channel_number"]) == target for row in rows):
        return None
    return target


def _split_sub_channels(
    conn: Connection, channels: list[dict], lane_id, *, hand_over: bool = False
) -> tuple[list[dict], list[tuple[dict, dict, int]], list[dict]]:
    """Take the keyword channels that are sub-channels out of the placement list.

    Returns the channels still to be placed, ``(parent, channel, position)``
    for each sub-channel, and drift entries for whole numbers handed from a
    keyword channel to its main channel.

    A keyword channel is a sub-channel of the channel for the same event and
    the same feed that has no keyword. Home and away feed channels are their
    own parents, never sub-channels. With no such channel, the keyword channel
    seen first (the oldest) holds the whole number and the others sit under
    it; when the main channel appears it takes that whole number and the
    keyword channel moves to its decimal. ``hand_over`` (the sticky modes)
    writes that number to the main channel before placement, so it is not
    given a new one; Compact renumbers everything in order and needs no help.

    Not a sub-channel, and placed like any other channel: a race feed, a
    keyword past the ninth, a second channel for the same keyword under one
    parent, and a keyword channel a pinned block sends to a different range
    than its parent (the block is the user's statement of where it goes).
    """
    from teamarr.utilities.channel_numbers import whole_channel_number

    positions = sub_channel_positions(conn)
    if not positions:
        return channels, [], []

    race_cache: dict = {}
    families: dict[tuple[str, str], list[dict]] = {}
    for ch in channels:
        if ch.get("event_id"):
            key = (str(ch["event_id"]), str(ch.get("feed_team_id") or ""))
            families.setdefault(key, []).append(ch)

    def age(ch: dict) -> tuple:
        return (str(ch.get("created_at") or ""), ch["id"])

    def position_of(ch: dict) -> int | None:
        label = (ch.get("exception_keyword") or "").strip().lower()
        if not label or label in _race_feed_labels(conn, ch.get("league"), race_cache):
            return None
        return positions.get(label)

    subs: list[tuple[dict, dict, int]] = []
    handed_over: list[dict] = []
    removed: set[int] = set()
    for family in families.values():
        mains = [ch for ch in family if not (ch.get("exception_keyword") or "").strip()]
        candidates = sorted((ch for ch in family if position_of(ch)), key=age)
        if not candidates:
            continue
        parent = min(mains, key=age) if mains else candidates[0]
        parent_lane = lane_id(parent)
        taken: set[int] = set()
        family_subs: list[tuple[dict, int]] = []
        for ch in candidates:
            position = position_of(ch)
            if position is None or ch is parent or position in taken:
                continue
            if lane_id(ch) != parent_lane:
                continue
            taken.add(position)
            family_subs.append((ch, position))

        # The main channel arrived after a keyword channel was holding the
        # whole number: it takes that number rather than a new one.
        if hand_over and mains and whole_channel_number(parent.get("channel_number")) is None:
            for ch, _position in family_subs:
                held = whole_channel_number(ch.get("channel_number"))
                if held is None:
                    continue
                conn.execute(_SET_NUMBER_LOCKED_SQL, (str(held), parent["id"]))
                parent["channel_number"] = str(held)
                parent["channel_number_locked"] = 1
                handed_over.append(
                    {
                        "channel_id": parent["id"],
                        "dispatcharr_channel_id": parent["dispatcharr_channel_id"],
                        "channel_name": parent["channel_name"],
                        "old_number": None,
                        "new_number": held,
                    }
                )
                break

        for ch, position in family_subs:
            subs.append((parent, ch, position))
            removed.add(ch["id"])

    if not removed:
        return channels, [], handed_over
    return [ch for ch in channels if ch["id"] not in removed], subs, handed_over


def _number_sub_channels(conn: Connection, subs: list[tuple[dict, dict, int]]) -> dict:
    """Give each sub-channel its parent's placed number plus its decimal."""
    from teamarr.utilities.channel_numbers import (
        format_channel_number,
        sub_channel_number,
        whole_channel_number,
        wire_channel_number,
    )

    result = {"channels_processed": 0, "channels_moved": 0, "drift_details": []}
    for parent, ch, position in subs:
        row = conn.execute(
            "SELECT channel_number FROM managed_channels WHERE id = ?", (parent["id"],)
        ).fetchone()
        parent_number = whole_channel_number(row["channel_number"] if row else None)
        result["channels_processed"] += 1
        if parent_number is None:
            continue  # the parent did not fit in its range this run
        target = sub_channel_number(parent_number, position)
        current = format_channel_number(ch["channel_number"])
        if current == target:
            continue
        # The lock flag is the allocator's and is left alone: a sub-channel is
        # never placed, and Compact does not lock.
        conn.execute(
            "UPDATE managed_channels SET channel_number = ? WHERE id = ?", (target, ch["id"])
        )
        result["channels_moved"] += 1
        result["drift_details"].append(
            {
                "channel_id": ch["id"],
                "dispatcharr_channel_id": ch["dispatcharr_channel_id"],
                "channel_name": ch["channel_name"],
                "old_number": wire_channel_number(current),
                "new_number": wire_channel_number(target),
            }
        )
        logger.debug(
            "[CHANNEL_NUM] '%s' sub-channel #%s → #%s", ch["channel_name"], current, target
        )
    return result


def _merge(totals: dict, result: dict) -> None:
    totals["channels_processed"] += result["channels_processed"]
    totals["channels_moved"] += result["channels_moved"]
    totals["drift_details"].extend(result["drift_details"])


def _channel_num_as_int(value) -> int | None:
    """Parse a stored channel_number (TEXT) into an int, or None."""
    if value is None:
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None


def _event_group_key(ch) -> object:
    """Placement-grouping key for a channel.

    Channels for the same event (home / away / regular feeds, keyword variants)
    share an ``event_id`` and must be placed as one contiguous block — no gap and
    no unrelated event slotted between them, since they're all the same game.
    Channels without an event_id are each their own group.
    """
    eid = ch.get("event_id")
    if not eid:
        return ("__solo__", ch["id"])
    return ("event", str(eid))


def _group_consecutive(channels: list[dict]) -> list[list[dict]]:
    """Collapse an already-sorted channel list into consecutive runs that share an
    event group key, preserving order. The global sort keys on event_id, so a
    single event's channels are always adjacent."""
    groups: list[list[dict]] = []
    for ch in channels:
        if groups and _event_group_key(groups[-1][0]) == _event_group_key(ch):
            groups[-1].append(ch)
        else:
            groups.append([ch])
    return groups


def _apply_number(conn: Connection, ch: dict, target: int, mode: str, drift: list[dict]) -> bool:
    """Persist a channel's placed number and lock it; record drift if it moved.

    Returns True when the number changed (a Dispatcharr push is needed)."""
    cur = _channel_num_as_int(ch["channel_number"])
    if cur != target:
        conn.execute(_SET_NUMBER_LOCKED_SQL, (target, ch["id"]))
        drift.append(
            {
                "channel_id": ch["id"],
                "dispatcharr_channel_id": ch["dispatcharr_channel_id"],
                "channel_name": ch["channel_name"],
                "old_number": cur,
                "new_number": target,
            }
        )
        logger.debug(
            "[CHANNEL_NUM] '%s' placed #%s → #%d (%s)",
            ch["channel_name"],
            cur,
            target,
            mode,
        )
        return True
    # Number already correct — just lock it so it's sticky from now on.
    conn.execute(_LOCK_SQL, (ch["id"],))
    return False


# =============================================================================
# Per-lane placement cores
# =============================================================================
# Each takes the lane's already-sorted channels and range, and the shared set of
# used numbers (external channels + everything placed so far). They return the
# usual stats dict plus the channels that did not fit (range exhausted).


def _place_compact(
    conn: Connection,
    channels: list[dict],
    range_start: int,
    effective_end: int,
    used: set[int],
) -> tuple[dict, list[dict]]:
    """Sequential numbers from range_start in sort order (no locking)."""
    channels_moved = 0
    drift_details: list[dict] = []
    leftover: list[dict] = []

    next_num = range_start
    while next_num in used:
        next_num += 1

    for i, ch in enumerate(channels):
        # channel_number is TEXT: compared raw, "101" != 101 called every
        # channel moved on every run and pushed each number to Dispatcharr
        # again, and the str/int mix hid real collisions from the push's
        # ordering check (#1292).
        old_num = _channel_num_as_int(ch["channel_number"])

        if next_num > effective_end:
            logger.warning(
                "[CHANNEL_SORT] COMPACT reassign stopped at channel %d - range exhausted",
                ch["id"],
            )
            leftover = channels[i:]
            break

        if old_num != next_num:
            conn.execute(
                "UPDATE managed_channels SET channel_number = ? WHERE id = ?",
                (next_num, ch["id"]),
            )
            drift_details.append(
                {
                    "channel_id": ch["id"],
                    "dispatcharr_channel_id": ch["dispatcharr_channel_id"],
                    "channel_name": ch["channel_name"],
                    "old_number": old_num,
                    "new_number": next_num,
                }
            )
            channels_moved += 1
            logger.debug(
                "[CHANNEL_NUM] '%s' moved #%s → #%d",
                ch["channel_name"],
                old_num,
                next_num,
            )

        used.add(next_num)
        next_num += 1
        while next_num in used:
            next_num += 1

    placed = len(channels) - len(leftover)
    logger.info(
        "[CHANNEL_SORT] COMPACT reassign: %d channels processed, %d moved",
        placed,
        channels_moved,
    )
    return (
        {
            "channels_processed": placed,
            "channels_moved": channels_moved,
            "drift_details": drift_details,
        },
        leftover,
    )


def _place_sticky(
    conn: Connection,
    sorted_channels: list[dict],
    mode: str,
    gap_size: int,
    range_start: int,
    effective_end: int,
    used: set[int],
    ext: set[int],
) -> tuple[dict, list[dict]]:
    """Sticky placement for gap/strict modes (no full re-layout).

    Locked channels never move. Unlocked channels (newly created, or existing
    channels the first time the mode is active) are assigned a number and locked:

    - gap:    the lowest free number in the channel's sorted neighbourhood
              (between the surrounding locked anchors), preferring on-grid slots
              spaced by gap_size so room is left for late events; reuses freed
              slots. Falls back to appending past the frontier when full.
    - strict: appended to the end of the used range, so nothing existing is displaced.

    A locked channel whose number now collides with an external channel or has
    fallen outside the lane's range is treated as unplaced and re-gridded on
    this run (rather than waiting for the daily reset to clear the conflict).

    ``used`` arrives pre-seeded with every lane's valid anchors and external
    channels; this lane's placements are added to it.
    """
    step = gap_size if (mode == "gap" and gap_size > 0) else 1

    def is_anchor(ch) -> bool:
        """A locked channel still acts as a fixed anchor only while its number is
        valid — within range and not clashing with an external channel."""
        num = _channel_num_as_int(ch["channel_number"])
        if not (ch.get("channel_number_locked") and num is not None):
            return False
        return num not in ext and range_start <= num <= effective_end

    # This lane's own anchors bound its append frontier.
    locked_teamarr: set[int] = set()
    for ch in sorted_channels:
        if is_anchor(ch):
            num = _channel_num_as_int(ch["channel_number"])
            assert num is not None  # is_anchor guarantees a valid int
            locked_teamarr.add(num)

    # Feeds of one event are placed as a contiguous block — no gap or other event
    # may land between home/away/regular feeds of the same game.
    groups = _group_consecutive(sorted_channels)

    # The next locked anchor's number after each group bounds gap insertion so a
    # placed block never crosses into an existing anchored event's range.
    ng = len(groups)
    next_anchor_after: list[int | None] = [None] * ng
    upcoming: int | None = None
    for gi in range(ng - 1, -1, -1):
        next_anchor_after[gi] = upcoming
        anchor_nums = [
            n
            for ch in groups[gi]
            if is_anchor(ch) and (n := _channel_num_as_int(ch["channel_number"])) is not None
        ]
        if anchor_nums:
            upcoming = min(anchor_nums)

    def free_run(start: int, k: int) -> bool:
        """True if the k contiguous slots from `start` are all free and in range."""
        return start + (k - 1) <= effective_end and all((start + j) not in used for j in range(k))

    def gap_start(prev_end: int) -> int:
        """Preferred start for the next block: a full gap_size step past the previous
        block's END, so a multi-feed block consumes its own slots and the inter-event
        gap follows *after* it (not measured from the block's first slot). The very
        first block starts at range_start."""
        return range_start if prev_end < range_start else prev_end + step

    def first_free_run(start: int, hi: int, k: int) -> int | None:
        """Lowest position >= `start` whose k contiguous slots are all free, staying
        below `hi` (the next anchored event) and in range. Scanning forward by 1 also
        reclaims holes left by deletions that fall at/after `start`."""
        cand = max(start, range_start)
        while cand + (k - 1) < hi and cand + (k - 1) <= effective_end:
            if free_run(cand, k):
                return cand
            cand += 1
        return None

    def place_block(lo: int, hi: int, k: int) -> int | None:
        """Lowest start for a contiguous run of k free slots in (lo, hi): prefer the
        gap-after-block position (a full gap past `lo`, the previous block's end),
        else the lowest free run that still fits — letting a new event slot into its
        sorted neighbourhood and reusing slots freed by deletions."""
        start = first_free_run(gap_start(lo), hi, k)
        if start is not None:
            return start
        return first_free_run(lo + 1, hi, k)

    def append_block(on_grid: bool, k: int) -> int | None:
        """A contiguous run of k free slots past the current frontier. With on_grid
        (gap mode) the run starts a full gap past the last placed block; strict
        appends contiguously."""
        base = max(locked_teamarr) if locked_teamarr else (range_start - 1)
        start = gap_start(base) if on_grid else max(base + 1, range_start)
        while start <= effective_end:
            if free_run(start, k):
                return start
            start += step if on_grid else 1
        return None

    def claim(ch, target) -> None:
        """Record a placement: mark slot used and persist (+lock)."""
        nonlocal channels_moved
        used.add(target)
        locked_teamarr.add(target)
        if _apply_number(conn, ch, target, mode, drift_details):
            channels_moved += 1

    drift_details: list[dict] = []
    channels_moved = 0
    leftover: list[dict] = []
    lo = range_start - 1  # so the first grid slot considered is range_start

    for gi, group in enumerate(groups):
        anchors = [ch for ch in group if is_anchor(ch)]
        unplaced = [ch for ch in group if not is_anchor(ch)]

        if not unplaced:
            # Fully anchored event — fixed; advance the neighbourhood low-water mark.
            anchor_nums = [
                n for ch in anchors if (n := _channel_num_as_int(ch["channel_number"])) is not None
            ]
            if anchor_nums:
                lo = max(lo, max(anchor_nums))
            continue

        na = next_anchor_after[gi]
        hi = na if na is not None else (effective_end + 1)

        if anchors:
            # Mixed event: a feed was added to an already-locked game (feeds are
            # discovered across runs). Anchors keep their numbers; each new feed
            # extends the event's run *contiguously* into the gap reserved right
            # after its existing feeds — so all feeds of one game stay together
            # instead of being scattered a full gap (or out to the frontier) away.
            lo = max(
                lo,
                max(
                    n
                    for c in anchors
                    if (n := _channel_num_as_int(c["channel_number"])) is not None
                ),
            )
            stopped = False
            for ui, ch in enumerate(unplaced):
                target = first_free_run(lo + 1, hi, 1)
                if target is None:
                    target = append_block(on_grid=(mode == "gap"), k=1)
                if target is None or target > effective_end:
                    logger.warning(
                        "[CHANNEL_SORT] %s sticky stopped (event=%s) - range exhausted",
                        mode.upper(),
                        group[0].get("event_id"),
                    )
                    leftover = unplaced[ui:] + [c for g in groups[gi + 1 :] for c in g]
                    stopped = True
                    break
                claim(ch, target)
                lo = max(lo, target)
            if stopped:
                break
            continue

        # Fully new event — place all its feeds as one contiguous block.
        k = len(group)
        if mode == "strict":
            start = append_block(on_grid=False, k=k)
        else:
            start = place_block(lo, hi, k)
            if start is None:
                start = append_block(on_grid=True, k=k)

        if start is None or start + (k - 1) > effective_end:
            logger.warning(
                "[CHANNEL_SORT] %s sticky stopped (event=%s, %d feed(s)) - range exhausted",
                mode.upper(),
                group[0].get("event_id"),
                k,
            )
            leftover = [c for g in groups[gi:] for c in g]
            break

        for j, ch in enumerate(group):
            claim(ch, start + j)
        lo = start + (k - 1)

    placed = len(sorted_channels) - len(leftover)
    logger.info(
        "[CHANNEL_SORT] %s sticky: %d channels processed, %d placed",
        mode.upper(),
        placed,
        channels_moved,
    )
    return (
        {
            "channels_processed": placed,
            "channels_moved": channels_moved,
            "drift_details": drift_details,
        },
        leftover,
    )


def _place_reset(
    conn: Connection,
    sorted_channels: list[dict],
    mode: str,
    gap_size: int,
    range_start: int,
    effective_end: int,
    used: set[int],
) -> tuple[dict, list[dict]]:
    """Full re-layout for gap/strict modes (the daily reset window).

    Re-grids every channel by priority order and re-locks them. Feeds of one event
    are placed contiguously (no gap between home/away/regular); the gap_size spacing
    is applied only *between* events (strict is fully contiguous). This is the only
    path that moves a channel that is already locked.
    """
    step = gap_size if (mode == "gap" and gap_size > 0) else 1

    drift_details: list[dict] = []
    channels_moved = 0
    leftover: list[dict] = []

    def free_run(start: int, k: int) -> bool:
        return start + (k - 1) <= effective_end and all((start + j) not in used for j in range(k))

    # Each event is a contiguous block; the next event starts a full gap_size step
    # past the previous block's END — so a multi-feed block consumes its own slots
    # and the inter-event gap follows *after* it (not eaten by the extra feeds).
    # Strict (step=1) packs everything tight. Matches the sticky allocator so the
    # reset doesn't shift events that sticky already placed.
    frontier = range_start
    groups = _group_consecutive(sorted_channels)
    for gi, group in enumerate(groups):
        k = len(group)
        start = frontier
        while start + (k - 1) <= effective_end and not free_run(start, k):
            start += 1
        if start + (k - 1) > effective_end:
            logger.warning(
                "[CHANNEL_SORT] %s reset stopped (event=%s, %d feed(s)) - range exhausted",
                mode.upper(),
                group[0].get("event_id"),
                k,
            )
            leftover = [c for g in groups[gi:] for c in g]
            break
        for j, ch in enumerate(group):
            if _apply_number(conn, ch, start + j, mode, drift_details):
                channels_moved += 1
            used.add(start + j)
        frontier = start + (k - 1) + step

    placed = len(sorted_channels) - len(leftover)
    logger.info(
        "[CHANNEL_SORT] %s reset re-layout: %d channels processed, %d moved",
        mode.upper(),
        placed,
        channels_moved,
    )
    return (
        {
            "channels_processed": placed,
            "channels_moved": channels_moved,
            "drift_details": drift_details,
        },
        leftover,
    )
