---
title: Adding a Source
parent: Sources
grand_parent: User Guide
nav_order: 1
redirect_from:
  - /guide/event-groups/creating-groups/
  - /guide/event-groups/creating-groups.html
---

# Adding a Source

Sources connect M3U stream groups to Teamarr's sports data. Each source pulls streams from a Dispatcharr M3U group and matches them to real sporting events.

New sources are created from the [import screen](index#importing-sources) (**Add Stream Source**), which pins the source to an M3U group — you don't pick an account or group inside the editor. The editor has five sections: **Basic Settings**, **Subscription Override**, **Team Filtering**, **Custom Regex**, and **Stream Timezone**.

Channel numbering, channel groups, and channel profiles are *not* per-source settings — they're configured globally (with per-league overrides) under [Channels → Numbering](../channels/numbering) and [Channels → Output](../channels/output).

## Basic Settings

![Source editor — Basic Settings with the three matching toggles](../../assets/images/source-editor-basic.png)

- **Group Name** — the M3U group this source is bound to (read-only; set at import).
- **Display Name** *(optional)* — a friendlier name to show in Teamarr instead of the raw group name.
- **Enabled** — toggle the source on/off without deleting it. Disabled sources are skipped during generation.
- **Matching types** — three independent toggles; at least one must be on (see [Matching Types](index#matching-types)):
  - **Stream name matching** — match streams whose names identify a specific event (`Bills vs Dolphins`).
  - **Team matching** — team-branded streams (e.g. `NHL | Toronto Maple Leafs`) match every event that team plays in the lookahead window. Built-in stream filtering is bypassed for the whole source. Its sub-option **Skip team feeds for streaming-only games** is off by default. Turn it on for a source to skip team-name matches when ESPN lists streaming coverage and no TV coverage. Games with mixed or unknown coverage keep their team matches. Streams matched by event name or by program guide still qualify, and so does a match you corrected yourself.
  - **EPG matching** — static linear channels (`ESPN`, `NBA1`) match events via Dispatcharr's program guide and are time-shared across event channels. Built-in filtering is bypassed. See [EPG Program Matching](../matching/program-matching).

## Subscription Override

By default, sources inherit the global [Subscription](../subscriptions). To override:

1. Edit the source
2. Under **Subscription Override**, uncheck **Use global subscription**
3. The picker automatically seeds from your current global subscription
4. Deselect any leagues or sports you want to exclude, then save

Use **Match Global** at any time to reset the picker back to the current global subscription and start over.

This is useful when a stream source mixes sports and you need to exclude specific leagues from it — for example, excluding MLB from a multi-sport source where the provider labels all streams with the same channel format regardless of sport.

{: .warning }
> An override fully **replaces** the global league set for that source — a league missing from the override won't match here even if globally subscribed.

## Team Filtering

Narrow this source's matches to specific teams:

- **Use default team filter** — inherit the global filter from [Subscriptions → Teams](../subscriptions#default-team-filter).
- Or define a source-specific filter: choose **Include only selected teams** or **Exclude selected teams**, then pick teams. A source-specific filter applies even when the default team filter is switched off. With no teams picked it is not a filter, and the default team filter applies; to leave one source unfiltered, include every team.
- **Include all playoff & All-Star games** — bypass the team filter for postseason and All-Star events, so you never miss them. A league can override this either way in [Per-League Channel Config](../channels/output#per-league-channel-config); the league's choice wins over the source's.

## Custom Regex

Controls how this source's streams are filtered and parsed.

### Stream filters

- **Skip built-in stream filtering** — bypass Teamarr's built-in non-sport filters for this source (automatic when Team or EPG matching is on).
- **Inclusion Pattern** — only process streams matching this regex.
- **Exclusion Pattern** — skip streams matching this regex.

Each is a checkbox that reveals a pattern input when enabled.

### Extraction Patterns

Override how Teamarr parses stream names. By default the built-in classifier handles most formats; use custom patterns when your provider's naming is unusual. Patterns are organized in two tabs by event type:

| Tab | Patterns |
|-----|----------|
| **Team vs Team** | Teams, Date (with optional Month/Day sub-patterns), Time, League |
| **Combat / Event Card** | Fighters, Event Name, Date (with Month/Day), Time |

![Custom Regex — stream filters and extraction patterns with event-type tabs](../../assets/images/source-editor-custom-regex.png)

Each pattern has an enable checkbox — leave it unchecked to use the built-in parser for that field.

Named groups accept both `(?<name>...)` and Python's `(?P<name>...)` syntax. The recognized names are `team1`/`team2` (Teams), `fighter1`/`fighter2` (Fighters), `date` or `month`/`day`/`year` (Date), `time` or `hour`/`minute`/`ampm` (Time), `league` (League), and `event_name` (Event name). When the recognized named groups are present they take precedence, so extra unnamed groups — like a `(vs|v)` separator — are safe. Without named groups, the first capture group is used (first two for Teams/Fighters).

**Date patterns describe a format, not a literal date.** The best way to write one is with component groups that declare the format structurally — `(?P<day>\d{1,2})/(?P<month>\d{1,2})/(?P<year>\d{2,4})` says "day-first, then month, then year" and can never be misread. A single `(?P<date>...)` blob also works: Teamarr learns the source's format from the whole group before matching (one `16/07` in the list proves the source is day-first, so `05/07` parses as July 5). When the format can be verified this way, the date strictly gates candidate games (±1 day for provider-timezone boundaries) and a mismatch is reported as `date_mismatch`; when it can't be verified, the date only ranks candidates — it never blocks team matching outright.

**League patterns can capture the name as written.** The captured text is resolved to a league code before it is compared with your subscription, the same way built-in league detection works: a league code (`eng.1`), alias (`EPL`), display name (`Serie A`, `2. Bundesliga`), or any league hint phrase (`Premier League`) all work. A capture that names no known league is kept as-is, so the stream is filtered as **League not in group** with that text shown in the detail. The Pattern Tester shows the raw capture, not the resolved code.

**Tennis groups** use the **Teams** patterns for player pairs — the two named groups become player 1 and player 2 (surname-based matching handles tournament prefixes and extra tokens). The built-in parser also recognizes the `Surname, First - Surname, First` provider format without any configuration.

### Pattern Tester

When editing an existing source, the **Open Pattern Tester** button (edit mode only) opens a workspace that runs your patterns against the group's real stream names. Highlighting is instant client-side JavaScript regex, and each stream also gets a **pipeline verdict badge** computed by the real Python extraction functions: green `✓ pipeline` means the pattern fully extracts (both teams captured, date/time actually parseable); yellow `✗` lists the fields the pipeline would reject even if the regex visually matches. Invalid Python patterns are called out in a banner. Hover a badge to see the extracted values.

The tester also helps you *build* patterns: select text in a stream name to generate a pattern interactively, watch the **learned date format** banner confirm what Teamarr inferred from the samples, and click **Apply to Form** to copy the working patterns back into the editor.

## Stream Timezone & Dates

**Stream timezone.** Optional. Declares the timezone of dates/times embedded in this source's stream names. Timezone markers in the names themselves (e.g., "ET", "PT") are auto-detected — set this only if your provider omits them and uses a different timezone than yours.

For racing, this setting also decides which race weekend and which session a dated stream belongs to. Session dates are compared in your own timezone, so a stream stamped in another zone has to be placed there first. Example: you are in New York and a UK provider lists the Las Vegas race as `F1 Driver Cams: Onboard @ 22 Nov 02:30 AM London`. The race starts at 11 PM on 21 Nov in New York; read as written, 22 Nov is a day with no session and the stream does not match. With **Stream Timezone** set to `Europe/London` on that source, the stream matches the race, and a practice-night stream stamped `19 Nov 11:00 PM` lands on Practice 1 instead of Practice 2. A zone code in the name (`UTC`, `ET`, …) is used on its own and wins over this setting; a word such as "London" is not read as a zone. A name with a date but no time is compared as written.

**Dates are written day/month.** Off by default. A date written with slashes is read month/day, so `2/1` is 1 February. Turn this on for a provider that writes 2 January as `2/1`; its stream names then read `21/12` as 21 December and `2/1` as 2 January. Without it, a day/month source's streams fail with **Date mismatch** during the first twelve days of each month, and carry no date at all on the other days. Only dates written with a slash are affected: a month name (`2 Jan`), an ISO date and a dotted date are read as before. Teamarr does not guess this from the stream names, because a name like `2/3` fits both orders.

