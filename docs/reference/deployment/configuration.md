---
title: Configuration
parent: Deployment
grand_parent: Technical Reference
nav_order: 2
---

# Configuration

Teamarr is configured via environment variables in your `docker-compose.yml` file. Most settings have sensible defaults and don't need to be changed.

## General Settings

| Variable | Default | Description |
|----------|---------|-------------|
| `PORT` | `9195` | The port Teamarr listens on. `docker-compose.yml` maps `9195:9195` by default. |
| `TZ` | EPG timezone setting | UI timezone for date/time display. When unset, falls back to the EPG timezone configured in Settings (default `America/New_York`). `USER_TIMEZONE` is accepted as an alias. |
| `LOG_LEVEL` | `INFO` | Console log level: `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `LOG_FORMAT` | `text` | Log format: `text` or `json` (for log aggregation systems like ELK, Loki, Splunk) |
| `LOG_DIR` | auto-detected | Override log directory path. See [Log Directory Detection](#log-directory-detection). |
| `SCHEDULER` | `on` | Set to `off` to start the API and UI **without** the background scheduler: no timed generation, backups, or channel resets. Manual generation from the UI still works. Lets a second (dev) instance run beside production without double-firing. Shown as a banner in the UI. |
| `DRY_RUN` | `false` | Set to `true` to resolve and **log** every outbound write — Dispatcharr channel/stream/profile changes and Emby / Jellyfin / Channels DVR / Plex / Silo guide refreshes — without executing it. Reads are unaffected, so a full generation can be exercised against real data. Shown as a banner in the UI. |
| `SKIP_CACHE_REFRESH` | `false` | Skip team/league cache refresh on startup. Set to `true`, `yes`, or `1`. Useful for faster restarts during development. |
| `EPG_INDEX_FETCH_WORKERS` | `10` | Parallel workers for fetching Dispatcharr EPG programs during EPG matching. Lower it if your Dispatcharr instance struggles with concurrent requests. |
| `DATABASE_PATH` | `<project_root>/data/teamarr.db` | Path to the SQLite database (`/app/data/teamarr.db` in Docker). |
| `TEAMARR_CACHE_DIR` | auto-detected | Override the provider EPG cache directory (default `/app/data/epg_cache` in Docker). |
| `API_HOST` / `API_PORT` | `0.0.0.0` / `8000` | Internal API config values; the actual listen address and port are `0.0.0.0` and `PORT`. |
| `ESPN_API_BASE` | `https://site.api.espn.com/apis/site/v2/sports` | Override the ESPN API base URL. |
| `GIT_BRANCH` / `GIT_SHA` | `unknown` | Build metadata shown in the UI. Baked in as build args by the Dockerfile — not normally set by users. |

## ESPN API Settings

These settings control how Teamarr communicates with ESPN's API. Most users don't need to change these defaults.

| Variable | Default | Description |
|----------|---------|-------------|
| `ESPN_MAX_WORKERS` | `100` / `8` / `24` | Maximum parallel workers: 100 for team/event processing, 8 for ESPN cache refresh, 24 for event-match prefetch. ESPN cache refresh caps the configured value at 8; other providers' cache refresh defaults to 50. |
| `ESPN_MAX_CONNECTIONS` | `100` | HTTP connection pool size |
| `ESPN_TIMEOUT` | `10` | Request timeout in seconds |
| `ESPN_RETRY_COUNT` | `3` | Number of retry attempts on failure |

### When to Adjust ESPN Settings

If you experience timeouts or connection failures during cache refresh or EPG generation, you may be hitting **DNS throttling** from your network setup. This commonly affects users with:

- **PiHole** or **AdGuard** DNS filtering
- Custom DNS resolvers with rate limits
- Router-level DNS throttling

**Recommended settings for DNS-throttled environments:**

```yaml
environment:
  - ESPN_MAX_WORKERS=20
  - ESPN_MAX_CONNECTIONS=20
  - ESPN_TIMEOUT=15
```

These lower values reduce the number of parallel DNS lookups, giving your DNS resolver time to process requests without throttling.

{: .note }
ESPN's API has generous rate limits that are practically impossible to hit. Connection issues are almost always caused by local DNS or network constraints, not ESPN throttling.

