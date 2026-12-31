"""Numbering exceptions (pinned channel-number blocks, #333) endpoints.

CRUD over ``numbering_exceptions`` plus an effective-layout preview that shows
where today's channels would land under the current blocks. A start belongs
to one block (or one named group); conflicting starts are rejected with a
400 whose detail says what to do instead.
"""

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from teamarr.database import get_db
from teamarr.database.numbering_exceptions import (
    RacingTeamPin,
    StartConflict,
    add_numbering_exception,
    delete_numbering_exception,
    get_numbering_exception,
    get_numbering_exceptions,
    known_segment_codes,
    update_numbering_exception,
)
from teamarr.utilities.playoffs import playoff_choice_label, postseason_choices

router = APIRouter(prefix="/numbering-exceptions", tags=["Numbering Exceptions"])


# =============================================================================
# PYDANTIC MODELS
# =============================================================================


class NumberingExceptionModel(BaseModel):
    """One pinned block."""

    id: int
    scope: str  # 'team' | 'league' | 'sport'
    sport: str
    league_code: str | None = None
    team_name: str | None = None
    provider: str | None = None
    provider_team_id: str | None = None
    start: int
    end: int | None = None
    label: str | None = None
    sort_order: int = 0
    enabled: bool = True
    season_type: str | None = None  # None = any season
    segments: list[str] | None = None  # None = any segment (#1018)
    keyword: str | None = None  # None = any channel (#1018)
    channel_kind: str | None = None  # 'team' | 'event'; None = both (#1224)
    channel_group_id: int | None = None
    channel_group_mode: str | None = None
    display_name: str | None = None
    channel_count: int = 0


class NumberingExceptionCreate(BaseModel):
    """Create a pinned block.

    - team:   provider + team_id (a TeamPicker entry; name/sport resolved from team_cache)
    - league: league_code (sport resolved from leagues)
    - sport:  sport
    """

    scope: str
    start: int = Field(ge=1)
    end: int | None = Field(default=None, ge=1)
    label: str | None = None
    sport: str | None = None
    league_code: str | None = None
    provider: str | None = None
    team_id: str | None = None
    team_league: str | None = None
    season_type: str | None = None
    segments: list[str] | None = None
    keyword: str | None = None
    channel_kind: str | None = None  # 'team' | 'event'; None = both (#1224)
    channel_group_id: int | None = None
    channel_group_mode: str | None = None


class NumberingExceptionUpdate(BaseModel):
    """Update a block's range / label / enabled flag (scope is immutable)."""

    start: int | None = Field(default=None, ge=1)
    end: int | None = Field(default=None, ge=1)
    clear_end: bool = False
    label: str | None = None
    clear_label: bool = False
    enabled: bool | None = None
    # Season condition and channel group (#950). Each is replaced only when
    # its set_* flag is true, so a client that predates them cannot clear them.
    season_type: str | None = None
    set_season_type: bool = False
    # Segments and keyword conditions (#1018), same set_* convention as season.
    segments: list[str] | None = None
    set_segments: bool = False
    keyword: str | None = None
    set_keyword: bool = False
    # Channel kind condition (#1224), same set_* convention.
    channel_kind: str | None = None
    set_channel_kind: bool = False
    channel_group_id: int | None = None
    channel_group_mode: str | None = None
    set_channel_group: bool = False


class LanePreviewModel(BaseModel):
    """Where a lane's current channels would land."""

    id: int | None  # None = default range
    label: str
    start: int
    end: int | None = None
    channel_count: int
    first_number: int | None = None
    last_number: int | None = None
    spills_into_next: bool = False


# =============================================================================
# HELPERS
# =============================================================================

# Short names for the layout strip; feed:<key> and label:<label> show the key / label.
_KEYWORD_LABELS = {
    "main": "main channel",
    "any": "keyword channels",
    "driver": "driver feeds",
    "variant": "other race feeds",
}
_CHANNEL_KIND_LABELS = {"team": "team channels", "event": "event channels"}


