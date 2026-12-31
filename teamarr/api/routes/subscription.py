"""Sports subscription API endpoints.

Global sports/league subscription and template assignment management.
"""

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from teamarr.config import set_league_matchup_order
from teamarr.core.naming import MATCHUP_ORDER_MODES
from teamarr.database import get_db
from teamarr.database.subscription import (
    add_subscription_template,
    delete_league_config,
    delete_subscription_template,
    get_league_configs,
    get_subscription_template,
    get_subscription_templates,
    update_subscription_template,
    upsert_league_config,
)
from teamarr.database.subscription import (
    get_subscription as db_get_subscription,
)
from teamarr.database.subscription import (
    update_subscription as db_update_subscription,
)
from teamarr.providers.espn import COLLEGE_SCOREBOARD_DIVISIONS

router = APIRouter()


# =============================================================================
# PYDANTIC MODELS
# =============================================================================


class SubscriptionResponse(BaseModel):
    """Sports subscription response."""

    id: int = 1
    leagues: list[str] = []
    soccer_mode: str | None = None
    soccer_followed_teams: list[dict] | None = None
    # (#997) source discovery adds sources on its own for these
    auto_source_leagues: list[str] = []
    auto_source_sports: list[str] = []
    updated_at: str | None = None


class SubscriptionUpdate(BaseModel):
    """Update sports subscription request."""

    leagues: list[str] | None = None
    soccer_mode: str | None = None
    soccer_followed_teams: list[dict] | None = None
    auto_source_leagues: list[str] | None = None
    auto_source_sports: list[str] | None = None


class TemplateAssignmentResponse(BaseModel):
    """Subscription template assignment response."""

    id: int
    template_id: int
    sports: list[str] | None = None
    leagues: list[str] | None = None
    template_name: str | None = None


class TemplateAssignmentCreate(BaseModel):
    """Create subscription template assignment."""

    template_id: int
    sports: list[str] | None = None
    leagues: list[str] | None = None


class TemplateAssignmentUpdate(BaseModel):
    """Update subscription template assignment."""

    template_id: int | None = None
    sports: list[str] | None = Field(...)
    leagues: list[str] | None = Field(...)


class TemplateAssignmentListResponse(BaseModel):
    """List of subscription template assignments."""

    templates: list[TemplateAssignmentResponse]
    total: int


class LeagueConfigResponse(BaseModel):
    """Per-league subscription config response."""

    league_code: str
    channel_profile_ids: list[int | str] | None = None
    channel_group_id: int | None = None
    channel_group_mode: str | None = None
    matchup_order: str | None = None  # #692: None = global setting
    included_divisions: list[str] | None = None  # #811: None = every division
    feed_separation_enabled: bool | None = None  # #862: None = global setting
    bypass_filter_for_playoffs: bool | None = None  # #881: None = source/global setting
    bypass_playoff_tournament_only: bool = False  # #1416: CFP / March Madness only
    channel_create_timing: str | None = None  # #851: None = global setting
    channel_pre_buffer_minutes: int | None = None  # #851: None = global buffer


class LeagueConfigUpdate(BaseModel):
    """Update per-league subscription config."""

    channel_profile_ids: list[int | str] | None = None
    channel_group_id: int | None = None
    channel_group_mode: str | None = None
    matchup_order: str | None = None  # #692: 'auto' | 'away_first' | 'home_first'
    included_divisions: list[str] | None = None  # #811: None = every division
    feed_separation_enabled: bool | None = None  # #862: None = global setting
    # #881: True = always include this league's playoff and All-Star games,
    # False = leave them to the team filter, None = source then global setting
    bypass_filter_for_playoffs: bool | None = None
    # #1416: with the bypass True, only the league's playoff tournament skips
    # the team filter (college football: CFP; men's college basketball: the
    # NCAA tournament). Ignored for a league with no narrower playoff.
    bypass_playoff_tournament_only: bool = False
    # #851: 'same_day' | 'before_event', None = global create timing. The
    # buffer is kept for 'before_event' only; None there = the global buffer.
    channel_create_timing: str | None = None
    channel_pre_buffer_minutes: int | None = None


class LeagueDivision(BaseModel):
    """One selectable division of a league's scoreboard fetch (#811)."""

    key: str
    label: str


class LeagueDivisionsResponse(BaseModel):
    """Leagues whose ingest can be narrowed by division, and their divisions."""

    divisions: dict[str, list[LeagueDivision]]


class LeagueConfigListResponse(BaseModel):
    """List of per-league subscription configs."""

    configs: list[LeagueConfigResponse]
    total: int


# =============================================================================
# SUBSCRIPTION ENDPOINTS
# =============================================================================