## MLB Stats API Settings

Controls for the MLB Stats provider (MiLB leagues).

| Variable | Default | Description |
|----------|---------|-------------|
| `MLBSTATS_MAX_CONNECTIONS` | `20` | HTTP connection pool size |
| `MLBSTATS_TIMEOUT` | `15` | Request timeout in seconds |
| `MLBSTATS_RETRY_COUNT` | `3` | Number of retry attempts on failure |

## Supabase API Settings

Controls for the Supabase provider (Supabase-backed leagues such as the Canadian Baseball League). Credentials are normally discovered automatically from each league's website; the per-league variables let you supply them directly and skip that step.

| Variable | Default | Description |
|----------|---------|-------------|
| `SUPABASE_TIMEOUT` | `10.0` | Request timeout in seconds |
| `SUPABASE_RETRY_COUNT` | `3` | Number of retry attempts on failure |
| `{LEAGUE_CODE}_SUPABASE_URL` | — | Supabase project URL for a specific league (e.g. `CBL_SUPABASE_URL`). Bypasses automatic credential discovery. |
| `{LEAGUE_CODE}_SUPABASE_API_KEY` | — | Supabase API key for a specific league (e.g. `CBL_SUPABASE_API_KEY`). |

## Logging

Teamarr writes to three rotating log files:

| File | Contents | Rotation |
|------|----------|----------|
| `teamarr.log` | All log messages (DEBUG and above) | 20 MB, then 50 compressed files |
| `teamarr_info.log` | INFO and above: one summary per run and per source | 10 MB, then 20 compressed files |
| `teamarr_errors.log` | Errors only | 10 MB, then 3 compressed files |

The console log level is controlled by the `LOG_LEVEL` environment variable (default: `INFO`). `teamarr.log` always captures `DEBUG` regardless of this setting.

**Which file to read.** Start with `teamarr_info.log`: it holds what each run did, source by source, and reaches back weeks. `teamarr.log` adds the per-stream detail (how a name was classified, why an event was in or out of its window), and an install with many sources writes tens of megabytes of it per run, so it reaches back a day or two.

**Rotated files are gzipped.** A full file becomes `teamarr.log.1.gz`, the one before it `teamarr.log.2.gz`, and so on. The text compresses to about a twentieth of its size, so the three logs together normally stay under 100 MB on disk. Read them with `zcat` or `zgrep`:

```bash
zgrep -h "run=127136" data/logs/teamarr.log.*.gz data/logs/teamarr.log   # one run
zgrep -h "src=42\]" data/logs/teamarr_info.log*                          # one source
```

**Run and source on every line.** A line written during a generation run starts its message with `[run=<id>]`, and while a source is being processed with `[run=<id> src=<source id>]`. `run` is the run's id, the same one a support bundle lists in `recent-runs.json`; `src` is the source's internal id, and the source's name is on its summary lines (`[FILTER] Group '…'`) in the same block. Per-stream lines carry the Dispatcharr stream id (`id=…` or `stream_id=…`).

### Log Directory Detection

The log directory is determined in this order:

1. `LOG_DIR` environment variable (if set)
2. `/app/data/logs` (if `/app/data` exists — Docker default)
3. `<project_root>/logs` (local development fallback)
4. `logs/` relative to the working directory (last resort, if no project root is found)

### Viewing Logs

```bash
# Docker container stdout
docker logs --tail 100 teamarr

# Log file (inside container or data volume)
docker exec teamarr cat /app/data/logs/teamarr.log | tail -100

# Or from data volume on host
tail -n 100 ./data/logs/teamarr.log
```

## Data Paths

| Path | Contents |
|------|----------|
| `/app/data/teamarr.db` | Database — all configuration, teams, templates, history |
| `/app/data/logs/` | Log files (auto-rotating) |
| `/app/data/teamarr.xml` | Generated XMLTV output (single file; path configurable in Settings, default `./data/teamarr.xml`) |
| `/app/data/epg_cache/` | Cached provider EPG files (Xtream EPG matching) |

{: .warning }
**Never delete `teamarr.db`** — it contains all your configuration. Schema upgrades are handled automatically via migrations on startup.