def _display_name(conn, exc) -> str:
    if exc.scope == "team":
        return exc.team_name or "?"
    if exc.scope == "league":
        # Configured first, then discovered (#720) — a league_cache-only pin
        # would otherwise render as its raw code ("arg.2").
        row = conn.execute(
            """
            SELECT display_name FROM leagues
            WHERE league_code = ? AND display_name IS NOT NULL
            UNION ALL
            SELECT league_name FROM league_cache
            WHERE league_slug = ? AND league_name IS NOT NULL
            LIMIT 1
            """,
            (exc.league_code, exc.league_code),
        ).fetchone()
        return (row["display_name"] if row else exc.league_code) or "?"
    from teamarr.core.sports import get_sport_display_names_from_db

    names = get_sport_display_names_from_db(conn)
    return names.get(exc.sport) or exc.sport.title()


def _with_counts(conn, exceptions) -> list[NumberingExceptionModel]:
    """Attach display names and how many active channels each block row owns.

    Only event channels are counted (managed team channels are not in this
    list), so a block limited to team channels reads 0 here (#1224).

    Counted per ROW — the row a channel actually resolved to — not per lane.
    Group members share one lane, so a per-lane count put the whole block's
    total on every member: a playoffs-only NBA row with no channels read
    "7 channels today" because MLB and UFC had seven between them (#950).
    """
    from teamarr.database.channel_numbers import _default_lane, get_all_channels_sorted
    from teamarr.database.numbering_exceptions import LaneResolver

    resolver = LaneResolver.load(conn, _default_lane(conn))
    counts: dict[int, int] = {}
    for ch in get_all_channels_sorted(conn):
        row = resolver.match(
            ch.get("sport"),
            ch.get("league"),
            ch.get("home_team"),
            ch.get("away_team"),
            ch.get("block_season"),
            segment=ch.get("segment"),
            exception_keyword=ch.get("exception_keyword"),
            channel_kind="event",
        )
        if row is not None:
            counts[row.id] = counts.get(row.id, 0) + 1
    return [
        NumberingExceptionModel(
            **{k: v for k, v in exc.__dict__.items() if k not in ("created_at", "updated_at")},
            display_name=_display_name(conn, exc),
            channel_count=counts.get(exc.id, 0),
        )
        for exc in exceptions
    ]


def _member_label(conn, exc) -> str:
    """A block member's name for the layout strip, with its conditions when it
    has any — "NBA (postseason)", "F1 (race/qualifying, driver feeds)",
    "NFL (team channels)" — so a conditioned member does not read as if all of
    the league numbers there (#950, #1018, #1224)."""
    name = _display_name(conn, exc)
    parts = []
    if exc.season_type:
        parts.append(
            f"postseason, {playoff_choice_label(exc.league_code)}"
            if exc.season_type == "playoff"
            else exc.season_type
        )
    if exc.segments:
        parts.append("/".join(exc.segments))
    if exc.keyword:
        parts.append(_KEYWORD_LABELS.get(exc.keyword) or exc.keyword.partition(":")[2])
    if exc.channel_kind:
        parts.append(_CHANNEL_KIND_LABELS.get(exc.channel_kind) or exc.channel_kind)
    return f"{name} ({', '.join(parts)})" if parts else name


# =============================================================================
# ENDPOINTS
# =============================================================================


@router.get("", response_model=list[NumberingExceptionModel])
def list_numbering_exceptions():
    """List pinned blocks in placement order (ascending start)."""
    with get_db() as conn:
        return _with_counts(conn, get_numbering_exceptions(conn))


@router.post("", response_model=NumberingExceptionModel)
def create_numbering_exception(data: NumberingExceptionCreate):
    """Add a pinned block. 400 if the start is already used by another block or
    a condition (season, segments, keyword, channel kind) is invalid.
    ``channel_kind`` limits the block to managed team channels ('team') or
    event channels ('event'); omit it for both."""
    with get_db() as conn:
        try:
            created = add_numbering_exception(
                conn,
                scope=data.scope,
                start=data.start,
                end=data.end,
                label=data.label,
                sport=data.sport,
                league_code=data.league_code,
                provider=data.provider,
                provider_team_id=data.team_id,
                team_league=data.team_league,
                season_type=data.season_type,
                segments=data.segments,
                keyword=data.keyword,
                channel_kind=data.channel_kind,
                channel_group_id=data.channel_group_id,
                channel_group_mode=data.channel_group_mode,
            )
        except (StartConflict, RacingTeamPin) as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
        if created is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Could not add block — check scope, start/end, the season, segments, "
                    "keyword and channel kind conditions, and that the team/league exists"
                ),
            )
        return _with_counts(conn, [created])[0]


