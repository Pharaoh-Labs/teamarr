"""Broadcaster teams (#1172) endpoints.

CRUD over ``broadcaster_teams``: which team(s) a channel belongs to, read by
feed identification for a stream the provider's broadcast list and the stream
name say nothing about. Changes take effect on the next EPG generation.
"""

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field

from teamarr.database import get_db
from teamarr.database.broadcaster_teams import (
    InvalidBroadcasterTeam,
    create_broadcaster_team,
    delete_broadcaster_team,
    list_broadcaster_teams,
    update_broadcaster_team,
)

router = APIRouter(prefix="/broadcaster-teams", tags=["Broadcaster Teams"])


class BroadcasterTeamRef(BaseModel):
    """One team of a row; ``name`` is None when the team cache does not know the key."""

    key: str
    name: str | None = None


class BroadcasterTeamModel(BaseModel):
    """A channel text and the team(s) whose feed it is."""

    id: int
    match_text: str
    team_keys: list[str]
    teams: list[BroadcasterTeamRef]


class BroadcasterTeamWrite(BaseModel):
    match_text: str = Field(
        ...,
        max_length=200,
        description="Compared with a matched stream's name, tvg-id and tvg-name",
    )
    team_keys: list[str] = Field(
        ..., max_length=50, description="Teams as 'provider:league:provider_team_id'"
    )


class BroadcasterTeamListResponse(BaseModel):
    broadcaster_teams: list[BroadcasterTeamModel]
    total: int


@router.get("", response_model=BroadcasterTeamListResponse)
def list_rows():
    """Every broadcaster team row, ordered by its text."""
    with get_db() as conn:
        rows = list_broadcaster_teams(conn)
    return BroadcasterTeamListResponse(
        broadcaster_teams=[BroadcasterTeamModel(**row) for row in rows], total=len(rows)
    )


@router.post("", response_model=BroadcasterTeamModel, status_code=status.HTTP_201_CREATED)
def create_row(body: BroadcasterTeamWrite):
    """Add a row. The text needs three letters or digits and at least one team."""
    try:
        with get_db() as conn:
            row = create_broadcaster_team(conn, body.match_text, body.team_keys)
    except InvalidBroadcasterTeam as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return BroadcasterTeamModel(**row)


@router.put("/{row_id}", response_model=BroadcasterTeamModel)
def update_row(row_id: int, body: BroadcasterTeamWrite):
    """Replace a row's text and teams."""
    try:
        with get_db() as conn:
            row = update_broadcaster_team(conn, row_id, body.match_text, body.team_keys)
    except InvalidBroadcasterTeam as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Row {row_id} not found")
    return BroadcasterTeamModel(**row)


@router.delete("/{row_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_row(row_id: int):
    """Remove a row. A team already recorded on a stream stays until the stream is re-resolved."""
    with get_db() as conn:
        deleted = delete_broadcaster_team(conn, row_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Row {row_id} not found")
