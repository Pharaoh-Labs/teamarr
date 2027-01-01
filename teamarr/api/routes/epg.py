"""EPG generation endpoints."""

import json
import logging
import queue
import threading
from datetime import date, datetime

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse

from teamarr.api.dependencies import get_sports_service
from teamarr.api.models import (
    EPGGenerateRequest,
    EPGGenerateResponse,
    EventSearchResult,
    GameDataCacheClearResponse,
    GameDataCacheStats,
    MatchCorrectionRequest,
    MatchCorrectionResponse,
    MatchStats,
)
from teamarr.consumers.generation import run_full_generation
from teamarr.consumers.generation_status import (
    complete_generation,
    fail_generation,
    get_status,
    is_in_progress,
    request_cancellation,
    start_generation,
    update_status,
)
from teamarr.consumers.media_refresh_status import get_status as get_media_refresh_status
from teamarr.consumers.stream_match_cache import (
    StreamMatchCache,
    compute_fingerprint,
    event_to_cache_data,
)
from teamarr.database import get_db
from teamarr.database.channels.crud import count_active_managed_channels
from teamarr.database.leagues import get_all_leagues
from teamarr.database.settings import get_dispatcharr_settings, get_epg_settings
from teamarr.database.stats import (
    get_epg_analysis_stats,
    get_match_stats_summary,
)
from teamarr.database.stats import (
    get_failed_matches as db_get_failed,
)
from teamarr.database.stats import (
    get_matched_streams as db_get_matched,
)
from teamarr.dispatcharr import get_dispatcharr_connection
from teamarr.services import SportsDataService
from teamarr.utilities.call_metrics import explicit_attempts

logger = logging.getLogger(__name__)

router = APIRouter()


# =============================================================================
# EPG Generation endpoints
# =============================================================================


@router.get("/epg/media-refresh/status")
def get_media_refresh_progress() -> dict:
    """Return status for the active background media-server refresh batch."""
    return get_media_refresh_status()


@router.post("/epg/generate", response_model=EPGGenerateResponse)
def generate_epg(
    request: EPGGenerateRequest,
    service: SportsDataService = Depends(get_sports_service),
):
    """Generate full EPG using the unified generation workflow.

    This endpoint calls run_full_generation() which handles:
    - M3U refresh
    - Team and event group processing
    - XMLTV generation and file output
    - Dispatcharr integration
    - Channel lifecycle (deletions, reconciliation, cleanup)

    For real-time progress, use GET /epg/generate/stream instead.
    """

    # Get Dispatcharr connection if configured (not just client)
    # Must use get_dispatcharr_connection() to get DispatcharrConnection
    # with .m3u, .channels, .epg managers
    with get_db() as conn:
        dispatcharr_settings = get_dispatcharr_settings(conn)

    dispatcharr_client = None
    if dispatcharr_settings.enabled and dispatcharr_settings.url:
        dispatcharr_client = get_dispatcharr_connection(get_db)

    # Check if generation is already running (sync with status endpoint)
    if not start_generation():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Generation already in progress",
        )

    # Progress callback that updates status tracker for polling clients
    def progress_callback(
        phase: str,
        percent: int,
        message: str,
        current: int,
        total: int,
        item_name: str,
    ):
        update_status(
            status="progress",
            phase=phase,
            percent=percent,
            message=message,
            current=current,
            total=total,
            item_name=item_name,
        )

    try:
        # Run unified generation
        logger.info("[STARTED] EPG generation via API")
        result = run_full_generation(
            db_factory=get_db,
            dispatcharr_client=dispatcharr_client,
            progress_callback=progress_callback,
            manual=True,
        )

        if not result.success:
            logger.error("[FAILED] EPG generation: %s", result.error)
            fail_generation(result.error or "Unknown error")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=result.error or "Generation failed",
            )
    except HTTPException:
        raise
    except Exception as e:
        fail_generation(str(e))
        raise

    logger.info(
        "[COMPLETED] EPG generation: %d programmes, %d teams, %.1fs",
        result.programmes_total,
        result.teams_processed,
        result.duration_seconds,
    )

    # Mark generation as complete in status tracker
    complete_generation(
        {
            "programmes_count": result.programmes_total,
            "teams_processed": result.teams_processed,
            "duration_seconds": result.duration_seconds,
        }
    )

    # Fetch actual match stats from database
    match_stats = MatchStats(
        streams_fetched=0,
        streams_filtered=0,
        streams_eligible=0,
        streams_matched=0,
        streams_unmatched=0,
        streams_cached=0,
        match_rate=0.0,
    )
    if result.run_id:
        with get_db() as conn:
            stats = get_match_stats_summary(conn, run_id=result.run_id)
            totals = stats.get("totals", {})
            match_stats = MatchStats(
                streams_fetched=totals.get("fetched", 0),
                streams_filtered=0,  # Not tracked separately
                streams_eligible=totals.get("fetched", 0),
                streams_matched=totals.get("matched", 0),
                streams_unmatched=totals.get("unmatched", 0),
                streams_cached=totals.get("cached", 0),
                match_rate=totals.get("match_rate", 0.0),
            )

    return EPGGenerateResponse(
        programmes_count=result.programmes_total,
        teams_processed=result.teams_processed,
        events_processed=result.groups_programmes,
        duration_seconds=result.duration_seconds,
        run_id=result.run_id,
        match_stats=match_stats,
    )


