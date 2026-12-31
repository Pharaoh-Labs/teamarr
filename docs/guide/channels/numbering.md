---
title: Numbering
parent: Channels
grand_parent: User Guide
nav_order: 3
---

# Numbering

How channel numbers are assigned and how channels are ordered within the lineup.

![Channels → Numbering — priority teams, pinned blocks, ordering, and number-stability options](../../assets/images/channels-numbering.png)

The page lists rules **most-specific first** — a channel takes the first rule that
matches it:

1. **[Priority Teams](#priority-teams)** — a team's games float to the top of its league, its sport, or everything.
2. **[Pinned Blocks](#pinned-blocks)** — a team, league, or sport gets its own block of numbers starting wherever you say.
3. **[Sport & League Order](#sport--league-order)** — the lineup order used inside every block and in Everything Else.
4. **[Everything Else](#everything-else)** — the range for whatever no block claims.
5. **[Number Stability](#number-stability)** — whether numbers may move while a game is live (global; applies inside all of the above).

Priority Teams, Pinned Blocks, and Sport & League Order save as you edit; Everything
Else, Keyword Sub-Channels and Number Stability save with the button at the bottom.

## Priority Teams

Add a team and its games float to the top of a scope you pick per team:

| Scope | Meaning |
|-------|---------|
| **Top of its league** (default) | First among that league's games; the sport and league order is untouched. Pin MLB at 550 and set the Brewers here, and every Brewers game sits at the start of the MLB block. |
| **Top of its sport** | First among every league in the sport — Tigers above all baseball, MiLB included. |
| **Top of everything** | Ahead of every sport and league. (This was the only behaviour before v2.15; existing entries were kept on it.) |

A team floats up wherever it plays (league and cup), matched by name within its sport. Pinned blocks are carved out *after* the lineup is sorted, so a priority team only moves relative to the other channels in the same block. This is purely an ordering preference — it has no connection to the [Teams](../epg/teams) page or EPG generation.

## Pinned Blocks

A pinned block gives a **team**, **league**, or **sport** its own block of channel numbers starting at a number you choose. For example:

| Start | Scope | Result |
|-------|-------|--------|
| 800 | Team · Detroit Lions | The Lions team channel and every Lions game, from 800 |
| 850 | Group "Big events" · FIFA World Cup, Olympics | Both competitions share one block from 850 |
| 1700 | League · NFL | Every other NFL game from 1700 |
| 8000 | *(Everything Else start)* | Everything else |

**Add block** picks the scope (the team picker, a league, or a sport), a start channel, and optionally a group name. Blocks that share a group name *and* start share one block of numbers — type an existing group's name and its start fills in.

Rules:

- **Most specific wins.** A channel goes to the team block if either team is pinned, else the league block, else the sport block, else Everything Else. When both teams are pinned, the **home** team's block wins.
- **A block can start anywhere** — above, below, or inside the Everything Else range. Everything Else flows around it (range 101+, Lions at 105: everything else uses 101–104, the Lions block 105–106, everything else resumes at 107).
- **Each start belongs to one block.** Teamarr refuses a second block at a start that's already taken unless both carry the same group name (then they share it). Pinning "Brewers at 550" *and* "MLB at 550" is not a way to put the Brewers first — it would merge both into one block in normal lineup order. To float a team to the top of its league's block, add it under [Priority Teams](#priority-teams); to give it its own numbers, pick a different start.
- **A team pin follows the team everywhere** — league games and cup games alike, matched by name within the sport (the same rule Priority Teams use).
- **Racing teams can't be pinned.** Racing events (F1, NASCAR, IndyCar, MotoGP) have no home or away team to match; both sides hold a placeholder named after the event, so a constructor such as Red Bull never matches a channel. Teamarr refuses a team block for a racing team. Pin the racing league instead.
- **Feeds stay together.** Home/away feeds and keyword variants of one game land on adjacent numbers inside the block, exactly as in Everything Else.
- **Blocks spill forward.** A block with more channels than room simply continues past its start; the next block skips over it (you'll see a ⚠ in the effective-layout preview). Set an **end channel** (under *advanced*) if you'd rather overflow into Everything Else.
- **Disable** a block with its switch to keep it without applying it.
- **A block can be limited to one season.** Set **Season** to Preseason, Regular season or Postseason and the block takes only those games; the league's other games number as if the block were not there. "NBA · Postseason at 900" with no other NBA block puts playoff games at 900 and regular-season games in Everything Else. If the same league also has an *Any season* block, the season block wins for its games. The NBA play-in counts as postseason. Games whose provider reports no season type only ever match *Any season* blocks.
- **Postseason can be narrowed to the playoff.** In two leagues the postseason is wider than the playoff, and there a second choice appears next to Season once it is set to Postseason. College football: **All bowl games** or **CFP only** (every round of the College Football Playoff, without the other bowls). Men's college basketball: **All postseason** or **March Madness only** (the NCAA tournament, without the College Basketball Crown). The narrow choice outranks the wide one for the same league, so "CFP only at 900" and "All bowl games at 950" can sit side by side. A team or sport block in football or basketball gets the same choice in general words (**All postseason** / **Playoffs only**). Every other league has one postseason and no second choice. Conference tournaments in college basketball are regular-season games and match neither. A channel made before this choice existed is recognised from the next run that matches one of its streams.
- **A block can be limited to segments and a keyword.** Both sit under **Advanced** in the Add dialog. **Segments** takes comma-separated session or card codes (`race, qualifying, sprint`), and the block then holds only those. The field shows only for sports that have segments (racing and MMA), and only known codes for that sport are accepted (`qualifying`, not `qualy`; `main_card` is rejected on an F1 block). **Keyword** limits the block to the main channel (*Main channel only*), any keyword channel, all driver feeds, all other race feeds, one named race feed, or one specific keyword. The race-feed choices appear only for leagues that have race feeds. For F1 you could put Race, Qualifying and Sprint main channels at 1200, driver feeds at 1300, other feeds at 1400, and leave practice to a plain F1 block. When several blocks of the same league fit a channel, the most specific keyword wins (one named race feed, then one named keyword, then driver or other race feeds, then any keyword channel, then main only, then no keyword). So a more specific block wins over a general one: with **Keyword** left at *Any channel* on a Qualifying block and a separate driver-feeds block, the Qualifying channel and its 4K keyword channel sit in the first and the driver feeds in the second. A *Main channel only* block takes no keyword channel at all. Ties go to the block with segments, then the block with a season, then the lower start. A league block whose only condition is `keyword = main` also takes that league's team channels and any channel without a keyword. A racing event with no session data carries no segment, so it matches no segments block.
- **A block can be limited to event channels or team channels.** **Applies to**, also under **Advanced**, takes *All channels* (the default), *Event channels only* or *Team channels only*. A league or sport block normally takes both that league's game channels and its [managed team channels](#managed-team-epg-channels); with this limit you can keep them in two bands. For NFL games from 1710 and NFL team channels from 1750, add two NFL league blocks: one starting at 1710 set to *Event channels only*, and one starting at 1750 set to *Team channels only*. When a limited block and an unlimited block of the same league both fit a channel, the limited one wins. The "channels today" count on a block is of event channels, so it is not shown for a team-channels block. A block's channel group applies to event channels only; team channels keep the group from their own settings.
- **A block can have its own channel group.** Enter a group name such as `Favourite Teams`, or a pattern such as `09 TEAMARR {league}`, and the block's channels go to that group instead of the one set under [Output](output); the group is created in Dispatcharr if it does not exist. A pattern takes the same wildcards as the Output page (`{sport}`, `{league}`, …). This is the **Channel group** field under Advanced in the Add dialog, or the box at the right of each row — not the **Block label**, which only names a block so several pins can share one start.

Block changes are saved immediately and queue a re-grid in Gapped/Strict modes, so they take effect on the next generation. The list is shown in placement order (lowest start first), and the **effective layout** strip under it shows where today's channels would land — Everything Else included, wherever it falls.

Inside every block, channels follow the same [Sport & League Order](#sport--league-order) as Everything Else: priority teams first, then sport and league order, then start time. A **sport** block is the simplest way to keep all of one sport together — soccer at 500 numbers every soccer league back-to-back in your league order, with no per-league starts to maintain.

{: .note }
**Upgrading from Manual mode.** Manual mode's per-league starting channels became league-scoped pinned blocks automatically — same starts, same numbers. Leagues that had no configured start now share Everything Else in lineup order instead of each restarting at the range start (which could hand two leagues the same number).

## Sport & League Order

The order sports and leagues take inside Everything Else and inside every pinned block. Drag sports to reorder; expand a sport to reorder its leagues. Higher in the list = lower channel numbers; games within a league sort by start time; sports and leagues not in the list go last. If a league you subscribe to is missing from the list, a note above it names the league; **Auto-populate** adds it at the end for you to place. Click **Auto-populate** to pre-fill with all currently subscribed sports and leagues.

The full order, applied inside each block and inside Everything Else, is: **Priority Teams (everything) → Sport → Priority Teams (sport) → League → Priority Teams (league) → Event time**, with two deterministic tie-breakers after that — event id, then main channel before its keyword variants (your Spanish feed always sorts right after the main channel).

### Ordering by start time

**Channel order** (in the Number Stability card) chooses what leads the order inside every block:

- **Sport & League order, then start time** (default) groups a block by sport and league, as described above.
- **Start time, then Sport & League order** lists a block in the order games begin, whatever their league — useful for a single "what's on now" group. Sport and league order only settle games that start at the same moment. Priority teams marked *everything* still come first, and a game's feeds and keyword channels still sit together.

Expect more renumbering with start time first: a game that begins earlier than the ones already numbered pushes every later channel down, so numbers move as games come and go. Anything that depends on a fixed channel number (favourites, recordings) will notice. In Gapped and Strict modes the change is applied at a re-layout, which switching the setting queues for the next generation.

## Everything Else

| Field | Description |
|-------|-------------|
| **Everything Else Start** | First channel number for channels no pinned block claims. |
| **Everything Else End** | Last channel number for those channels — leave empty for no upper limit. If a run fills the range, allocation stops there (with a log warning) rather than numbering past the end. Pinned blocks are not limited by it. |

Teamarr automatically **skips numbers already used by non-Teamarr channels** in Dispatcharr (and by pinned blocks that start inside this range), and logs a warning when the configured range overlaps external channels. Setting the start above your existing channels (e.g., 1000 if you use 1–500) is still tidier — contiguous blocks without skips — but collisions are prevented either way.

## Managed Team EPG Channels

Persistent team channels (see [Teams → Managed Channels](../epg/teams#managed-channels)) are numbered from their own range, default `9000` upward, so event-channel blocks never consume it. Set the range here and, optionally, an ordered list of **priority teams** that are numbered first; the rest follow the Sport & League Order. A team, league or sport [pinned block](#pinned-blocks) still wins over this range for teams it covers, unless the block is limited to *Event channels only* under **Applies to**; a block set to *Team channels only* holds team channels and no games. Automatic team numbers follow [Number Stability](#number-stability) like every other channel: Compact re-sorts them every run, Gapped and Strict hold them until the daily re-layout or a manual re-grid. A per-team override on the Teams page pins one outright.

The **Lifecycle** control on the same card chooses between **Persistent** channels, **In season** channels that exist while the team has a game inside the Team EPG look-ahead (**Schedule Days Ahead**, 30 days by default), and **Game days only** channels that appear inside a game's lifecycle window. The last two keep their reserved number, tvg-id and logo while the channel is away; see [Teams → Lifecycle](../epg/teams#lifecycle-persistent-in-season-or-game-days-only). Each team can override it in its edit dialog.

## Keyword Sub-Channels

By default a keyword channel (an [exception keyword](consolidation.md#exception-keywords) set to Sub-Consolidate or Separate) takes a whole number next to its main channel. When a keyword stream turns up after the main channel was numbered, a number has to be found for it and neighbouring channels can move.

**Keyword Sub-Channels** has two switches, both off by default: **Event channels** and **Team channels**. With a switch on, a keyword channel of that kind is numbered from its main channel:

| Channel | Number |
|---------|--------|
| NBA \| BOS/DET | 5012 |
| NBA \| BOS/DET (Spanish) | 5012.1 |
| NBA \| BOS/DET (4K) | 5012.2 |
| NBA \| LAL/GSW | 5013 |

A sub-channel takes no place in the range, so it never moves another channel, and it follows its main channel whenever that is renumbered.

**The decimal comes from the Exception Keywords list.** Counting only keywords that make a channel (Sub-Consolidate or Separate, or [Keyword channel on team channels](../epg/teams.md#exception-keywords-on-team-channels); a keyword that is Ignore everywhere makes none), the first in the list is `.1`, the second `.2`, and so on. A keyword has the same decimal on every event and every team channel. A disabled keyword keeps its place, so switching one off does not shift the others; reordering the list does.

These keep whole numbers:

- **A keyword past the ninth.** One decimal digit holds nine; `.10` is the same number as `.1`.
- **Race feeds.** One session can carry more than nine.
- **A second channel for the same keyword on one event.** A keyword set to Separate gives each stream its own channel; the first takes the decimal.
- **Home and away feed channels.** Each is a main channel in its own right; a keyword channel of a feed is numbered from that feed's channel.
- **A keyword channel that a [pinned block](#pinned-blocks) sends to a different range than its main channel.** The block decides where it goes.

**An event with no main channel.** When only keyword streams have matched, the first keyword channel holds the whole number and later ones take decimals under it. If the main feed appears afterwards, the main channel takes the whole number and that keyword channel moves to its decimal.

Turning a switch off gives every keyword channel a whole number again on the next run. Under Gapped or Strict [stability](#number-stability) the numbers freed or needed by a switch change are tidied at the next daily re-layout, like any other change in those modes.

Team channels: this needs [exception keywords applied to team channels](../epg/teams.md#exception-keywords-on-team-channels). A team's keyword channel then reserves no number in the managed team range.

{: .note }
Dispatcharr accepts decimal channel numbers. Check that your player or media server does before turning this on.

## Number Stability

Controls whether a channel can be **renumbered while its event is live**. Dispatcharr relies on channel numbers staying put, so a game shouldn't jump numbers just because another event started or ended.

| Mode | Behaviour |
|------|-----------|
| **Compact** | Re-sorts every channel into tidy contiguous order on every run (the default). A live channel's number can shift when events start or end. |
| **Gapped (sticky)** | Channels are spaced apart by the **gap size** (e.g. 3 → 101, 104, 107). A new event slots into a free number near where it sorts (filling a gap, or reusing a slot freed by an ended event); existing channels keep their number for the whole event lifecycle. A new event that sorts above everything with no room below is appended to the end of the used range until the next re-layout. |
| **Strict (no drift)** | Existing channels never move. **Every** new event is appended to the end of the used range, regardless of where it would sort. Gaps left by ended events are reclaimed only at the daily reset. |

You can't have perfectly priority-ordered numbers *and* numbers that never move — the sticky modes choose stability between resets and restore ordering at the daily re-layout. If strict ordering at the top of the lineup matters more, keep **Compact**.

In Gapped and Strict modes, existing numbers change outside the daily re-layout only in two edge cases: a channel whose number now **collides with an external Dispatcharr channel** (or falls outside a changed range) is re-placed on the next run, and a keyword-variant channel that ended up numbered *below* its main channel is swapped with it so the main channel always has the lower number.

{: .note }
**Feeds and keyword variants stay together.** When feed separation or exception keywords split an event into multiple channels, they're treated as one block on **adjacent** numbers — the gap is only applied *between* events. With gap size 3, a 3-feed event fills 101–103 and the next event starts at 106 (a full gap always follows the block).

### Daily Re-Layout

To stop gaps accumulating and to restore priority order, a full re-grid runs once per day. It is gated into your generation schedule: the **first generation at or after the configured reset time** re-grids every channel, then it won't run again until the next day.

| Field | Description |
|-------|-------------|
| **Gap Size** | (Gapped mode) spacing between channels at reset. Larger gaps leave more room for late events to slot in without moving anyone. |
| **Daily re-layout** | Toggle the periodic re-grid on/off. With it off, numbers stay sticky indefinitely and gaps are never reclaimed automatically. |
| **Reset Time** | Local time of the low-traffic window for the re-layout (default `04:00`). |

{: .note }
Reset Time is the **server's** local time. In Docker this is usually UTC unless you set the container `TZ` — pick the value accordingly.

### Re-grid now

You don't have to wait for the daily window. **Re-grid channels now** (shown in Gapped/Strict modes only) queues a one-shot re-layout that runs on the **next generation** — renumbering every channel back into priority order and reclaiming gaps, regardless of the reset time and even if the daily re-layout is turned off. The flag clears once that run completes.

Changing the **gap size**, switching **stability mode**, adjusting **Everything Else**, editing **pinned blocks**, or changing **Sport & League Order / Priority Teams** queues the same re-grid automatically, so the change takes effect on the next run instead of silently waiting for the daily reset.

{: .note }
Number Stability applies **inside every pinned block** as well as Everything Else: with Gapped and gap size 3, a block starting at 800 lays out 800, 803, 806…; the daily re-layout re-grids each block from its own start.