@router.get("/preview", response_model=list[LanePreviewModel])
def preview_layout():
    """Effective layout: how many of today's event channels each lane would
    hold and the number span they'd occupy in compact placement (a spill
    indicator). Managed team channels are not counted."""
    from teamarr.database.channel_numbers import _default_lane, get_all_channels_sorted
    from teamarr.database.numbering_exceptions import LaneResolver

    with get_db() as conn:
        resolver = LaneResolver.load(conn, _default_lane(conn))
        lanes = resolver.lanes()
        buckets: dict[int | None, list[dict]] = {lane.id: [] for lane in lanes}
        for ch in get_all_channels_sorted(conn):
            lane = resolver.resolve(
                ch.get("sport"),
                ch.get("league"),
                ch.get("home_team"),
                ch.get("away_team"),
                ch.get("block_season"),
                segment=ch.get("segment"),
                exception_keyword=ch.get("exception_keyword"),
                channel_kind="event",
            )
            buckets[lane.id].append(ch)
        exceptions = {e.id: e for e in get_numbering_exceptions(conn)}

        out: list[LanePreviewModel] = []
        for i, lane in enumerate(lanes):
            n = len(buckets[lane.id])
            if lane.is_default:
                label = "Everything else"
            else:
                exc = exceptions.get(lane.id) if lane.id is not None else None
                members = [
                    _member_label(conn, e) for e in exceptions.values() if e.start == lane.start
                ]
                label = (exc.label if exc and exc.label else "") or " · ".join(members)
                if exc and exc.label and members:
                    label = f"{exc.label}: {' · '.join(members)}"
            first = lane.start if n else None
            last = lane.start + n - 1 if n else None
            next_start = lanes[i + 1].start if i + 1 < len(lanes) else None
            spills = bool(last is not None and next_start is not None and last >= next_start)
            if lane.end is not None and last is not None and last > lane.end:
                spills = True
            out.append(
                LanePreviewModel(
                    id=lane.id,
                    label=label,
                    start=lane.start,
                    end=lane.end,
                    channel_count=n,
                    first_number=first,
                    last_number=last,
                    spills_into_next=spills,
                )
            )
        # Read like the dial: a block may start below (or inside) Everything Else.
        out.sort(key=lambda m: m.start)
        return out


@router.get("/segment-codes", response_model=dict[str, list[str]])
def segment_codes():
    """Segment codes a block's segments condition accepts, by sport."""
    return {sport: list(codes) for sport, codes in known_segment_codes().items()}


@router.get("/postseason-choices")
def postseason_choice_names() -> dict:
    """The two postseason choices a block offers, where they differ (#1412).

    ``leagues`` maps a league whose postseason is wider than its playoff to
    the names of the two choices ("All bowl games" / "CFP only"); ``sports``
    gives general names for a team or sport block in such a league's sport.
    A league or sport that is not listed has one postseason choice.
    """
    return postseason_choices()


@router.put("/{exception_id}", response_model=NumberingExceptionModel)
def update(exception_id: int, data: NumberingExceptionUpdate):
    """Update a block's start / end / label / enabled / season, segments,
    keyword and channel kind conditions / channel group. 400 on a start conflict, 404 for an
    unknown block, 422 when the new range or a condition is invalid."""
    with get_db() as conn:
        if get_numbering_exception(conn, exception_id) is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Block not found")
        try:
            updated = update_numbering_exception(
                conn,
                exception_id,
                start=data.start,
                end=None if data.clear_end else (data.end if data.end is not None else ...),
                label=None if data.clear_label else (data.label if data.label is not None else ...),
                enabled=data.enabled,
                season_type=data.season_type if data.set_season_type else ...,
                segments=data.segments if data.set_segments else ...,
                keyword=data.keyword if data.set_keyword else ...,
                channel_kind=data.channel_kind if data.set_channel_kind else ...,
                channel_group_id=data.channel_group_id if data.set_channel_group else ...,
                channel_group_mode=data.channel_group_mode if data.set_channel_group else ...,
            )
        except StartConflict as e:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e)) from e
        if updated is None:
            raise HTTPException(
                status_code=422,
                detail="Invalid range, segments, keyword or channel kind condition",
            )
        return _with_counts(conn, [updated])[0]


@router.delete("/{exception_id}")
def delete(exception_id: int):
    """Remove a pinned block."""
    with get_db() as conn:
        removed = delete_numbering_exception(conn, exception_id)
    return {"success": removed, "id": exception_id}