@router.get("/epg/generate/status")
def get_generation_status():
    """Get current EPG generation status for polling-based progress.

    Returns JSON with:
    - in_progress: bool - whether generation is running
    - status: str - current status (starting, progress, complete, error, idle)
    - message: str - human-readable message
    - percent: int - progress percentage (0-100)
    - phase: str - current phase (teams, groups, saving)
    - current: int - current item number
    - total: int - total items in current phase
    - item_name: str - name of current item being processed
    """
    return get_status()


@router.post("/epg/generate/cancel")
def cancel_epg_generation():
    """Cancel a running EPG generation.

    Requests cancellation of the current generation run. The generation
    will stop at the next checkpoint between phases.

    Returns 200 if cancellation was requested, 409 if no generation is running.
    """
    if request_cancellation():
        logger.info("[GENERATION] Cancellation requested by user")
        return {"status": "cancelling", "message": "Cancellation requested"}

    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="No generation in progress",
    )


@router.get("/epg/generate/stream")
def generate_epg_stream():
    """Stream EPG generation progress using Server-Sent Events.

    This endpoint calls the unified run_full_generation() function which
    handles the complete EPG workflow including:
    - M3U refresh
    - Team and event group processing
    - XMLTV generation and file output
    - Dispatcharr integration (EPG refresh, channel association)
    - Channel lifecycle (scheduled deletions)
    - Reconciliation (detect issues)
    - History cleanup
    """

    # Check if already in progress
    if is_in_progress():
        err = {"status": "error", "message": "Generation already in progress"}
        return StreamingResponse(
            iter([f"data: {json.dumps(err)}\n\n"]),
            media_type="text/event-stream",
        )

    # Mark as started
    if not start_generation():
        err = {"status": "error", "message": "Failed to start generation"}
        return StreamingResponse(
            iter([f"data: {json.dumps(err)}\n\n"]),
            media_type="text/event-stream",
        )

    # Queue for progress updates (used by SSE stream if client reads it)
    progress_queue: queue.Queue = queue.Queue()

    def run_generation():
        """Run EPG generation in background thread."""
        try:
            # Get Dispatcharr connection if configured (not just client)
            with get_db() as conn:
                dispatcharr_settings = get_dispatcharr_settings(conn)

            dispatcharr_client = None
            if dispatcharr_settings.enabled and dispatcharr_settings.url:
                dispatcharr_client = get_dispatcharr_connection(get_db)

            # Progress callback that updates status and queues for SSE
            def progress_callback(
                phase: str,
                percent: int,
                message: str,
                current: int,
                total: int,
                item_name: str,
            ):
                update_status(
                    status="progress",
                    phase=phase,
                    percent=percent,
                    message=message,
                    current=current,
                    total=total,
                    item_name=item_name,
                )
                progress_queue.put(get_status())

            # Run unified generation
            result = run_full_generation(
                db_factory=get_db,
                dispatcharr_client=dispatcharr_client,
                progress_callback=progress_callback,
                manual=True,
            )

            if result.success:
                # Fetch match stats from database
                match_stats = {}
                if result.run_id:
                    with get_db() as conn:
                        stats = get_match_stats_summary(conn, run_id=result.run_id)
                        totals = stats.get("totals", {})
                        match_stats = {
                            "streams_fetched": totals.get("fetched", 0),
                            "streams_matched": totals.get("matched", 0),
                            "streams_unmatched": totals.get("unmatched", 0),
                            "match_rate": totals.get("match_rate", 0.0),
                        }

                complete_generation(
                    {
                        "success": True,
                        "programmes_count": result.programmes_total,
                        "teams_processed": result.teams_processed,
                        "groups_processed": result.groups_processed,
                        "duration_seconds": result.duration_seconds,
                        "run_id": result.run_id,
                        "match_stats": match_stats,
                    }
                )
            elif result.error == "Cancelled by user":
                # cancel_generation() already called in generation.py
                pass
            else:
                fail_generation(result.error or "Unknown error")

            progress_queue.put(get_status())

        except Exception as e:
            fail_generation(str(e))
            progress_queue.put(get_status())

        finally:
            progress_queue.put({"_done": True})

    # The first frame is read here, before the worker exists (#1164): the
    # generator below runs only once the response is iterated, and a worker
    # that has finished by then left "complete" as the first frame.
    initial_status = get_status()

    # Start generation thread IMMEDIATELY (before returning response)
    # This ensures generation runs even if client doesn't read SSE stream
    generation_thread = threading.Thread(target=run_generation, daemon=True)
    generation_thread.start()

    def generate():
        """Generator function for SSE stream."""
        # The status as it was when the generation started
        yield f"data: {json.dumps(initial_status)}\n\n"

        # Stream progress updates
        while True:
            try:
                data = progress_queue.get(timeout=0.5)

                if data.get("_done"):
                    break

                yield f"data: {json.dumps(data)}\n\n"

            except queue.Empty:
                # Send heartbeat to keep connection alive
                yield ": heartbeat\n\n"

        # Wait for thread to complete
        generation_thread.join(timeout=5)

        # Send final status
        yield f"data: {json.dumps(get_status())}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.get("/epg/xmltv")
