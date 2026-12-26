---
title: Bell Media
parent: Providers
grand_parent: Technical Reference
nav_order: 8
---

# Bell Media Provider

Bell Media powers TSN's public scores widgets. Teamarr uses the undocumented,
unauthenticated API for Canadian Football League and selected hockey data.

## API Details

| | |
|---|---|
| **Base URL** | `https://next-gen.sports.bellmedia.ca/v2` |
| **Auth** | None |
| **Priority** | 20 |
| **Supported leagues** | CFL, CHL, OHL, WHL, QMJHL, AHL, PWHL, IIHF World Juniors |
| **Rate limit** | None observed. Responses are cached. |

Requests include `brand=tsn` and `lang=en`. The provider uses the league
calendar to resolve a requested date to a weekly or daily schedule group, then filters
that group locally. Event detail uses the numeric TSN event ID. `seasonTypeId` values
are normalized as preseason (0), regular season (1), and postseason (2). The CFL
scoreboard currently reports playoff games as type 1, so Teamarr also recognizes CFL
round titles such as semi-finals, division finals, and the Grey Cup as postseason.
Competitor responses include `seoIdentifier` but no logo URL, so Teamarr uses the TSN
widget CDN at `https://widgets.sports.bellmedia.ca/img/{league}/{seoIdentifier}.webp`
for team artwork across Bell Media-supported leagues. World Juniors instead uses
TSN's country flags. Games with unresolved participants are omitted until both
teams are known. Bell Media reports all tournament rounds as season type 8;
Teamarr leaves the season type unspecified for those games.

World Juniors is an under-20 tournament, and TSN names its teams only by
country ("Sweden", "Finland"). A stream that names an age group is refused
unless the game carries the same one, so Teamarr treats every World Juniors
game as U20: a stream may say "Sweden vs Finland U20" or "Sweden vs Finland",
and both match. A stream naming another age group (U18) does not.

The tournament's own name ends in "Championship", and a bare "Championship"
is the EFL's league hint. "IIHF World Junior Championship: Sweden vs
Finland" was therefore taken for an English league game. "World Junior(s)
(Ice Hockey) Championship(s)" is now named ahead of it and hints World
Juniors. "IIHF World Championship" (the senior tournament) is not claimed:
it has no league here, and it keeps the hints it had.

Team locations from competitor and event data are retained for team matching.
They are not used as venue cities: Bell Media often omits venues, and a team's
location does not establish where a particular game is played.

Team records, home and road records, and win/loss streaks are populated from
current-season division standings where available. Standings are cached per
league and season for 30 minutes; empty current-season standings are cached
for five minutes. Hockey records retain separate overtime and shootout losses
when provided, while the numeric loss count includes all losses. Missing or
inconsistent records are left unset.

Teamarr can optionally route these JSON requests through Settings → Proxy using
a SOCKS5 transport. The direct public API remains the default.

This is an unofficial API discovered from TSN's public scores page. It may
change without notice. The `chl` feed currently covers the Memorial Cup window,
not a full season-wide CHL schedule.

## File Locations

| File | Purpose |
|---|---|
| `teamarr/providers/bellmedia/client.py` | Bell Media HTTP client and cache |
| `teamarr/providers/bellmedia/provider.py` | Bell Media response normalization |