@router.get(
    "/sports-subscription",
    response_model=SubscriptionResponse,
)
def get_subscription():
    """Get the global sports subscription."""

    with get_db() as conn:
        sub = db_get_subscription(conn)

    return SubscriptionResponse(
        id=sub.id,
        leagues=sub.leagues,
        soccer_mode=sub.soccer_mode,
        soccer_followed_teams=sub.soccer_followed_teams,
        auto_source_leagues=sub.auto_source_leagues,
        auto_source_sports=sub.auto_source_sports,
        updated_at=sub.updated_at,
    )


@router.put(
    "/sports-subscription",
    response_model=SubscriptionResponse,
)
def update_subscription(request: SubscriptionUpdate):
    """Update the global sports subscription."""

    kwargs = {}
    if request.leagues is not None:
        kwargs["leagues"] = request.leagues
    if request.soccer_mode is not ...:
        kwargs["soccer_mode"] = request.soccer_mode
    if request.soccer_followed_teams is not ...:
        kwargs["soccer_followed_teams"] = request.soccer_followed_teams
    if request.auto_source_leagues is not None:
        kwargs["auto_source_leagues"] = request.auto_source_leagues
    if request.auto_source_sports is not None:
        kwargs["auto_source_sports"] = request.auto_source_sports

    with get_db() as conn:
        sub = db_update_subscription(conn, **kwargs)

    return SubscriptionResponse(
        id=sub.id,
        leagues=sub.leagues,
        soccer_mode=sub.soccer_mode,
        soccer_followed_teams=sub.soccer_followed_teams,
        auto_source_leagues=sub.auto_source_leagues,
        auto_source_sports=sub.auto_source_sports,
        updated_at=sub.updated_at,
    )


# =============================================================================
# SUBSCRIPTION TEMPLATE ENDPOINTS
# =============================================================================


@router.get(
    "/subscription-templates",
    response_model=TemplateAssignmentListResponse,
)
def list_subscription_templates():
    """List all global template assignments."""

    with get_db() as conn:
        templates = get_subscription_templates(conn)

    return TemplateAssignmentListResponse(
        templates=[
            TemplateAssignmentResponse(
                id=t.id,
                template_id=t.template_id,
                sports=t.sports,
                leagues=t.leagues,
                template_name=t.template_name,
            )
            for t in templates
        ],
        total=len(templates),
    )


@router.post(
    "/subscription-templates",
    response_model=TemplateAssignmentResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_subscription_template(request: TemplateAssignmentCreate):
    """Add a global template assignment."""

    with get_db() as conn:
        assignment_id = add_subscription_template(
            conn,
            template_id=request.template_id,
            sports=request.sports,
            leagues=request.leagues,
        )
        template = get_subscription_template(conn, assignment_id)

    if template is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Template assignment could not be retrieved after creation",
        )

    return TemplateAssignmentResponse(
        id=template.id,
        template_id=template.template_id,
        sports=template.sports,
        leagues=template.leagues,
        template_name=template.template_name,
    )


@router.put(
    "/subscription-templates/{assignment_id}",
    response_model=TemplateAssignmentResponse,
)
def update_subscription_template_endpoint(assignment_id: int, request: TemplateAssignmentUpdate):
    """Update a global template assignment."""

    with get_db() as conn:
        existing = get_subscription_template(conn, assignment_id)
        if not existing:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Template assignment {assignment_id} not found",
            )

        kwargs = {}
        if request.template_id is not None:
            kwargs["template_id"] = request.template_id
        if request.sports is not ...:
            kwargs["sports"] = request.sports
        if request.leagues is not ...:
            kwargs["leagues"] = request.leagues

        update_subscription_template(conn, assignment_id, **kwargs)
        template = get_subscription_template(conn, assignment_id)

    if template is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Template assignment could not be retrieved after update",
        )

    return TemplateAssignmentResponse(
        id=template.id,
        template_id=template.template_id,
        sports=template.sports,
        leagues=template.leagues,
        template_name=template.template_name,
    )


@router.delete(
    "/subscription-templates/{assignment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_subscription_template_endpoint(assignment_id: int):
    """Delete a global template assignment."""

    with get_db() as conn:
        existing = get_subscription_template(conn, assignment_id)
        if not existing:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Template assignment {assignment_id} not found",
            )

        delete_subscription_template(conn, assignment_id)


# =============================================================================
# SUBSCRIPTION LEAGUE CONFIG ENDPOINTS
# =============================================================================


def _validate_included_divisions(league_code: str, divisions: list[str] | None) -> list[str] | None:
    """Normalize a division selection, or 400.

    None and "every division of this league" both persist as None, so the
    stored config carries an override only while it means something — a
    selection saved today keeps working if ESPN's slate gains a division
    tomorrow only because the full set is spelled as None, not as a list.
    An empty selection is refused rather than silently ingesting nothing.
    """
    if divisions is None:
        return None
    known = COLLEGE_SCOREBOARD_DIVISIONS.get(league_code)
    if not known:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"League '{league_code}' has no selectable divisions",
        )
    valid = {d.key for d in known}
    unknown = [d for d in divisions if d not in valid]
    if unknown:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Unknown divisions {sorted(unknown)}. Valid: {sorted(valid)}",
        )
    if not divisions:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="At least one division must be included",
        )
    kept = [d.key for d in known if d.key in divisions]
    return None if len(kept) == len(valid) else kept