def get_xmltv():
    """Serve the most recently generated EPG file.

    Returns the combined XMLTV file from the last EPG generation.
    Use /epg/generate to create/update the EPG.

    Dispatcharr EPG source URL: http://teamarr:9195/api/v1/epg/xmltv
    """
    from pathlib import Path

    from fastapi.responses import FileResponse

    with get_db() as conn:
        epg_settings = get_epg_settings(conn)

    output_path = epg_settings.epg_output_path or "./data/teamarr.xml"
    file_path = Path(output_path)

    if not file_path.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="EPG file not found. Run EPG generation first.",
        )

    return FileResponse(
        path=file_path,
        media_type="application/xml",
        filename="teamarr.xml",
    )


def _parse_date(date_str: str | None) -> date:
    """Parse date string or return today."""
    if not date_str:
        return date.today()
    try:
        return datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid date format. Use YYYY-MM-DD.",
        ) from None


# =============================================================================
# EPG Analysis
# =============================================================================


def _get_combined_xmltv() -> str:
    """Get combined XMLTV content from the generated file.

    Uses the same file that's served to users via /epg/xmltv endpoint,
    guaranteeing consistency between preview and actual output.
    """
    from pathlib import Path

    with get_db() as conn:
        epg_settings = get_epg_settings(conn)

    output_path = Path(epg_settings.epg_output_path)
    if not output_path.exists():
        return ""

    return output_path.read_text(encoding="utf-8")


