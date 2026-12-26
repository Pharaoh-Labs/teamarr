---
title: API Layer
parent: Architecture
grand_parent: Technical Reference
nav_order: 1
---

# API Layer

Teamarr's backend is a FastAPI application serving a REST API at `/api/v1/` and a React SPA for non-API routes.

## Route Modules

19 route modules with 206 total endpoints, registered in `app.py`:

| Module | Endpoints | Description |
|--------|-----------|-------------|
| `health.py` | 1 | Health check and startup state |
| `teams.py` | 9 | Team CRUD, active/inactive toggling |
| `templates.py` | 8 | Template CRUD, duplication, presets |
| `presets.py` | 5 | Condition preset library |
| `groups.py` | 26 | Event group CRUD, bulk ops, scheduling, soccer leagues |
| `epg.py` | 14 | Team/event EPG generation, status tracking, preview, stats, cancellation |
| `channels.py` | 12 | Channel management, numbering, search, reconciliation |
| `dispatcharr.py` | 8 | Dispatcharr settings, connection test, sync status |
| `cache.py` | 8 | Cache refresh, stats, clearing, game data cache |
| `stats.py` | 5 | Generation run stats, live game stats, homepage widget KPIs, processing history, cleanup |
| `sort_priorities.py` | 10 | Stream ordering rules (m3u, group, regex-based priority) |
| `aliases.py` | 7 | Team alias CRUD for stream matching |
| `keywords.py` | 7 | Game event keywords (pregame, postgame, filler) |
| `detection_keywords.py` | 9 | Detection keyword CRUD, import/export |
| `leagues.py` | 9 | Custom league CRUD |
| `subscription.py` | 9 | Global/per-group subscription config, soccer mode |
| `variables.py` | 4 | Template variable discovery and introspection |
| `backup.py` | 11 | Database backup creation, restore, compression |
| `settings/` | 51 | Settings package: `models.py` plus 14 domain modules (`channel_numbering`, `channelsdvr`, `dispatcharr`, `display`, `emby`, `epg`, `feed_separation`, `jellyfin`, `lifecycle`, `plex`, `silo`, `stream_ordering`, `team_filter`, `update_check`) — includes the media-server routes and the aggregate `GET /settings` in `__init__.py` |

## Application Startup

The lifespan handler in `app.py` orchestrates startup in phases:

1. **INITIALIZING** — Database init and integrity check
2. **LOADING_SETTINGS** — Display settings, timezone from DB
3. **CONNECTING_DISPATCHARR** — Lazy factory initialization
4. **STARTING_SCHEDULER** — Background EPG cron scheduler
5. **READY** — Fully operational; the team/league cache refresh then runs in the background (skippable via `SKIP_CACHE_REFRESH`)

After a successful EPG generation, configured Emby, Jellyfin, and Channels DVR
guide refreshes run in a serialized background batch. Their outcomes are added
to the completed generation's run history without extending generation duration.

## Generation Status

`teamarr/consumers/generation_status.py` provides a global thread-safe state machine for EPG generation progress:

| Phase | Percent | Description |
|-------|---------|-------------|
| `init` | 3% | Generation initiated, M3U refresh |
| `teams` | 5-50% | Processing team EPGs |
| `groups` | 50-93% | Processing event groups |
| `ordering` | 93% | Stream ordering rules |
| `saving` | 95% | Writing XMLTV |
| `dispatcharr` | 96-97% | Dispatcharr EPG refresh + association |
| `lifecycle` | 98% | Channel lifecycle sync |
| `reconciliation` | 99% | Drift detection/repair |
| `cleanup` | 99% | Scheduled deletions, orphan sweeps |
| `complete` | 100% | Done |

Progress is **monotonic** — the percentage never decreases (prevents UI glitches). Cancellation is supported via a flag checked at phase boundaries.

## Per-source generation measurements

`GET /api/v1/stats/runs?run_type=full_epg` returns source measurements in `extra_metrics.groups`.
Each entry describes one source in that run. Unmeasured fields in older runs are absent.

| Field | Meaning |
| --- | --- |
| `elapsed_seconds` | Total time to process the source, including fetch, match, channel updates, and guide output. |
| `provider_wait_seconds` | Time when at least one sports-provider request was active for this source. It includes retries and cooldowns. Parallel requests count once. |
| `fetched`, `after_filter` | Stream counts before and after filters. |
| `matched`, `unmatched` | Distinct stream counts from matching. A stream can match several events. |
| `cached` | Match cache hits, including cached failures. |

Shared data is charged to the source that fetches it. Sources that reuse the data add no provider wait for it.
Playlist and guide reads from Dispatcharr are part of source elapsed time. They are separate from sports-provider wait.
For a baseline, save measurements from several normal runs before changing the matcher.
Compare sources by ID across runs with similar stream counts and cache hit counts.

## Dependencies

`dependencies.py` provides FastAPI dependency injection:

- **`get_sports_service()`** — LRU-cached singleton returning `SportsDataService` with all registered providers

## SPA Fallback

Non-API routes serve the React frontend:
- `/assets/*` — static files (JS, CSS)
- All other paths — `index.html` (client-side routing)

## File Locations

| File | Purpose |
|------|---------|
| `teamarr/api/app.py` | FastAPI app, lifespan, route registration |
| `teamarr/api/routes/` | 19 route modules |
| `teamarr/api/models.py` | Pydantic request/response models |
| `teamarr/api/dependencies.py` | Dependency injection |
| `teamarr/consumers/generation_status.py` | Generation progress state machine |
| `teamarr/api/cache_refresh_status.py` | Cache-refresh progress state |
| `teamarr/api/startup_state.py` | Startup phase tracking |
