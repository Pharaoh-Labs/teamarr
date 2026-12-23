---
title: Providers
parent: Technical Reference
nav_order: 2
has_children: true
---

# Data Providers

Teamarr uses a priority-based provider system to fetch sports data. When resolving events or teams for a league, the provider with the lowest priority number is tried first.

## Provider Registry

All providers implement the `SportsProvider` interface and are registered in `teamarr/providers/__init__.py` with a priority, factory function, and enabled flag.

```
Request for league data
        │
        ▼
  ProviderRegistry.get_for_league(league)
        │
        ├── ESPN (priority 0)         → supports? → Yes → use ESPN
        ├── Bell Media (priority 20)  → supports? → Yes → use Bell Media
        ├── Squiggle (priority 30)    → supports? → Yes → use Squiggle
        ├── NASCAR (priority 35)      → supports? → Yes → use NASCAR
        ├── MLB Stats (priority 40)   → supports? → Yes → use MLB Stats
        ├── HockeyTech (priority 50)  → supports? → Yes → use HockeyTech
        ├── Supabase (priority 55)    → supports? → Yes → use Supabase
        └── TSDB (priority 100)       → supports? → Yes → use TSDB
```

## Provider Summary

| Provider | Priority | Leagues | Auth | Rate Limit |
|----------|----------|---------|------|------------|
| [ESPN](espn) | 0 | 98 | None (public API) | Generous (DNS is usually the bottleneck) |
| [Bell Media](bellmedia) | 20 | 8 (CFL, CHL, OHL, WHL, QMJHL, AHL, PWHL, IIHF World Juniors) | None (public widget API) | None observed, cached |
| [Squiggle](squiggle) | 30 | 1 (AFL) | None (free) | No hard limit — cache required |
| [NASCAR](nascar) | 35 | 3 | None (public API) | None observed — season schedule cached 6h |
| [MLB Stats](mlbstats) | 40 | 5 | None (public API) | None observed |
| [HockeyTech](hockeytech) | 50 | 9 | Public client keys | None observed |
| [Supabase](supabase) | 55 | 1 (CBL) | None (credentials auto-extracted, cached 7 days) | None observed |
| [TSDB](tsdb) | 100 | 48 | API key in URL path | 30/min free, 100/min premium |

## Provider SOCKS5 Proxy (Optional)

Settings → Proxy can route every registered sports-data provider through a SOCKS5 proxy. It is off by default; individual providers can be excluded while Dispatcharr and media-server traffic always remains direct.

## SportsProvider Interface

All providers implement these methods (defined in `teamarr/core/interfaces.py`):

| Method | Required | Description |
|--------|----------|-------------|
| `name` | Yes | Provider identifier (e.g., `"espn"`) |
| `supports_league(league)` | Yes | Whether this provider handles the given league code |
| `get_events(league, date)` | Yes | All events for a league on a specific date |
| `get_team_schedule(team_id, league, days_ahead)` | Yes | Upcoming schedule for a specific team |
| `get_team(team_id, league)` | Yes | Team details by ID |
| `get_event(event_id, league)` | Yes | Single event by ID |
| `get_team_stats(team_id, league)` | No | Detailed team statistics |
| `get_league_teams(league)` | No | All teams in a league (used by cache refresh) |
| `get_supported_leagues()` | No | List of supported league codes |

## League Mapping

Each league in `schema.sql` maps to a provider via the `provider` and `provider_league_id` columns. The format of `provider_league_id` varies by provider:

| Provider | Format | Example |
|----------|--------|---------|
| ESPN | `sport/league` | `football/nfl`, `soccer/eng.1` |
| Bell Media | league slug | `cfl`, `lhjmq` (QMJHL) |
| Squiggle | `league_code` | `afl` |
| NASCAR | series number | `1` (Cup), `2` (ORAP), `3` (Trucks) |
| MLB Stats | `sport_id` | `11` (Triple-A) |
| HockeyTech | `client_code` | `echl`, `gojhl` |
| Supabase | league website URL | `https://cbl.ca` (credentials are scraped from the site) |
| TSDB | `league_id` | `4488` (IMSA) |

## Design Principles

- **No direct DB access** — providers receive configuration via dependency injection at instantiation
- **Lazy initialization** — providers are created on-demand via factory functions
- **Thread-safe HTTP clients** — connection pooling with configurable limits
- **Exponential backoff** — all providers retry with jitter on failure (base delay 0.5s, capped at 10s)
- **Rate limit handling** — 429 responses trigger longer backoff (5s base, capped at 60s) with Retry-After header support