def _analyze_xmltv(xmltv_content: str) -> dict:
    """Analyze XMLTV content for issues."""
    import re
    import xml.etree.ElementTree as ET
    from collections import defaultdict

    result = {
        "channels": {"total": 0, "team_based": 0, "event_based": 0},
        "programmes": {
            "total": 0,
            "events": 0,
            "pregame": 0,
            "postgame": 0,
            "idle": 0,
        },
        "date_range": {"start": None, "end": None},
        "unreplaced_variables": [],
        "coverage_gaps": [],
    }

    if not xmltv_content:
        return result

    try:
        # Parse with comments
        parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
        root = ET.fromstring(xmltv_content, parser=parser)
    except ET.ParseError:
        return result

    # Count channels
    channels = root.findall("channel")
    result["channels"]["total"] = len(channels)
    for ch in channels:
        ch_id = ch.get("id", "")
        if ch_id.startswith("teamarr-event-"):
            result["channels"]["event_based"] += 1
        else:
            result["channels"]["team_based"] += 1

    # Analyze programmes
    programmes = root.findall("programme")
    result["programmes"]["total"] = len(programmes)

    # Track programmes per channel for gap detection
    channel_programmes: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    unreplaced_vars: set[str] = set()
    var_pattern = re.compile(r"\{[a-z_]+\}")

    min_start = None
    max_stop = None

    for prog in programmes:
        channel_id = prog.get("channel", "")
        start = prog.get("start", "")
        stop = prog.get("stop", "")

        # Track date range
        if start:
            start_date = start[:8]
            if min_start is None or start_date < min_start:
                min_start = start_date
        if stop:
            stop_date = stop[:8]
            if max_stop is None or stop_date > max_stop:
                max_stop = stop_date

        # Get text content for variable checking
        title = prog.findtext("title", "") or ""
        subtitle = prog.findtext("sub-title", "") or ""
        desc = prog.findtext("desc", "") or ""

        # Check for programme type from filler comment (V1 compatibility)
        # Comments look like: <!-- teamarr:filler-pregame -->
        filler_type = None
        for child in prog:
            if callable(child.tag):  # This is a Comment
                comment_text = child.text or ""
                if comment_text.startswith("teamarr:filler-"):
                    filler_type = comment_text.replace("teamarr:filler-", "")
                    break

        if filler_type == "pregame":
            result["programmes"]["pregame"] += 1
        elif filler_type == "postgame":
            result["programmes"]["postgame"] += 1
        elif filler_type == "idle":
            result["programmes"]["idle"] += 1
        else:
            result["programmes"]["events"] += 1

        for text in [title, subtitle, desc]:
            if text:
                matches = var_pattern.findall(text)
                unreplaced_vars.update(matches)

        # Store for gap detection
        if channel_id and start and stop:
            channel_programmes[channel_id].append((start, stop, title or "Unknown"))

    result["unreplaced_variables"] = sorted(unreplaced_vars)
    result["date_range"]["start"] = min_start
    result["date_range"]["end"] = max_stop

    # Detect coverage gaps (> 5 minute gap between programmes)
    from datetime import datetime

    for channel_id, progs in channel_programmes.items():
        # Sort by start time
        progs.sort(key=lambda x: x[0])

        for i in range(len(progs) - 1):
            _, stop1, title1 = progs[i]
            start2, _, title2 = progs[i + 1]

            # Parse times (format: YYYYMMDDHHmmss +ZZZZ)
            try:
                stop1_time = stop1[:14]
                start2_time = start2[:14]

                fmt = "%Y%m%d%H%M%S"
                dt_stop = datetime.strptime(stop1_time, fmt)
                dt_start = datetime.strptime(start2_time, fmt)

                gap_seconds = (dt_start - dt_stop).total_seconds()
                gap_minutes = int(gap_seconds / 60)

                if gap_minutes > 5:  # More than 5 minute gap
                    result["coverage_gaps"].append(
                        {
                            "channel": channel_id,
                            "after_program": title1[:50],
                            "before_program": title2[:50],
                            "after_stop": stop1,
                            "before_start": start2,
                            "gap_minutes": gap_minutes,
                        }
                    )
            except (ValueError, TypeError):
                continue

    return result


