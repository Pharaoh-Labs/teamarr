"""Silo settings and connection test endpoints (#1396)."""

from fastapi import APIRouter

from teamarr.database import get_db
from teamarr.silo.client import SiloClient

from .models import (
    MASKED_SECRET,
    SiloConnectionTestRequest,
    SiloConnectionTestResponse,
    SiloSettingsModel,
    SiloSettingsUpdate,
    merge_masked_servers,
    to_model,
)

router = APIRouter()


@router.get("/settings/silo", response_model=SiloSettingsModel)
def get_silo_settings():
    """Get Silo integration settings."""
    from teamarr.database.settings import get_silo_settings

    with get_db() as conn:
        settings = get_silo_settings(conn)

    return to_model(SiloSettingsModel, settings)


@router.put("/settings/silo", response_model=SiloSettingsModel)
def update_silo_settings(update: SiloSettingsUpdate):
    """Update Silo integration settings."""
    from teamarr.database.settings import get_silo_settings, update_silo_settings

    servers = None
    if update.servers is not None:
        with get_db() as conn:
            stored = get_silo_settings(conn).servers
        servers = merge_masked_servers([s.model_dump() for s in update.servers], stored)

    with get_db() as conn:
        update_silo_settings(conn, enabled=update.enabled, servers=servers)

    with get_db() as conn:
        settings = get_silo_settings(conn)

    return to_model(SiloSettingsModel, settings)


@router.post("/silo/test", response_model=SiloConnectionTestResponse)
def test_silo_connection(request: SiloConnectionTestRequest | None = None):
    """Test connection to a Silo server. Nothing is refreshed.

    With no request (or no `url`), tests the first saved server. A masked
    API key ("********") resolves only against the saved server whose URL
    exactly matches the request: falling back to another server's key would
    send that credential to whatever host was just typed into the URL field.
    """
    from teamarr.database.settings import get_silo_settings

    with get_db() as conn:
        saved = get_silo_settings(conn)

    if not request or not request.url:
        first = saved.servers[0] if saved.servers else None
        url = (first.url if first else "") or ""
        api_key = (first.api_key if first else "") or ""
        source_id = (first.source_id if first else "") or ""
        guide_source_id = (first.guide_source_id if first else "") or ""
    else:
        url = request.url
        api_key = request.api_key or ""
        if api_key == MASKED_SECRET:
            match = next((s for s in saved.servers if s.url == url), None)
            api_key = (match.api_key if match else "") or ""
        source_id = request.source_id or ""
        guide_source_id = request.guide_source_id or ""

    client = SiloClient(
        base_url=url, api_key=api_key, source_id=source_id, guide_source_id=guide_source_id
    )
    result = client.test_connection()

    return SiloConnectionTestResponse(
        success=result.get("success", False),
        ids_checked=result.get("ids_checked", False),
        source_name=result.get("source_name"),
        guide_source_name=result.get("guide_source_name"),
        error=result.get("error"),
    )
