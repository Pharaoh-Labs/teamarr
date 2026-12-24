---
title: Advanced
parent: Settings
grand_parent: User Guide
nav_order: 4
---

# Advanced

Backup & restore (including scheduled backups), scheduled channel reset, Gracenote category overrides, and the data caches.

## Backup & Restore

A backup is a **complete copy of the Teamarr database** — teams, templates, sources, settings, history, everything. The card has three sub-sections:

![Settings → Advanced — scheduled backups, backup files, and restore](../../assets/images/settings-advanced.png)

### Scheduled Backups

Automatic backups on a cron schedule:

| Field | Description |
|-------|-------------|
| **Enable Scheduled Backups** | Toggle the schedule on/off |
| **Schedule (Cron Expression)** | Standard cron; presets: Daily 3 AM (`0 3 * * *`), Weekly Sun (`0 3 * * 0`), Monthly 1st (`0 3 1 * *`) |
| **Max backups to keep** | 3 / 5 / 7 / 14 / 30 — the oldest backup is deleted when the limit is exceeded |

Backups are written to `./data/backups` (the path is settable via `PUT /backup/settings`; no UI field).

### Backup Files

**Create Backup** takes a manual backup on demand. A dropdown below lists your backups; selecting one shows its size, date, and **manual**/**scheduled** type badge, with actions for the selected file:

- **Download** the file
- **Restore** from it
- **Protect/unprotect** — a protected backup is excluded from rotation and can't be deleted
- **Delete**

### Restore from File

Upload a `.db` backup file to restore. A backup of your current data is automatically created first (its path is shown in the confirmation toast).

{: .warning }
Restoring a backup replaces ALL current data. Restart the application after a restore.

## Scheduled Channel Reset

For users experiencing stale channel logos in their media server (e.g. Jellyfin). Schedule a periodic purge of all Teamarr channels before your media server's guide refresh; the channels are recreated on the next EPG generation. Leave disabled unless you're seeing this problem.

| Field | Description |
|-------|-------------|
| **Enable Scheduled Channel Reset** | Toggle the periodic reset on/off |
| **Reset Schedule (Cron Expression)** | Standard cron format; presets at 2:30 / 3:30 / 4:30 / 5:30 AM. A plain-English description confirms the expression |

{: .note }
Set this to run shortly *before* your media server's scheduled guide refresh.

## Gracenote Category Overrides

Customize what the `{gracenote_category}` template variable renders for any league — the value professional guides use as the program title ("NFL Football", "NASCAR Cup Series"). Two facts worth knowing: overrides **survive Teamarr updates** (built-in league data is re-seeded on every startup; overrides live separately and always win), and clearing an override restores the built-in value, which is shown alongside each entry.

## Logging

**Console log level** changes the verbosity of the console/`docker logs` stream at runtime — no restart needed. Pick DEBUG for temporary troubleshooting, *arr-style.

Two things to know:

- **It's temporary by design.** A restart returns to the `LOG_LEVEL` environment default (INFO unless overridden). If you want a permanently different level, set `LOG_LEVEL` instead.
- **The log file always captures DEBUG.** `data/logs/teamarr.log` records full debug detail at all times regardless of this setting — if something already went wrong, the debug trail is on disk. See [Logs](../troubleshooting.md#logs) for the three log files and how far back each one reaches.

## Data Caches

Teamarr maintains several caches, each with a tile and a clear/refresh action. Tiles show live counts where available; the Directory tile also shows the last refresh time, duration, and any error.

| Cache | Contents | Action |
|-------|----------|--------|
| **Team & League Directory** | Cached teams and leagues from ESPN and TheSportsDB (enables offline matching) | **Refresh Directory** — pull the latest team/league data. A *Directory Stale* badge appears when the directory is over a week old |
| **Game Data Cache** | Schedules, scores, and odds (shows active entries and pending writes) | **Clear Game Cache** |
| **Stream Match Cache** | Stream-to-event fingerprint matches | **Clear Match Cache** |

{: .note }
The Team & League Directory refreshes automatically on **every startup** unless the `SKIP_CACHE_REFRESH` environment variable is set. Manual refresh is useful after adding new leagues or when team rosters change significantly. Clearing the game-data or match caches forces fresh lookups on the next generation run.

## Matching Performance Overrides

Both matching optimizations are enabled when their environment variables are unset:

| Environment variable | Default behavior | Opt out |
|----------------------|------------------|---------|
| `TEAMARR_TOKEN_INDEX` | Narrow team-versus-team candidates using shared name tokens before scoring | `TEAMARR_TOKEN_INDEX=0` |
| `TEAMARR_NEGATIVE_CACHE` | Reuse eligible failed-match results across generations | `TEAMARR_NEGATIVE_CACHE=0` |

Negative caching applies only to an allowlist of failure reasons. Alias and team-data
changes invalidate cached failures so the next generation can try matching again.
Successful matches and user corrections are preserved during that invalidation.

Explicit `1`, `true`, `yes`, or `on` enables an optimization. Explicit `0`, `false`,
`no`, `off`, or an empty value disables it. Values ignore case and surrounding
whitespace. Change these in your deployment's environment and restart Teamarr;
leaving them unset uses the defaults.

## Database & Run History

Every generation run writes a summary row (counts, duration, status) plus one **detail row per stream** — the matched and unmatched stream lists you drill into from the Dashboard's Generation History. The detail rows are the bulk of the database, and they multiply with your generation interval: a source with 100 streams on a 5-minute schedule writes 28,800 detail rows a day. Retention is pruned automatically after each run on two windows:

| Setting | Default | What it keeps |
|---------|---------|---------------|
| **Per-stream detail (days)** | 7 | The matched/unmatched stream lists behind each run. Older runs keep their summary but lose the drill-down. |
| **Run summaries (days)** | 30 | The run rows themselves. Their totals are folded into the Dashboard's all-time accumulator before deletion, so lifetime counts never shrink. |

Shrinking a window takes effect at the end of the next generation run. The purge works through the backlog in small committed batches, so it needs almost no spare disk space even when the first pass after an upgrade removes millions of rows. Short schedules (every 5–15 minutes) generally want a 1–3 day detail window.

**Deleted channels** are kept for 90 days, so the Channels page can list them under Recently Deleted with their history, and are then removed together with their stream rows. This happens at the end of each run, in the same small batches. A channel that still exists is never removed.

**Compact Database** rewrites the database file so space freed by pruning is returned to the filesystem — SQLite keeps freed pages inside the file otherwise, which is why cutting retention alone does not shrink the file on disk. The card shows the current size and how much is reclaimable. Compaction runs in the background, blocks generation until it finishes (a scheduled run that fires meanwhile is skipped, not failed), and needs free disk space roughly equal to the size the file will have *after* compaction (current size minus reclaimable) while it runs. If the volume does not have that much free, Compact refuses with a message instead of filling the disk — compacting is optional: space freed by pruning is reused by new rows either way, so the file simply stops growing.

**Clear Run History** deletes every run and its detail rows immediately (all-time totals are preserved). Follow it with Compact Database to reclaim the space.
