---
title: Troubleshooting
parent: User Guide
nav_order: 10
---

# Troubleshooting

Common issues and how to resolve them.

## Stream Matching

### Streams show as "Failed" after generation

Failed streams couldn't be matched to a real sporting event. Click the **Failed** count in the Dashboard's run history to see each stream's failure reason, and use **Fix** to manually match a stream to an event.

![Failed Matches drill-down with per-stream failure reasons and Fix buttons](../assets/images/dashboard-failed-drilldown.png)

Common causes:

- **Stream name too vague** — Names like "Sports 1" or "NBA 3" don't contain team names. Teamarr needs identifiable team or event information (or [EPG program matching](matching/program-matching) for linear channels).
- **League not subscribed** — The stream's league isn't in your [Subscription](subscriptions) (or a Source's subscription override). This is the most common cause — add the league under Subscriptions and regenerate. Newly-created custom leagues are auto-subscribed, but check the Custom Leagues list for a **Not subscribed** badge.
- **Team name mismatch** — Your IPTV provider uses a non-standard name. Add a team alias under [Matching → Custom Rules](matching/) to map it to the official name.
- **Date mismatch** — A date written with slashes (`2/1`) is read in the order its source writes it. Teamarr works the order out from the source's own stream names: dates that only make sense around today as day/month mark the source day-first, and it is remembered for days when the names do not say. A new source is read month/day until its names have shown otherwise (two dates near today, or one with a day above 12). For a source that mixes both orders, use [custom regex extractors](sources/creating-groups#custom-regex) with named groups (`(?P<day>...)/(?P<month>...)`) to state the format. A date written with a dot is read when a time follows it (`11.28 7:00 PM`).
- **Date mismatch on a stream that states its start time** — When a stream name gives a date *and* a time and its timezone is known (a marker such as `ET` in the name, or the source's **Stream Timezone**), Teamarr will not match it to a game more than 14 hours from that time. This stops a stream for tonight's game binding to last night's leg of the same series, or to the same two schools in another sport the next day. If correct matches start failing this way, the source's Stream Timezone is probably set wrong.

### Streams matching the wrong event

- Click the **Matched** count in the Dashboard's run history and use **Fix** on the wrong match to correct it manually — the correction persists as a "User Fixed" match
- **Skip Stream** in that dialog (a "no event" correction) also detaches the stream from the channel it was wrongly attached to, on the next run. If that was the channel's only stream, the channel is removed.
- To take a stream off one channel without changing how it matches, expand the channel under [Managed Channels](dashboard#managed-channels) and use the **×** on the stream's row
- Check [Matching → Custom Rules](matching/) for conflicting league or sport hints
- Verify your stream filters (include/exclude regex) aren't too broad
- Use the preview button on the [Sources](sources/) page to see matches without running a full generation

## Channels

### Channels not appearing in Dispatcharr

1. Verify Dispatcharr integration is connected (Settings → Dispatcharr shows "Connected")
2. Verify an EPG source is selected
3. Run EPG generation and check if streams matched successfully
4. Check [channel lifecycle timing](channels/lifecycle) — channels may not be created yet based on your create timing settings

### Channels disappearing unexpectedly

- Check [delete timing](channels/lifecycle) — channels are deleted based on post-event buffer settings
- Review the **Recently Deleted** section on the [Dashboard](dashboard)
- With "Same day" delete timing, channels are removed at the end of the event's day; events that run past midnight fall back to the post-event buffer

### Channels show red in Dispatcharr

For an **EPG-matched** event channel, **red is usually normal** — it just means no stream is attached *right now*. EPG matching attaches a linear stream (ESPN, FS1…) only within a window around the matched program, controlled by the **Attach before** / **Detach after** buffers on the [Matching](matching/) page (default 60 min each). Outside that window the stream is intentionally detached and the channel goes red. Red *during* an event's window is worth investigating — see [Why some channels show red in Dispatcharr](matching/program-matching#why-some-channels-show-red-in-dispatcharr).

### Channel numbers colliding with existing channels

Teamarr automatically skips numbers used by non-Teamarr channels, but for a clean block set the **Everything Else Start** in [Channels → Numbering](channels/numbering) to a range that doesn't overlap your existing Dispatcharr channels.

### Stale logos in media server

Some media servers (particularly Jellyfin) cache channel logos aggressively. Enable **Scheduled Channel Reset** in [Settings → Advanced](settings/advanced) to periodically purge and recreate channels before your media server's guide refresh.

## Dispatcharr Connection

### "Connection error" when testing

- Verify the URL includes the protocol (`http://` or `https://`)
- Check that Dispatcharr is running and accessible at the specified port
- If using Docker, ensure both containers are on the same network or use the correct IP/hostname
- Check for firewalls blocking the port

### EPG source dropdown is empty

You need to add Teamarr's XMLTV URL as an EPG source in Dispatcharr first. Copy the **EPG URL** from the [Dashboard](dashboard) status strip and add it in Dispatcharr's EPG sources.

## Generation

### ESPN HTTP 403 warning

If ESPN refuses a request with HTTP 403, Teamarr shows a warning on every page.
ESPN schedules and guide data can be incomplete. Each new ESPN 403 restarts
the 15-minute warning window. The page reads Teamarr's health status to show
or clear the warning. This check sends no requests to ESPN.

### Generation takes too long

- Reduce **Event Lookahead** on the [Matching](matching/) page (shorter window = fewer events to check)
- Reduce **Schedule Days Ahead** under [EPG → Team EPG](epg/teams) (fewer days = less schedule data)
- Use per-Source subscription overrides to limit which leagues each source scans
- Refresh the team/league directory if it's stale (Settings → Advanced → Data Caches → **Refresh Directory**)

{: .tip }
The **API Calls** column in the Dashboard's run history turns amber when a sports provider rate-limited the run and red when calls failed. Hover it for which endpoint and status. The number of calls on its own is not a problem indicator.

### Generation fails or shows errors

Check the logs for details:

```bash
# Docker
docker logs --tail 200 teamarr

# Log file (inside container or data volume)
tail -n 200 data/logs/teamarr.log
```

Common causes:
- Network timeout reaching ESPN or TSDB APIs
- Dispatcharr API returning errors (check Dispatcharr logs too)
- A generation is already running — concurrent runs are refused; wait for the active run to finish

## Database & Upgrades

### Startup crash after upgrade

If Teamarr fails to start after pulling a new image, check the logs for migration errors. **Never delete `teamarr.db`** — it contains all your configuration; migrations handle schema changes automatically. If startup still fails, file a bug report with the error message.

### Restoring a backup

Go to [Settings → Advanced](settings/advanced) → Backup & Restore. Upload a `.db` backup file. A backup of your current database is created automatically before restoring. The application needs to be restarted after restore.

## Logs

Teamarr writes to three log files in the `data/logs/` directory:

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

```bash
# View recent logs
docker logs --tail 100 teamarr          # Console output
docker exec teamarr cat data/logs/teamarr.log | tail -100  # Log file
```

## Getting Help

### Support bundle

Use **Support bundle** in the footer to download a redacted diagnostic ZIP. Attach the ZIP to a support request instead of a database backup. It includes configuration, source and subscription diagnostics, the matching library (aliases, detection and exception keywords, condition presets, persistent corrections, and template assignments), recent run and match details, managed-channel ordering evidence, and bounded log excerpts. Stream URLs, M3U account names, passwords, API keys, tokens, template bodies, XMLTV, and provider caches are excluded. Redaction also applies inside JSON-typed settings such as the Emby and Jellyfin server lists.

Managed event-channel records include `owner_type` (`core` or `plugin`). Plugin-owned channels also include `plugin_id`, `plugin_logical_key`, `plugin_adoption_key`, and `plugin_plan_generation`; core channels have null plugin fields. The logical key identifies the current channel, while the adoption key lets a plugin retain a channel across a rename. The bundle does not include plan payloads. Review the ZIP before sharing it: channel names, schedule metadata, and run history may still be present.

From bundle schema version 4, `channels` also carries `managed_team_keyword_channels`: one row per team and exception keyword when [exception keywords are applied to team channels](epg/teams.md#exception-keywords-on-team-channels), with `dispatcharr_channel_id` null while that keyword channel is not present. Team stream membership rows carry `exception_keyword` (null = the team's main channel).

From bundle schema version 5, the log excerpts are three files: `logs/teamarr_info-recent.log` (the last 1 MiB of the INFO-and-above log, which covers several recent runs), and the last 256 KiB each of `teamarr.log` and `teamarr_errors.log`.

The report opens with automatic **signals** — things worth checking before reading further: Dispatcharr disabled, no enabled sources, active teams without a template, the latest generation not completing, a media server whose refresh has failed on consecutive runs (`media_server_refresh_failing`, with the server and last error as evidence), sources that matched none of their streams (`source_matching_zero`) or under half of them (`source_matching_degraded`, info), and no managed channels stored.

The two matching signals read the per-source breakdown on the most recent completed run. A source is only reported once it had at least 10 streams left after filtering — the denominator is streams the matcher was actually asked about, so a source that is merely out of season (streams fetched, all filtered out) stays quiet. Each lists the worst offenders by stream count plus a total, because on a large install a handful of sources legitimately match nothing: generic channel groups like a news or a general-entertainment feed have no fixtures to find.

- **GitHub Issues**: [github.com/Pharaoh-Labs/teamarr/issues](https://github.com/Pharaoh-Labs/teamarr/issues)
- **Discord**: Join the Dispatcharr Discord server — there's a Teamarr channel
