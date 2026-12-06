import { useState, useEffect, useRef, useMemo } from "react"
import { toast } from "sonner"
import { SaveButton } from "@/components/ui/save-button"
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card"
import { Label } from "@/components/ui/label"
import { Select } from "@/components/ui/select"
import { Input } from "@/components/ui/input"
import { Switch } from "@/components/ui/switch"
import { RadioCards } from "@/components/ui/radio-cards"
import { PriorityTeamsCard, SportLeagueOrderCard } from "@/components/SortPriorityManager"
import { PinnedBlocks } from "@/components/PinnedBlocks"
import { Button } from "@/components/ui/button"
import { requestChannelRelayout } from "@/api/settings"
import {
  useSettings,
  useUpdateLifecycleSettings,
  useChannelNumberingSettings,
  useUpdateChannelNumberingSettings,
  useManagedTeamChannelSettings,
  useUpdateManagedTeamChannelSettings,
} from "@/hooks/useSettings"
import type {
  LifecycleSettings,
  ChannelNumberingSettings,
  ManagedTeamChannelLifecycle,
} from "@/api/settings"
import { useTeams } from "@/hooks/useTeams"

/**
 * Channels → Numbering, listed most-specific first (a channel takes the first
 * rule that matches it): Priority Teams and Pinned Blocks (own tables, saved
 * immediately), Sport & League Order (saved immediately), then Everything Else
 * (the range in the lifecycle blob) and Number Stability (channel-numbering
 * blob) under one Save. This page leaves the consolidation mode and lifecycle
 * timing/buffers untouched, and since only one Channels view mounts at a time
 * the full-PUT is safe.
 */