@router.get(
    "/league-divisions",
    response_model=LeagueDivisionsResponse,
)
def list_league_divisions():
    """Leagues whose ingest can be narrowed by division, and their divisions (#811).

    The catalog the per-league UI renders from, so division keys live in one
    place (the ESPN client) rather than being duplicated in the frontend.
    """
    return LeagueDivisionsResponse(
        divisions={
            league: [LeagueDivision(key=d.key, label=d.label) for d in divisions]
            for league, divisions in COLLEGE_SCOREBOARD_DIVISIONS.items()
        }
    )


@router.get(
    "/league-configs",
    response_model=LeagueConfigListResponse,
)
def list_league_configs():
    """List all per-league subscription configs."""

    with get_db() as conn:
        configs = get_league_configs(conn)

    return LeagueConfigListResponse(
        configs=[
            LeagueConfigResponse(
                league_code=c.league_code,
                channel_profile_ids=c.channel_profile_ids,
                channel_group_id=c.channel_group_id,
                channel_group_mode=c.channel_group_mode,
                matchup_order=c.matchup_order,
                included_divisions=c.included_divisions,
                feed_separation_enabled=c.feed_separation_enabled,
                bypass_filter_for_playoffs=c.bypass_filter_for_playoffs,
                bypass_playoff_tournament_only=c.bypass_playoff_tournament_only,
                channel_create_timing=c.channel_create_timing,
                channel_pre_buffer_minutes=c.channel_pre_buffer_minutes,
            )
            for c in configs
        ],
        total=len(configs),
    )


@router.put(
    "/league-configs/{league_code}",
    response_model=LeagueConfigResponse,
)
def upsert_league_config_endpoint(league_code: str, request: LeagueConfigUpdate):
    """Create or update per-league subscription config.

    A full replace: a field left out is stored as NULL, i.e. "inherit".
    ``bypass_filter_for_playoffs`` (#881) overrides the playoff / All-Star
    team-filter bypass for this league: league, then source, then global.
    ``channel_create_timing`` / ``channel_pre_buffer_minutes`` (#851) override
    when this league's event channels are created; deletion stays global.
    """
    if request.matchup_order is not None and request.matchup_order not in MATCHUP_ORDER_MODES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid matchup_order. Valid: {sorted(MATCHUP_ORDER_MODES)}",
        )
    if request.channel_create_timing not in (None, "same_day", "before_event"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid channel_create_timing. Valid: ['before_event', 'same_day']",
        )
    if request.channel_pre_buffer_minutes is not None and not (
        0 <= request.channel_pre_buffer_minutes <= 20160
    ):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="channel_pre_buffer_minutes must be between 0 and 20160",
        )
    included_divisions = _validate_included_divisions(league_code, request.included_divisions)

    with get_db() as conn:
        config = upsert_league_config(
            conn,
            league_code=league_code,
            channel_profile_ids=request.channel_profile_ids,
            channel_group_id=request.channel_group_id,
            channel_group_mode=request.channel_group_mode,
            matchup_order=request.matchup_order,
            included_divisions=included_divisions,
            feed_separation_enabled=request.feed_separation_enabled,
            bypass_filter_for_playoffs=request.bypass_filter_for_playoffs,
            bypass_playoff_tournament_only=request.bypass_playoff_tournament_only,
            channel_create_timing=request.channel_create_timing,
            channel_pre_buffer_minutes=request.channel_pre_buffer_minutes,
        )
    set_league_matchup_order(league_code, config.matchup_order)  # render-time cache (#692)

    return LeagueConfigResponse(
        league_code=config.league_code,
        channel_profile_ids=config.channel_profile_ids,
        channel_group_id=config.channel_group_id,
        channel_group_mode=config.channel_group_mode,
        matchup_order=config.matchup_order,
        included_divisions=config.included_divisions,
        feed_separation_enabled=config.feed_separation_enabled,
        bypass_filter_for_playoffs=config.bypass_filter_for_playoffs,
        bypass_playoff_tournament_only=config.bypass_playoff_tournament_only,
        channel_create_timing=config.channel_create_timing,
        channel_pre_buffer_minutes=config.channel_pre_buffer_minutes,
    )


@router.delete(
    "/league-configs/{league_code}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_league_config_endpoint(league_code: str):
    """Delete per-league subscription config."""

    with get_db() as conn:
        deleted = delete_league_config(conn, league_code)
    set_league_matchup_order(league_code, None)

    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No config found for league '{league_code}'",
        )