@router.get("/epg/analysis")
def get_epg_analysis():
    """Analyze current EPG for issues.

    Returns:
    - Channel counts (team vs event based)
    - Programme counts by type (events, pregame, postgame, idle) from latest run
    - Date range coverage
    - Unreplaced template variables
    - Coverage gaps between programmes
    """
    xmltv = _get_combined_xmltv()
    result = _analyze_xmltv(xmltv)

    # Override programme counts with stats from latest full_epg processing run
    # (XML comments may not survive serialization, so use DB stats instead)

    with get_db() as conn:
        epg_stats = get_epg_analysis_stats(conn)
        if epg_stats:
            result["programmes"]["total"] = (
                epg_stats["programmes_total"] or result["programmes"]["total"]
            )
            result["programmes"]["events"] = epg_stats["programmes_events"] or 0
            result["programmes"]["pregame"] = epg_stats["programmes_pregame"] or 0
            result["programmes"]["postgame"] = epg_stats["programmes_postgame"] or 0
            result["programmes"]["idle"] = epg_stats["programmes_idle"] or 0

        # Get actual managed channel count from database (not XMLTV)
        # This is more accurate as event channels may not be in XMLTV yet

        event_channel_count = count_active_managed_channels(conn)
        result["channels"]["event_based"] = event_channel_count
        result["channels"]["total"] = result["channels"]["team_based"] + event_channel_count

    return result


@router.get("/epg/content")
def get_epg_content(
    max_lines: int = Query(2000, ge=0, le=100000, description="Max lines to return (0 = all)"),
):
    """Get raw XMLTV content for preview.

    Returns the combined XMLTV content as text for display in UI.
    Use max_lines=0 to return the full content without truncation.
    """
    xmltv = _get_combined_xmltv()

    if not xmltv:
        return {"content": "", "total_lines": 0, "truncated": False, "size_bytes": 0}

    lines = xmltv.split("\n")
    total_lines = len(lines)

    # max_lines=0 means no limit
    if max_lines > 0 and total_lines > max_lines:
        truncated = True
        lines = lines[:max_lines]
    else:
        truncated = False

    return {
        "content": "\n".join(lines),
        "total_lines": total_lines,
        "truncated": truncated,
        "size_bytes": len(xmltv.encode("utf-8")),
    }


# =============================================================================
# Match stats endpoints
# =============================================================================


@router.get("/epg/matched-streams")
def get_matched_streams(
    run_id: int | None = Query(None, description="Processing run ID (defaults to latest)"),
    group_id: int | None = Query(None, description="Filter by event group ID"),
    limit: int = Query(500, ge=1, le=10000, description="Max results"),
):
    """Get matched streams from an EPG generation run.

    Returns list of streams that were successfully matched to events.
    """

    with get_db() as conn:
        streams = db_get_matched(conn, run_id=run_id, group_id=group_id, limit=limit)

    return {
        "count": len(streams),
        "run_id": run_id,
        "group_id": group_id,
        "streams": streams,
    }


