# Teamarr implementation roadmap

Start with generation health. Then show which games have coverage and help users fix the gaps. Use the same information to preview changes before they affect channels.

This proposal assumes one developer working full time. The estimates include tests and user documentation. They are planning ranges, not release dates. Start week 1 when work begins. Revisit the estimates after each release.

| Order | Proposed timing | Release | Question users can answer |
| --- | --- | --- | --- |
| 1 | Weeks 1 to 2 | Generation health | Did the last run work, and what needs attention? |
| 2 | Weeks 3 to 6 | Game Day | Which games have channels today? |
| 3 | Weeks 7 to 10 | Matching review and source recovery | Why is a game missing, and how do I fix it? |
| 4 | Weeks 11 to 14 | Generation performance | Where does the time go, and can we reduce it without losing games? |
| 5 | Weeks 15 to 19 | Change preview and recovery | What will change, and how can I undo a mistake? |
| 6 | Week 20 onward | Setup and automation | How can I spend less time managing Teamarr? |

If only six weeks are available, ship releases 1 and 2. Link missing games to the existing source preview and manual matcher. Use those workflows to learn which problems need dedicated fixes.

## 1. Generation health

The December 2026 review covered 19 runs on one installation. The median sum of recorded phases was 223 seconds. Source processing took a median of 130 seconds, and playlist refresh took 70 seconds. XMLTV output took about one second.

One source still matched 78 of 93 streams despite repeated guide download failures. A match percentage alone cannot tell users whether a provider works.

### Implementation order

1. Show the last successful generation and the next scheduled run in the dashboard status strip. Track failed attempts separately. If scheduling is off, show “Manual only.”
2. Use the configured schedule to identify missed runs. Allow time for a run already in progress. Replace the fixed one-day and three-day thresholds for scheduled installations.
3. Save phase timings with each run summary. Open the breakdown from Generation History. Show “Timing unavailable” for older runs.
4. Measure time per source, provider wait time, stream counts and cache hits. Collect a baseline before changing the matching engine.
5. Add a “Needs attention” panel for repeated provider failures, missed runs and missing sources. Show the effect, last success and next action. If automatic removal is active, show its deadline.
6. Link each issue to the affected source, run or setting. Make details accessible by touch and keyboard. Clear the issue after recovery.

### Release criteria

On a 15-minute schedule, skip two runs and confirm that the dashboard flags the delay. Repeat with scheduling off and expect no alert. Simulate a failed guide download with successful stream matching. Expect one degraded-source notice that clears after recovery.

## 2. Game Day

Build the list from subscribed schedules. A list based on matched streams cannot reveal a game that has no matches.

### Implementation order

1. Select events for today and tomorrow in the configured time zone. Apply subscription and team filters. Identify each event by provider and event ID.
2. Associate each event with its matches, managed event channels, team channels and guide entries. Count each event once, even when several channels carry it.
3. Assign the states below. Keep the reason and the next expected change with each event.
4. Add a Games page with date, league, team and status filters. Show kickoff, channel number, stream count and a link to investigate.
5. Add “Live now,” “Starting soon” and “Missing coverage” to the dashboard. Each count opens the corresponding filtered list.
6. Show how many games each source covers and how many depend on that source alone. Keep stream match rate separate.

| State | Meaning | User action |
| --- | --- | --- |
| Covered | An active channel carries the event with at least one attached stream. | Inspect the channel and streams. |
| Waiting | The channel creation window has not opened. | See the expected creation time. |
| Missing | The window is open, but no active channel has a stream for the event. | Inspect matches and channel decisions. |
| Excluded | A user rule excludes the event. | View the rule. |
| Unknown | Schedule or channel data is incomplete. | Inspect provider health. |

Calculate coverage as covered games divided by covered plus missing games. Label the result “Games due now.” If no games are due, show that message instead of a percentage. If a schedule is unavailable, mark the total incomplete. Show guide availability separately for guide-only setups.

### Release criteria

Use a schedule with four covered games, one missing game, two waiting games and one excluded game. Expect “4 of 5 games due now.” Add a second channel to one covered game and expect the same count. Test midnight, postponements and unavailable schedules.

## 3. Matching review and source recovery

Start with explanations for individual games. Use the same reasons to group failures in the review inbox. This keeps the two screens consistent.

### Implementation order

