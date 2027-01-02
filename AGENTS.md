# Agent Instructions

This project uses **bd** (beads) for issue tracking. Run `bd prime` for full workflow context.

## Support Bundle Contract

When changing support-bundle schemas, archive layout, collection limits, redaction, or signal codes, update the implementation, tests, user documentation, bundled `AGENTS.md`, and this instruction in the same change. Never add a generic database dump or relax exclusions for stream URLs, M3U account names, credentials, or tokens without an explicit security decision. Redaction is key-name based and recurses into JSON-typed columns (`emby_servers`, `jellyfin_servers`, …) — a new column that stores nested credentials as text is covered only because `_sanitize` parses JSON strings (#686); never bypass that path. Key-name redaction alone does not catch a value that appears inside *another* field's text (a pinned-stream name snapshot carrying the M3U account name, #900): the substring pass is fed by `_account_names_from`, and every table that stores an M3U account name (`managed_channel_streams`, `managed_team_channel_streams`, `event_epg_groups.m3u_account_name`) must be unioned into it — add any new one there in the same change. Managed team channel ownership and membership rows are diagnostic evidence, not a reason to include raw stream URLs or account names.

Support-bundle v2 adds `owner_type` and the nullable plugin identity/adoption fields to each bounded managed event-channel row. Keep those fields redacted through `_sanitize`; never include plan payloads or stream URLs to explain ownership.

Support-bundle v4 (#1289) adds `channels.managed_team_keyword_channels` (a managed team's keyword channel reservations: team id, keyword label, tvg-id, number, Dispatcharr id and uuid, sync state; no stream or account data), and team membership rows carry `exception_keyword`. A reader of older bundles must treat the key as optional.

Support-bundle v5 (#1344) adds `logs/teamarr_info-recent.log`, the last 1 MiB of the INFO-and-above log (run and source summaries), ahead of the 256 KiB tails of `teamarr.log` and `teamarr_errors.log`; it passes through `_sanitize` like the others. A reader of older bundles must treat the file as optional.

> **Architecture in one line:** Issues live in a local Dolt database
> (`.beads/dolt/`); cross-machine sync uses `bd dolt push/pull` (a
> git-compatible protocol), stored under `refs/dolt/data` on your git
> remote — separate from `refs/heads/*` where your code lives.
> `.beads/issues.jsonl` is a passive export, not the wire protocol.
>
> See [SYNC_CONCEPTS.md](https://github.com/gastownhall/beads/blob/main/docs/SYNC_CONCEPTS.md)
> for the one-screen overview and anti-patterns (don't treat JSONL as the
> source of truth; don't `bd import` during normal operation; don't
> reach for third-party Dolt hosting before trying the default).

## Generation Catalog Reuse

Channel-source candidate fetching and EPG resolution share one successful Dispatcharr channel-map/EPGData snapshot per generation (#1161, `dispatcharr_catalog_inputs`). Exclude managed event and team output channels before assigning stream slots; preserve per-source group/active-guide/overlap filtering, and fetch stream details only for eligible IDs. `clear_epg_resolution_cache` drops both the shared snapshot and derived resolver inputs; `process_all_groups` also clears account/group name caches. Failed catalog reads are not cached — the managed-id read inside the snapshot is `strict` and raises, because an empty set from a failed read would switch the #512 exclusion off for the run (#1201). The M3U group-name map is the one deliberate exception: a failed `list_groups()` falls back to stored names and that fallback is kept for the run, since retrying per source repeats a failing request once per source. Do not widen stream-detail reads to the whole catalog to implement reuse.

## Quick Reference

Franchise cricket (#1069): IPL, BBL, SA20, MLC and CPL use ESPN numeric series IDs.
Their team lists and schedules come from cached explicit-season scoreboards, not
the unsupported cricket team endpoints. Preserve local team/channel IDs when
migrating provider identities; old event channels retain ownership until normal
retirement. All remaining TSDB leagues require a premium key.

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work atomically
bd close <id>         # Complete work
bd dolt push          # Push beads data to remote
```

## Matching Performance Defaults

Candidate token indexing (`TEAMARR_TOKEN_INDEX`) and negative match caching (`TEAMARR_NEGATIVE_CACHE`) are enabled when unset. Preserve explicit opt-outs (`=0`, also false/no/off/empty) and the existing case-insensitive truthy parsing. Default-enabled failure caching must retain its measured allowlist, exact failure reasons, generation touch, and alias/team-data invalidation; keep scoped schedule-taught invalidation (#1153). On/off parity tests must set `=0` explicitly for the disabled path, rather than unsetting the variable.


## Template Demand

Team statistics, the league rank poll and the days-ahead preview (`enrich_event_preview`) are optional reads, gated by `teamarr/templates/stats_usage.py` from the effective template (#1349). Every rendering path that builds a context — team EPG, team filler, event EPG, event filler, lifecycle channel naming — passes the `TemplateDemand` it computed from the template it will render; never add an unconditional `get_team_stats` or `enrich_event_preview` to a rendering path, and never infer demand from `source.template_id` (the live install had it unset on every source while subscription rules chose the templates). Compute demand from the effective template object: format fields, conditional rows, enabled filler registers and fallbacks, art, channel naming and XMLTV categories, per suffix position. Statistics demand is side-scoped: `{team_record}` fetches the followed team's payload alone, `{opponent_record.next}` the next opponent's alone, and a perspective name (`{home_team_record}`) or matchup condition keeps both sides — classify every variable and condition by side (`_OWN_STATS_VARIABLES` / `_OPPONENT_STATS_VARIABLES` / perspective middle) in the same change. Rank demand is separate from record demand (`get_team_stats(record=, rank=)`); a record-only cache entry carries `RANK_UNCHECKED` so a later rank-dependent read still consults the poll, and a payload read that finds nothing is negative-cached for the payload alone — on ESPN the polls still answer a rank asked from that miss, and the record stays absent, never a 0-0 invented. Facts already on an event or in a valid cache are always used. The template editor preview (`templates/preview.py`) keeps fetching everything. Registry sweeps in `tests/templates/test_template_demand.py` fail when a variable or condition reads statistics or preview fields without being classified in `stats_usage.py` — classify it there in the same change.


## Non-Interactive Shell Commands

**ALWAYS use non-interactive flags** with file operations to avoid hanging on confirmation prompts.

Shell commands like `cp`, `mv`, and `rm` may be aliased to include `-i` (interactive) mode on some systems, causing the agent to hang indefinitely waiting for y/n input.

**Use these forms instead:**
```bash
# Force overwrite without prompting
cp -f source dest           # NOT: cp source dest
mv -f source dest           # NOT: mv source dest
rm -f file                  # NOT: rm file

# For recursive operations
rm -rf directory            # NOT: rm -r directory
cp -rf source dest          # NOT: cp -r source dest
```

**Other commands that may prompt:**
- `scp` - use `-o BatchMode=yes` for non-interactive
- `ssh` - use `-o BatchMode=yes` to fail instead of prompting
- `apt-get` - use `-y` flag
- `brew` - use `HOMEBREW_NO_AUTO_UPDATE=1` env var

<!-- BEGIN BEADS INTEGRATION v:1 profile:minimal hash:7510c1e2 -->
## Beads Issue Tracker

This project uses **bd (beads)** for issue tracking. Run `bd prime` to see full workflow context and commands.

### Quick Reference

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work
bd close <id>         # Complete work
```

### Rules

- Use `bd` for ALL task tracking — do NOT use TodoWrite, TaskCreate, or markdown TODO lists
- Run `bd prime` for detailed command reference and session close protocol
- Use `bd remember` for persistent knowledge — do NOT use MEMORY.md files

**Architecture in one line:** issues live in a local Dolt DB; sync uses `refs/dolt/data` on your git remote; `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/SYNC_CONCEPTS.md for details and anti-patterns.

## Session Completion

**When ending a work session**, you MUST complete ALL steps below. Work is NOT complete until `git push` succeeds.

**MANDATORY WORKFLOW:**

1. **File issues for remaining work** - Create issues for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **PUSH TO REMOTE** - This is MANDATORY:
   ```bash
   git pull --rebase
   git push
   git status  # MUST show "up to date with origin"
   ```
5. **Clean up** - Clear stashes, prune remote branches
6. **Verify** - All changes committed AND pushed
7. **Hand off** - Provide context for next session

**CRITICAL RULES:**
- Work is NOT complete until `git push` succeeds
- NEVER stop before pushing - that leaves work stranded locally
- NEVER say "ready to push when you are" - YOU must push
- If push fails, resolve and retry until it succeeds
<!-- END BEADS INTEGRATION -->