@router.get("/epg/failed-matches")
def get_failed_matches(
    run_id: int | None = Query(None, description="Processing run ID (defaults to latest)"),
    group_id: int | None = Query(None, description="Filter by event group ID"),
    reason: str | None = Query(None, description="Filter by failure reason"),
    limit: int = Query(500, ge=1, le=10000, description="Max results"),
):
    """Get failed matches from an EPG generation run.

    Returns list of streams that failed to match to events.

    Reasons:
    - unmatched: No event found for stream
    - excluded_league: Matched but event is in non-configured league
    - exception: Stream contains exception keyword
    """

    with get_db() as conn:
        failures = db_get_failed(conn, run_id=run_id, group_id=group_id, reason=reason, limit=limit)

    return {
        "count": len(failures),
        "run_id": run_id,
        "group_id": group_id,
        "reason_filter": reason,
        "failures": failures,
    }


# =============================================================================
# Match Correction Endpoints (Phase 7)
# =============================================================================


@router.post("/epg/streams/correct", response_model=MatchCorrectionResponse)
@explicit_attempts
def correct_stream_match(
    request: MatchCorrectionRequest,
    service: SportsDataService = Depends(get_sports_service),
):
    """Correct an incorrect or failed stream match.

    This creates a user-corrected entry in the cache that takes priority
    over algorithmic matching. User corrections are never auto-purged.

    Use correct_event_id=None to mark a stream as "no event" (explicit skip).
    """

    cache = StreamMatchCache(get_db)

    # Get current cache entry if exists
    current = cache.get(
        group_id=request.group_id,
        stream_id=request.stream_id,
        stream_name=request.stream_name,
    )
    previous_event_id = current.event_id if current else None

    # If correcting to a specific event, fetch the event data
    cached_data = {}
    if request.correct_event_id and request.correct_league:
        # Try to find the event to cache its data
        events = service.get_events(request.correct_league, date.today())
        event = next((e for e in events if e.id == request.correct_event_id), None)
        if event:
            cached_data = event_to_cache_data(event)

    # Apply the correction
    success = cache.set_user_correction(
        group_id=request.group_id,
        stream_id=request.stream_id,
        stream_name=request.stream_name,
        event_id=request.correct_event_id,
        league=request.correct_league,
        cached_data=cached_data,
    )

    fingerprint = compute_fingerprint(request.group_id, request.stream_id, request.stream_name)

    if success:
        logger.info(
            "[CORRECTED] Stream match: group=%d, stream_id=%d, event=%s",
            request.group_id,
            request.stream_id,
            request.correct_event_id,
        )

    return MatchCorrectionResponse(
        success=success,
        fingerprint=fingerprint,
        message="Correction applied" if success else "Failed to apply correction",
        previous_event_id=previous_event_id,
        new_event_id=request.correct_event_id,
    )


@router.delete("/epg/streams/correct/{group_id}/{stream_id}")
def remove_stream_correction(
    group_id: int,
    stream_id: int,
    stream_name: str = Query(..., description="Stream name for fingerprint"),
):
    """Remove a user correction, allowing the stream to be re-matched.

    This deletes the user-corrected cache entry. On next EPG generation,
    the stream will be matched algorithmically again.
    """

    cache = StreamMatchCache(get_db)

    # Check if it's actually a user correction
    entry = cache.get(group_id, stream_id, stream_name)
    if not entry:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No cache entry found for this stream",
        )

    if not entry.user_corrected:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This entry is not a user correction",
        )

    # Remove the correction
    success = cache.remove_user_correction(group_id, stream_id, stream_name)

    fingerprint = compute_fingerprint(group_id, stream_id, stream_name)

    if success:
        logger.info(
            "[DELETED] Stream correction: group=%d, stream_id=%d",
            group_id,
            stream_id,
        )

    return {
        "success": success,
        "fingerprint": fingerprint,
        "message": "Correction removed" if success else "Failed to remove correction",
    }