1. Add “Explain” to games, streams and channels. Show the parsed teams, date, time zone, applicable filters and final decision. Link to the setting that determined the result.
2. Open the last run's failed matches directly from a source. Preserve the source filter when users return from a correction.
3. Add Matching → Review. Group failures by reason and source. Prioritize games starting soon. Separate new failures from recurring failures and intentional exclusions.
4. Reuse the manual matcher for individual corrections. Preview the affected streams and games before saving an alias or bulk rule.
5. Add “Find replacement” to missing sources. Compare candidate groups by account, stream overlap and league mix. Let users pause removal and confirm a replacement.
6. Preserve the source identity, filters, priority and overrides during replacement. Show the effect on managed channels before confirmation.

### Release criteria

Start from a missing game and find the rule that blocked it without opening logs. Correct one alias and compare the preview with the next run. Replace a renamed group and confirm that its settings survive. A weak match must never trigger automatic replacement.

## 4. Generation performance

Review the measurements from release 1 after a full week of normal use. If runs already overlap scheduled starts, move the measured bottleneck ahead of release 3. Keep the Game Day checks as the correctness test.

### Implementation order

1. Compare fast and slow runs with similar source counts. Separate provider delays from local matching time. Record the median and the slowest 5% of runs.
2. If playlist refresh dominates, show each account's data age and refresh duration. Extend the existing refresh controls with account-specific intervals and a Dispatcharr-managed option.
3. If repeated provider failures dominate, limit duplicate attempts during a run. Set a retry time and label any fallback data with its age.
4. If matching dominates, reuse results for unchanged inputs. Invalidate them when streams, guide data, schedules, aliases, subscriptions or matching rules change.
5. Reevaluate time windows, live events, stream rotation and channel removal on every run. Compare reused results with a full run before enabling reuse by default.
6. If database cleanup delays generation, test smaller cleanup batches first. Consider storing only changed details after measuring the effect on history and diagnostics.

### Release criteria

Compare both paths against identical recorded inputs and the same clock. Require identical event matches, channel changes, stream order and guide entries. Include rescheduled games and rotating streams. Keep a switch to restore the original path.

Use a 20% reduction in median generation time as an initial target on comparable workloads. Reject changes that increase missed games or worsen the slowest runs. Revisit the target if most time comes from external providers.

## 5. Change preview and recovery

Start with settings that can remove or renumber channels. Reuse the coverage calculations from release 2 and the explanations from release 3.

### Implementation order

1. Record configuration changes with timestamps and previous values. Exclude credentials from visible history. Mark changes that need another generation.
2. Preview one operation first: disabling a source. List games that lose all coverage separately from games that lose backup streams.
3. Extend the preview to subscriptions, numbering blocks and lifecycle rules. List channel creations, updates, removals and number changes with reasons.
4. Use the same decision logic for preview and generation. Keep previews free of writes to Dispatcharr. If inputs change, refresh the preview before applying it.
5. Add configuration restore with a new preview. Explain that restoring settings cannot recover an unavailable stream or guarantee the same external channel ID.

### Release criteria

With fixed inputs, compare the preview with the actual generation. Expect the same channel changes. Confirm that preview alone changes no channels. Restore a previous numbering rule and inspect the resulting changes before applying it.

## 6. Setup and automation

Choose the next work from observed user problems. Start with the first row unless support requests point to a different priority.

| Order | When to start | What to build | How to evaluate it |
| --- | --- | --- | --- |
| 1 | Users struggle to find a setting. | Add settings search, inherited values and links to the active override. | Find the effective creation window for one league from its game page. |
| 2 | New users struggle to get their first channel. | Add event, team, combined and guide-only setup paths. Let users reopen Getting Started. | Complete each path without opening unrelated advanced settings. |
| 3 | Users need alerts away from the dashboard. | Send health and coverage alerts through one webhook first. Add quiet hours and recovery messages. | Send one alert per incident and one recovery message. |
| 4 | Users need to inspect published guide output. | Render the generated XMLTV as a TV guide with links to channels and templates. | Compare programme times and gaps with the published file. |
| 5 | Provider changes repeatedly break matching. | Compare old and new stream formats. Preview suggested patterns against affected streams. | Show recovered matches and unintended changes before saving. |
| 6 | Enough historical stream observations exist. | Offer optional reliability ranking alongside current quality rules. | Compare ordering with the existing rules and treat missing observations as unknown. |

## Release review

After each release, compare the same installation with its previous baseline. Record how many games lack coverage, how long a user takes to explain one failure and how long generation takes. Review any change in provider availability or schedule size before attributing a result to Teamarr.

If the next release depends on unreliable data, fix that data first. For example, delay missing-game notifications until Game Day distinguishes an unavailable schedule from a genuine coverage gap.