export function ChannelNumbering() {
  const { data: settings } = useSettings()
  const updateLifecycle = useUpdateLifecycleSettings()
  const { data: channelNumberingData } = useChannelNumberingSettings()
  const updateChannelNumbering = useUpdateChannelNumberingSettings()
  const { data: managedTeamData } = useManagedTeamChannelSettings()
  const updateManagedTeam = useUpdateManagedTeamChannelSettings()
  // In season follows the Team EPG look-ahead (#1206).
  const scheduleDaysAhead = settings?.epg?.team_schedule_days_ahead ?? 30
  const { data: teams } = useTeams()

  const [lifecycle, setLifecycle] = useState<LifecycleSettings | null>(null)
  const [channelNumbering, setChannelNumbering] = useState<ChannelNumberingSettings>({
    global_channel_mode: "auto",
    league_channel_starts: {},
    global_consolidation_mode: "consolidate",
    channel_stability_mode: "compact",
    channel_gap_size: 3,
    channel_order_mode: "sport_league",
    keyword_sub_channels_event: false,
    keyword_sub_channels_team: false,
    channel_daily_reset_enabled: true,
    channel_daily_reset_time: "04:00",
    force_channel_relayout_pending: false,
  })
  const [channelRangeStart, setChannelRangeStart] = useState("")
  const [channelRangeEnd, setChannelRangeEnd] = useState("")
  const [managedTeamRangeStart, setManagedTeamRangeStart] = useState("9000")
  const [managedTeamRangeEnd, setManagedTeamRangeEnd] = useState("")
  const [managedTeamPriorityIds, setManagedTeamPriorityIds] = useState<number[]>([])
  const [managedTeamLifecycle, setManagedTeamLifecycle] = useState<ManagedTeamChannelLifecycle>("persistent")

  const lifecycleInitRef = useRef(false)
  useEffect(() => {
    if (settings && !lifecycleInitRef.current) {
      lifecycleInitRef.current = true
      setLifecycle(settings.lifecycle)
    }
  }, [settings])

  // Re-seed from the server blob on every refetch (render-time "adjust state
  // when props change" pattern — see DispatcharrOutputSettings.tsx).
  const [syncedNumbering, setSyncedNumbering] = useState<typeof channelNumberingData>(undefined)
  if (channelNumberingData && channelNumberingData !== syncedNumbering) {
    setSyncedNumbering(channelNumberingData)
    setChannelNumbering(channelNumberingData)
  }

  const [syncedManagedTeamData, setSyncedManagedTeamData] = useState<typeof managedTeamData>(undefined)
  if (managedTeamData && managedTeamData !== syncedManagedTeamData) {
    setSyncedManagedTeamData(managedTeamData)
    setManagedTeamRangeStart(String(managedTeamData.range_start))
    setManagedTeamRangeEnd(managedTeamData.range_end?.toString() ?? "")
    setManagedTeamPriorityIds(managedTeamData.priority_ids)
    setManagedTeamLifecycle(managedTeamData.lifecycle ?? "persistent")
  }

  const managedTeams = useMemo(
    () => (teams ?? []).filter((team) => team.managed_channel_enabled),
    [teams],
  )

  const channelRangeInitializedRef = useRef(false)
  useEffect(() => {
    if (lifecycle && !channelRangeInitializedRef.current) {
      channelRangeInitializedRef.current = true
      setChannelRangeStart(lifecycle.channel_range_start?.toString() ?? "101")
      setChannelRangeEnd(lifecycle.channel_range_end?.toString() ?? "")
    }
  }, [lifecycle])

  const handleSave = async () => {
    // Validate everything before any request leaves: a rejected range must not
    // leave the other cards half-saved (#826).
    const rangeStart = parseInt(managedTeamRangeStart)
    const rangeEnd = managedTeamRangeEnd ? parseInt(managedTeamRangeEnd) : null
    const rangeValid =
      !isNaN(rangeStart) &&
      rangeStart >= 1 &&
      (rangeEnd === null || (!isNaN(rangeEnd) && rangeEnd >= rangeStart))
    if (!rangeValid) {
      toast.error("Managed Team EPG channel range is invalid")
      return
    }
    try {
      const promises: Promise<unknown>[] = [
        // Manual mode is retired (v88); the mode is always auto and the legacy
        // league starts are not sent back.
        updateChannelNumbering.mutateAsync({
          global_consolidation_mode: channelNumbering.global_consolidation_mode,
          channel_stability_mode: channelNumbering.channel_stability_mode,
          channel_gap_size: channelNumbering.channel_gap_size,
          channel_order_mode: channelNumbering.channel_order_mode,
          keyword_sub_channels_event: channelNumbering.keyword_sub_channels_event,
          keyword_sub_channels_team: channelNumbering.keyword_sub_channels_team,
          channel_daily_reset_enabled: channelNumbering.channel_daily_reset_enabled,
          channel_daily_reset_time: channelNumbering.channel_daily_reset_time,
        }),
        updateManagedTeam.mutateAsync({
          range_start: rangeStart,
          range_end: rangeEnd,
          priority_ids: managedTeamPriorityIds,
          lifecycle: managedTeamLifecycle,
        }),
      ]
      if (lifecycle) {
        promises.push(updateLifecycle.mutateAsync(lifecycle))
      }
      await Promise.all(promises)
      toast.success("Channel numbering settings saved")
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to save")
    }
  }

  const [regridding, setRegridding] = useState(false)
  const handleRegrid = async () => {
    setRegridding(true)
    try {
      const updated = await requestChannelRelayout()
      setChannelNumbering(updated)
      toast.success("Re-grid queued — channels renumber on the next generation")
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to queue re-grid")
    } finally {
      setRegridding(false)
    }
  }

  const rangeStartNum = lifecycle?.channel_range_start ?? 101

  return (
    <div className="space-y-3">
      <p className="text-sm text-muted-foreground px-1">
        Rules are listed most-specific first — a channel takes the first one that matches
        it. The first three sections save as you edit; Everything Else and Number Stability
        save with the button at the bottom.
      </p>

      {/* 1. Priority Teams — team-level float (own table, saved immediately) */}
      <PriorityTeamsCard />

      {/* 2. Pinned Blocks — team › league › sport starts (own table, saved immediately) */}
      <PinnedBlocks rangeStart={rangeStartNum} />

      {/* 3. Sport & League Order — lineup order inside every block and Everything Else */}
      <SportLeagueOrderCard currentSortBy="sport_league_time" showWhenSortBy="sport_league_time" />

      {/* 4. Everything Else — the range for whatever no block claims */}
      <Card>
        <CardHeader>
          <CardTitle>Everything Else</CardTitle>
          <CardDescription>
            Channels that don&apos;t belong to a pinned block number from here, in
            Sport &amp; League order. Numbers already used by your other Dispatcharr
            channels — or by a pinned block that starts inside this range — are skipped.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-6">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div className="space-y-2">
              <Label htmlFor="ch-range-start-num">Everything Else Start</Label>
              <Input
                id="ch-range-start-num"
                type="number"
                min={1}
                value={channelRangeStart}
                onChange={(e) => setChannelRangeStart(e.target.value)}
                onBlur={(e) => {
                  if (!lifecycle) return
                  const val = parseInt(e.target.value)
                  if (!isNaN(val) && val >= 1) {
                    setChannelRangeStart(val.toString())
                    setLifecycle({ ...lifecycle, channel_range_start: val })
                  } else {
                    setChannelRangeStart(
                      lifecycle.channel_range_start?.toString() ?? "101"
                    )
                  }
                }}
              />
              <p className="text-xs text-muted-foreground">
                First number for channels no pinned block claims
              </p>
            </div>
            <div className="space-y-2">
              <Label htmlFor="ch-range-end-num">Everything Else End</Label>
              <Input
                id="ch-range-end-num"
                type="number"
                min={1}
                value={channelRangeEnd}
                onChange={(e) => setChannelRangeEnd(e.target.value)}
                onBlur={(e) => {
                  if (!lifecycle) return
                  if (e.target.value === "") {
                    setChannelRangeEnd("")
                    setLifecycle({ ...lifecycle, channel_range_end: null })
                  } else {
                    const val = parseInt(e.target.value)
                    if (!isNaN(val) && val >= 1) {
                      setChannelRangeEnd(val.toString())
                      setLifecycle({ ...lifecycle, channel_range_end: val })
                    } else {
                      setChannelRangeEnd(
                        lifecycle.channel_range_end?.toString() ?? ""
                      )
                    }
                  }
                }}
                placeholder="No limit"
              />
              <p className="text-xs text-muted-foreground">
                Last number for these channels (leave empty for no limit). Pinned blocks are
                not limited by it.
              </p>
            </div>
          </div>
        </CardContent>
      </Card>

      <Card>
          <CardHeader>
            <CardTitle>Managed Team EPG Channels</CardTitle>
            <CardDescription>
            Channels enabled per team use this dedicated range by default. Automatic channels
            follow Priority Teams, pinned blocks, and Sport &amp; League order, but not event start time.
            </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
            <div className="space-y-2">
              <Label htmlFor="managed-team-range-start">Range Start</Label>
              <Input id="managed-team-range-start" type="number" min={1} value={managedTeamRangeStart} onChange={(e) => setManagedTeamRangeStart(e.target.value)} />
            </div>
            <div className="space-y-2">
              <Label htmlFor="managed-team-range-end">Range End</Label>
              <Input id="managed-team-range-end" type="number" min={1} value={managedTeamRangeEnd} onChange={(e) => setManagedTeamRangeEnd(e.target.value)} placeholder="No limit" />
            </div>
          </div>
          <div className="space-y-2 max-w-md">
            <Label htmlFor="managed-team-lifecycle">Lifecycle</Label>
            <Select
              id="managed-team-lifecycle"
              value={managedTeamLifecycle}
              onChange={(e) => setManagedTeamLifecycle(e.target.value as ManagedTeamChannelLifecycle)}
            >
              <option value="persistent">Persistent — the channel always exists</option>
              <option value="in_season">In season — there while the team has a game coming up</option>
              <option value="game_days">Game days only — appears inside the game's lifecycle window</option>
            </Select>
            <p className="text-xs text-muted-foreground">
              Persistent: always there. In season: there while the team has a game in the next{" "}
              {scheduleDaysAhead} days (the Team EPG look-ahead, Schedule Days Ahead on the Teams page). Game
              days only: there only around each game, following the event-channel create and delete timing and buffers. While the channel
              is away the team keeps its number, tvg-id and logo, so it comes back as the same channel.
              Each team can override this in its edit dialog.
            </p>
          </div>
          <div className="space-y-2">
            <Label>Priority teams</Label>
            <p className="text-xs text-muted-foreground">Selected teams fill the automatic range first, in this order. Use each team&apos;s edit dialog to enable managed channels or set a fixed number.</p>
            {managedTeams.length === 0 ? (
              <p className="text-sm text-muted-foreground">No teams have managed channels enabled.</p>
            ) : (
              <div className="max-h-48 space-y-1 overflow-y-auto rounded-md border p-2">
                {managedTeams
                  .slice()
                  .sort((a, b) => {
                    const ai = managedTeamPriorityIds.indexOf(a.id)
                    const bi = managedTeamPriorityIds.indexOf(b.id)
                    return (ai < 0 ? Infinity : ai) - (bi < 0 ? Infinity : bi) || a.team_name.localeCompare(b.team_name)
                  })
                  .map((team) => {
                    const priorityIndex = managedTeamPriorityIds.indexOf(team.id)
                    return (
                      <label key={team.id} className="flex items-center gap-2 text-sm">
                        <input
                          type="checkbox"
                          checked={priorityIndex >= 0}
                          onChange={(e) => setManagedTeamPriorityIds((ids) => e.target.checked ? [...ids, team.id] : ids.filter((id) => id !== team.id))}
                        />
                        <span className="min-w-5 text-muted-foreground">{priorityIndex >= 0 ? priorityIndex + 1 : ""}</span>
                        <span>{team.team_name}</span>
                      </label>
                    )
                  })}
              </div>
            )}
          </div>
        </CardContent>
      </Card>

      {/* Keyword channels as decimal sub-channels (#1290) */}
      <Card>
        <CardHeader>
          <CardTitle>Keyword Sub-Channels</CardTitle>
          <CardDescription>
            Number a keyword channel from its main channel, such as 5012.1, instead of
            giving it a number of its own. It then takes no place in the range, and a
            keyword stream that turns up late moves no other channel.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <label className="flex items-center gap-2 cursor-pointer text-sm">
            <Switch
              checked={channelNumbering.keyword_sub_channels_event ?? false}
              onCheckedChange={(checked) =>
                setChannelNumbering({ ...channelNumbering, keyword_sub_channels_event: checked })
              }
            />
            Event channels
          </label>
          <label className="flex items-center gap-2 cursor-pointer text-sm">
            <Switch
              checked={channelNumbering.keyword_sub_channels_team ?? false}
              onCheckedChange={(checked) =>
                setChannelNumbering({ ...channelNumbering, keyword_sub_channels_team: checked })
              }
            />
            Team channels
          </label>
          <p className="text-xs text-muted-foreground">
            The decimal is the keyword&apos;s position in the Exception Keywords list among
            keywords set to Sub-Consolidate or Separate: the first is .1, the second .2. Only the first nine get
            a decimal; a later keyword keeps a whole number. Race feeds and home/away feed
            channels keep whole numbers, and so does a keyword channel that a pinned block
            sends to a different range than its main channel. When an event has no main
            channel, its first keyword channel holds the whole number until the main channel
            appears. Check that your player or guide accepts decimal channel numbers before
            turning this on.
          </p>
        </CardContent>
      </Card>

      {/* 5. Number Stability — global; applies inside every block and Everything Else */}
      <Card>
        <CardHeader>
          <CardTitle>Number Stability</CardTitle>
          <CardDescription>
            Whether a channel can be renumbered while its event is live. Dispatcharr
            relies on stable numbers, so a game shouldn&apos;t move when another event
            starts or ends. Applies inside every pinned block as well as Everything Else.
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-6">
          <div className="space-y-1.5 max-w-md">
            <Label htmlFor="channel-order-mode">Channel order</Label>
            <Select
              id="channel-order-mode"
              value={channelNumbering.channel_order_mode ?? "sport_league"}
              onChange={(e) =>
                setChannelNumbering({
                  ...channelNumbering,
                  channel_order_mode: e.target.value as ChannelNumberingSettings["channel_order_mode"],
                })
              }
            >
              <option value="sport_league">Sport &amp; League order, then start time</option>
              <option value="start_time">Start time, then Sport &amp; League order</option>
            </Select>
            <p className="text-xs text-muted-foreground">
              Start time first lists every block in the order games begin. Numbers then move
              more often as games come and go: a game starting earlier pushes every later
              channel down. Priority teams marked &quot;everything&quot; still come first.
            </p>
          </div>
          <div className="space-y-3">
            <RadioCards
              name="channel-stability-mode"
              value={channelNumbering.channel_stability_mode}
              onChange={(v) =>
                setChannelNumbering({
                  ...channelNumbering,
                  channel_stability_mode: v as ChannelNumberingSettings["channel_stability_mode"],
                })
              }
              options={[
                {
                  value: "compact",
                  label: "Compact",
                  description:
                    "Re-sort everything into tidy contiguous order every run. A live channel's number can shift when events start or end.",
                },
                {
                  value: "gap",
                  label: "Gapped (sticky)",
                  description:
                    "Space channels apart on creation. New events fill a gap near where they sort; existing channels keep their number until the daily reset.",
                },
                {
                  value: "strict",
                  label: "Strict (no drift)",
                  description:
                    "Existing channels never move. New channels that would displace others are appended to the end; gaps are reclaimed at the daily reset.",
                },
              ]}
            />

            {channelNumbering.channel_stability_mode === "gap" && (
              <div className="space-y-2 max-w-xs">
                <Label htmlFor="ch-gap-size">Gap Size</Label>
                <Input
                  id="ch-gap-size"
                  type="number"
                  min={1}
                  value={channelNumbering.channel_gap_size}
                  onChange={(e) =>
                    setChannelNumbering({
                      ...channelNumbering,
                      channel_gap_size: Math.max(1, parseInt(e.target.value) || 1),
                    })
                  }
                />
                <p className="text-xs text-muted-foreground">
                  Spacing between channels at reset (e.g. 3 → 101, 104, 107).
                  Leaves room for late events to slot in without moving anyone.
                </p>
              </div>
            )}

            {channelNumbering.channel_stability_mode !== "compact" && (
              <div className="space-y-3">
                <label className="flex items-center gap-2 cursor-pointer text-sm">
                  <Switch
                    checked={channelNumbering.channel_daily_reset_enabled}
                    onCheckedChange={(checked) =>
                      setChannelNumbering({
                        ...channelNumbering,
                        channel_daily_reset_enabled: checked,
                      })
                    }
                  />
                  Daily re-layout (reclaim gaps &amp; restore lineup order)
                </label>
                {channelNumbering.channel_daily_reset_enabled && (
                  <div className="space-y-2 max-w-xs">
                    <Label htmlFor="ch-reset-time">Reset Time (local)</Label>
                    <Input
                      id="ch-reset-time"
                      type="time"
                      value={channelNumbering.channel_daily_reset_time}
                      onChange={(e) =>
                        setChannelNumbering({
                          ...channelNumbering,
                          channel_daily_reset_time: e.target.value,
                        })
                      }
                    />
                    <p className="text-xs text-muted-foreground">
                      The first generation at or after this time re-grids every
                      channel — the only moment existing numbers change. Pick a
                      low-traffic window. Uses the server&apos;s local time (usually
                      UTC in Docker unless the container TZ is set).
                    </p>
                  </div>
                )}

                <div className="space-y-2 pt-1">
                  <Button
                    type="button"
                    variant="outline"
                    size="sm"
                    onClick={handleRegrid}
                    disabled={regridding || channelNumbering.force_channel_relayout_pending}
                  >
                    {channelNumbering.force_channel_relayout_pending
                      ? "Re-grid queued ✓"
                      : regridding
                        ? "Queuing…"
                        : "Re-grid channels now"}
                  </Button>
                  <p className="text-xs text-muted-foreground">
                    Renumber every channel back into lineup order on the next
                    generation, without waiting for the daily window. Changing the gap
                    size, mode, priority teams, pinned blocks, or Sport &amp; League order
                    queues this automatically.
                  </p>
                </div>
              </div>
            )}
          </div>

          <div className="pt-4 border-t">
            <SaveButton
              onClick={handleSave}
               pending={updateChannelNumbering.isPending || updateLifecycle.isPending || updateManagedTeam.isPending}
            />
            <p className="text-xs text-muted-foreground mt-2">
               Saves event and managed-team ranges plus Number Stability. Channel numbers update on the
              next EPG generation.
            </p>
          </div>
        </CardContent>
      </Card>
    </div>
  )
}