@router.get("/epg/events/search")
@explicit_attempts
def search_events(
    league: str | None = Query(None, description="Filter by league code"),
    team: str | None = Query(None, description="Search by team name"),
    target_date: str | None = Query(None, description="Target date (YYYY-MM-DD)"),
    limit: int = Query(50, ge=1, le=200, description="Max results"),
    service: SportsDataService = Depends(get_sports_service),
):
    """Search events for manual match correction UI.

    Returns events matching the search criteria. Use this to find the
    correct event when manually correcting a failed or incorrect match.
    """

    target = _parse_date(target_date) if target_date else date.today()
    results: list[EventSearchResult] = []

    # Get league info for display names
    with get_db() as conn:
        all_leagues = {lg["league_code"]: lg for lg in get_all_leagues(conn)}

    # If league specified, search only that league
    if league:
        leagues_to_search = [league]
    else:
        # Search top leagues (limit to prevent too many API calls)
        leagues_to_search = ["nfl", "nba", "nhl", "mlb", "eng.1", "mls"]

    for lg in leagues_to_search:
        try:
            events = service.get_events(lg, target)
        except Exception as e:
            logger.debug("[EPG] Event search failed for league=%s: %s", lg, e)
            continue

        for event in events:
            # Filter by team name if specified
            if team:
                team_lower = team.lower()
                home_name = event.home_team.name.lower() if event.home_team else ""
                away_name = event.away_team.name.lower() if event.away_team else ""
                if team_lower not in home_name and team_lower not in away_name:
                    continue

            lg_info = all_leagues.get(lg, {})
            results.append(
                EventSearchResult(
                    event_id=event.id,
                    event_name=event.name,
                    league=lg,
                    league_name=lg_info.get("display_name"),
                    start_time=event.start_time.isoformat(),
                    home_team=event.home_team.name if event.home_team else None,
                    away_team=event.away_team.name if event.away_team else None,
                    status=event.status.state if event.status else None,
                )
            )

            if len(results) >= limit:
                break

        if len(results) >= limit:
            break

    return {
        "count": len(results),
        "target_date": target.isoformat(),
        "events": [r.model_dump() for r in results],
    }


# =============================================================================
# Game Data Cache endpoints
# =============================================================================


@router.get("/game-data-cache/stats", response_model=GameDataCacheStats)
def get_game_data_cache_stats(
    service: SportsDataService = Depends(get_sports_service),
):
    """Get game data cache statistics.

    Returns stats about cached schedules, scores, and event data from providers.
    This cache is separate from the Team & League Directory.
    """
    stats = service.cache_stats()
    return GameDataCacheStats(
        total_entries=stats.get("total_entries", 0),
        active_entries=stats.get("active_entries", 0),
        expired_entries=stats.get("expired_entries", 0),
        hits=stats.get("hits", 0),
        misses=stats.get("misses", 0),
        hit_rate=stats.get("hit_rate", 0.0),
        pending_writes=stats.get("pending_writes", 0),
        pending_deletes=stats.get("pending_deletes", 0),
    )


@router.post("/game-data-cache/clear", response_model=GameDataCacheClearResponse)
def clear_game_data_cache(
    service: SportsDataService = Depends(get_sports_service),
):
    """Clear the game data cache.

    Removes all cached schedules, scores, odds, and event data.
    Forces fresh data to be fetched from ESPN and TheSportsDB on next
    EPG generation.

    Use this when:
    - Scores or game results appear incorrect
    - You want to force a complete refresh of sports data
    - After a TTL-related bug fix to clear stale entries

    Note: This does NOT clear the Team & League Directory (use the
    separate refresh for that) or stream match results.
    """
    stats = service.cache_stats()
    entries_before = stats.get("total_entries", 0)

    service.clear_cache()

    logger.info("[CACHE] Game data cache cleared: %d entries removed", entries_before)

    return GameDataCacheClearResponse(
        success=True,
        entries_cleared=entries_before,
        message=f"Cleared {entries_before} entries. Fresh data will be fetched on next generation.",
    )
