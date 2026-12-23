"""Health check endpoint."""

from fastapi import APIRouter

from teamarr.api.startup_state import get_startup_state
from teamarr.config import VERSION, get_source_url
from teamarr.config.runtime import runtime_flags
from teamarr.utilities.provider_health import espn_recently_forbidden, espn_scoreboards_paused

router = APIRouter()


@router.get("/health")
def health_check() -> dict:
    """Report startup status, runtime flags, and recent ESPN refusals."""
    startup_state = get_startup_state()
    startup_info = startup_state.to_dict()

    return {
        "status": "healthy" if startup_state.is_ready else "starting",
        "version": VERSION,
        "source_url": get_source_url(),
        "startup": startup_info,
        # #554: SCHEDULER=off / DRY_RUN=true — read by the UI banner
        "runtime": runtime_flags(),
        "espn_recent_403": espn_recently_forbidden(),
        "espn_scoreboards_paused": espn_scoreboards_paused(),
    }
