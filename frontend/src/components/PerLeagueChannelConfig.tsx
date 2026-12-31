import { useState, useMemo } from "react"
import { useQuery } from "@tanstack/react-query"
import { toast } from "sonner"
import { Search, Trash2, ChevronDown, ChevronRight, X } from "lucide-react"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card"
import { Label } from "@/components/ui/label"
import { Input } from "@/components/ui/input"
import { Select } from "@/components/ui/select"
import { Switch } from "@/components/ui/switch"
import { Checkbox } from "@/components/ui/checkbox"
import { ChannelProfileSelector } from "@/components/ChannelProfileSelector"
import { getLeagues, getSports } from "@/api/teams"
import { cn, getSportDisplayName } from "@/lib/utils"
import {
  useDispatcharrStatus,
  useEPGSettings,
  useLeagueConfigs,
  useLeagueDivisions,
  useUpsertLeagueConfig,
  useDeleteLeagueConfig,
} from "@/hooks/useSettings"
import { useSubscription } from "@/hooks/useSubscription"
import { useChannelProfiles, useChannelGroups } from "@/hooks/useDispatcharr"
import { usePostseasonChoices } from "@/hooks/useNumberingExceptions"
import type { LeagueDivision, SubscriptionLeagueConfig } from "@/api/settings"

// Mirrors the global Pre-Event Buffer field (Channels → Lifecycle)
const MAX_PRE_BUFFER_HOURS = 336
const DEFAULT_PRE_BUFFER_HOURS = 72

function LeagueConfigRow({
  leagueName,
  sportName,
  config,
  divisions,
  isExpanded,
  hasOverride,
  channelProfiles,
  channelGroups,
  includeM3uGroups,
  dispatcharrConnected,
  matchDaysAhead,
  onToggleExpand,
  onSave,
  onClear,
  playoffName,
}: {
  // #1416: what this league's playoff tournament is called ("CFP only"),
  // or null where the postseason is the playoff and there is nothing to narrow.
  playoffName: string | null
  leagueName: string
  sportName: string
  config: SubscriptionLeagueConfig | null
  divisions: LeagueDivision[]
  isExpanded: boolean
  hasOverride: boolean
  channelProfiles: { id: number; name: string }[]
  channelGroups: { id: number; name: string; from_m3u?: boolean }[]
  includeM3uGroups: boolean
  dispatcharrConnected: boolean
  matchDaysAhead: number
  onToggleExpand: () => void
  onSave: (data: {
    channel_profile_ids?: (number | string)[] | null
    channel_group_id?: number | null
    channel_group_mode?: string | null
    matchup_order?: string | null
    included_divisions?: string[] | null
    feed_separation_enabled?: boolean | null
    bypass_filter_for_playoffs?: boolean | null
    bypass_playoff_tournament_only?: boolean
    channel_create_timing?: string | null
    channel_pre_buffer_minutes?: number | null
  }) => Promise<void>
  onClear: () => Promise<void>
}) {
  const [localProfileIds, setLocalProfileIds] = useState<(number | string)[]>([])
  const [localGroupId, setLocalGroupId] = useState<number | null>(null)
  const [localGroupMode, setLocalGroupMode] = useState<string | null>(null)
  const [localMatchupOrder, setLocalMatchupOrder] = useState<string | null>(null)
  const [localFeedSeparationEnabled, setLocalFeedSeparationEnabled] = useState<boolean | null>(null)
  // #881: per-league playoff / All-Star team-filter bypass; null = inherit
  const [localPlayoffBypass, setLocalPlayoffBypass] = useState<boolean | null>(null)
  // #1416: with the bypass on, only the playoff tournament skips the filter
  const [localPlayoffOnly, setLocalPlayoffOnly] = useState(false)
  // #851: per-league channel creation window; null timing = inherit
  const [localCreateTiming, setLocalCreateTiming] = useState<string | null>(null)
  const [localPreBufferHours, setLocalPreBufferHours] = useState(DEFAULT_PRE_BUFFER_HOURS)
  // #811: the divisions still ingested. Held as the checked set (null config =
  // all of them), so the UI never has to special-case "no override".
  const [localDivisions, setLocalDivisions] = useState<string[]>([])
  const [saving, setSaving] = useState(false)

  // Sync local state when config changes or row expands (render-time "adjust
  // state when props change" pattern — see DispatcharrOutputSettings.tsx).
  const [synced, setSynced] = useState<{
    isExpanded: boolean
    config: SubscriptionLeagueConfig | null
  } | null>(null)
  if (synced?.isExpanded !== isExpanded || synced?.config !== config) {
    setSynced({ isExpanded, config })
    if (isExpanded && config) {
      setLocalProfileIds(
        config.channel_profile_ids !== null && config.channel_profile_ids !== undefined
          ? config.channel_profile_ids
          : []
      )
      setLocalGroupId(config.channel_group_id)
      setLocalGroupMode(config.channel_group_mode)
      setLocalMatchupOrder(config.matchup_order ?? null)
      setLocalFeedSeparationEnabled(config.feed_separation_enabled)
      setLocalPlayoffBypass(config.bypass_filter_for_playoffs ?? null)
      setLocalPlayoffOnly(!!config.bypass_playoff_tournament_only)
      setLocalCreateTiming(config.channel_create_timing ?? null)
      setLocalPreBufferHours(
        config.channel_pre_buffer_minutes != null
          ? Math.round(config.channel_pre_buffer_minutes / 60)
          : DEFAULT_PRE_BUFFER_HOURS
      )
      setLocalDivisions(config.included_divisions ?? divisions.map((d) => d.key))
    } else if (isExpanded && !config) {
      setLocalProfileIds([])
      setLocalGroupId(null)
      setLocalGroupMode(null)
      setLocalMatchupOrder(null)
      setLocalFeedSeparationEnabled(null)
      setLocalPlayoffBypass(null)
      setLocalCreateTiming(null)
      setLocalPreBufferHours(DEFAULT_PRE_BUFFER_HOURS)
      setLocalDivisions(divisions.map((d) => d.key))
    }
  }

  const profileSummary = (() => {
    if (!config?.channel_profile_ids) return "Default"
    if (config.channel_profile_ids.length === 0) return "None"
    const names = config.channel_profile_ids.map((id) => {
      if (typeof id === "string") return id
      const p = channelProfiles.find((cp) => cp.id === id)
      return p?.name ?? `#${id}`
    })
    return names.length <= 2 ? names.join(", ") : `${names.length} profiles`
  })()

  const groupSummary = (() => {
    if (!config?.channel_group_id) return "Default"
    const g = channelGroups.find((cg) => cg.id === config.channel_group_id)
    return g?.name ?? `#${config.channel_group_id}`
  })()

  const modeSummary = (() => {
    const mode = config?.channel_group_mode
    if (!mode) return "Default"
    if (mode === "static") return "Static"
    if (mode === "sport") return "Sport"
    if (mode === "league") return "League"
    return `Custom: ${mode}`
  })()

  const matchupOrderSummary = (() => {
    const v = config?.matchup_order
    if (!v || v === "auto") return v ? "Auto" : "Default"
    return v === "home_first" ? "Home first" : "Away first"
  })()

  const createTimingSummary = (() => {
    const v = config?.channel_create_timing
    if (!v) return "Default"
    if (v === "same_day") return "Same day"
    const minutes = config?.channel_pre_buffer_minutes
    return minutes != null ? `${Math.round(minutes / 60)}h before` : "Before event"
  })()

  const handleSave = async () => {
    setSaving(true)
    try {
      await onSave({
        channel_profile_ids: localProfileIds.length > 0 ? localProfileIds : null,
        channel_group_id: localGroupId,
        channel_group_mode: localGroupMode,
        matchup_order: localMatchupOrder,
        feed_separation_enabled: localFeedSeparationEnabled,
        bypass_filter_for_playoffs: localPlayoffBypass,
        bypass_playoff_tournament_only: localPlayoffBypass === true && localPlayoffOnly,
        channel_create_timing: localCreateTiming,
        channel_pre_buffer_minutes:
          localCreateTiming === "before_event" ? localPreBufferHours * 60 : null,
        // All of them is stored as "no override" so the selection still means
        // everything if ESPN's slate gains a division later.
        included_divisions:
          divisions.length > 0 && localDivisions.length < divisions.length
            ? localDivisions
            : null,
      })
    } finally {
      setSaving(false)
    }
  }

  return (
    <>
      <tr className="hover:bg-muted/30 cursor-pointer" onClick={onToggleExpand}>
        <td className="px-3 py-1.5">
          {isExpanded ? (
            <ChevronDown className="h-4 w-4 text-muted-foreground" />
          ) : (
            <ChevronRight className="h-4 w-4 text-muted-foreground" />
          )}
        </td>
        <td className="px-3 py-1.5 text-muted-foreground">{sportName}</td>
        <td className="px-3 py-1.5">{leagueName}</td>
        <td className="px-3 py-1.5">
          <span className={cn("text-xs", !hasOverride && "text-muted-foreground")}>
            {profileSummary}
          </span>
        </td>
        <td className="px-3 py-1.5">
          <span className={cn("text-xs", !hasOverride && "text-muted-foreground")}>
            {groupSummary}
          </span>
        </td>
        <td className="px-3 py-1.5">
          <span className={cn("text-xs", !hasOverride && "text-muted-foreground")}>
            {modeSummary}
          </span>
        </td>
        <td className="px-3 py-1.5">
          <span className={cn("text-xs", !hasOverride && "text-muted-foreground")}>
            {matchupOrderSummary}
          </span>
        </td>
        <td className="px-3 py-1.5">
          <span className={cn("text-xs", !hasOverride && "text-muted-foreground")}>
            {config?.feed_separation_enabled === null || config?.feed_separation_enabled === undefined
              ? "Default"
              : config.feed_separation_enabled ? "Enabled" : "Disabled"}
          </span>
        </td>
        <td className="px-3 py-1.5">
          <span className={cn("text-xs", !hasOverride && "text-muted-foreground")}>
            {config?.bypass_filter_for_playoffs === null || config?.bypass_filter_for_playoffs === undefined
              ? "Default"
              : !config.bypass_filter_for_playoffs
                ? "Team filter"
                : config.bypass_playoff_tournament_only && playoffName
                  ? playoffName
                  : "Always include"}
          </span>
        </td>
        <td className="px-3 py-1.5">
          <span className={cn("text-xs", !hasOverride && "text-muted-foreground")}>
            {createTimingSummary}
          </span>
        </td>
        <td className="px-3 py-1.5 text-right">
          {hasOverride && (
            <Button
              variant="ghost"
              size="sm"
              className="h-6 w-6 p-0"
              onClick={(e) => {
                e.stopPropagation()
                onClear()
              }}
              title="Clear override"
            >
              <X className="h-3 w-3 text-muted-foreground" />
            </Button>
          )}
        </td>
      </tr>
      {isExpanded && (
        <tr>
          <td colSpan={11} className="px-4 py-3 bg-muted/20 border-t-0">
            <div className="space-y-4 max-w-2xl">
              {/* Channel Profiles */}
              <div>
                <Label className="text-sm font-medium">Channel Profiles</Label>
                <p className="text-xs text-muted-foreground mb-2">
                  Override which channel profiles this league's channels are assigned to.
                  Leave empty to inherit global default.
                </p>
                <ChannelProfileSelector
                  selectedIds={localProfileIds}
                  onChange={setLocalProfileIds}
                  disabled={!dispatcharrConnected}
                  allowKeywordWildcard
                />
              </div>

              {/* Channel Group */}
              <div>
                <Label className="text-sm font-medium">Channel Group</Label>
                <p className="text-xs text-muted-foreground mb-2">
                  Override which Dispatcharr channel group this league's channels are placed in.
                </p>
                <Select
                  value={localGroupId?.toString() ?? ""}
                  onChange={(e) => {
                    const v = e.target.value
                    setLocalGroupId(v ? parseInt(v) : null)
                  }}
                  disabled={!dispatcharrConnected}
                  className="w-64"
                >
                  <option value="">Default (inherit)</option>
                  {channelGroups
                    .filter(
                      (g) =>
                        includeM3uGroups || !g.from_m3u || g.id === localGroupId,
                    )
                    .map((g) => (
                      <option key={g.id} value={g.id.toString()}>
                        {g.name}
                      </option>
                    ))}
                </Select>
              </div>

              {/* Channel Group Mode */}
              <div>
                <Label className="text-sm font-medium">Channel Group Mode</Label>
                <p className="text-xs text-muted-foreground mb-2">
                  How the channel group is determined: static (use selected group), or dynamic by sport/league name.
                </p>
                <Select
                  value={
                    localGroupMode && !["static", "sport", "league"].includes(localGroupMode)
                      ? "custom"
                      : localGroupMode ?? ""
                  }
                  onChange={(e) => {
                    const v = e.target.value
                    if (v === "custom") {
                      setLocalGroupMode("{sport} | {league}")
                    } else {
                      setLocalGroupMode(v || null)
                    }
                  }}
                  className="w-64"
                >
                  <option value="">Default (inherit)</option>
                  <option value="static">Static (use selected group)</option>
                  <option value="sport">Dynamic by Sport</option>
                  <option value="league">Dynamic by League</option>
                  <option value="custom">Custom pattern</option>
                </Select>
                {localGroupMode && !["static", "sport", "league"].includes(localGroupMode) && (
                  <>
                    <Input
                      value={localGroupMode}
                      onChange={(e) => setLocalGroupMode(e.target.value)}
                      placeholder="{sport} | {league}"
                      className="w-64 mt-2"
                    />
                    <p className="text-xs text-muted-foreground mt-1">
                      {"{sport}"}, {"{league}"}, {"{league_abbrev}"}, {"{league_id}"}, plus{" "}
                      {"{conference}"}, {"{conference_abbrev}"}, and{" "}
                      {"{division}"} for NCAA leagues — "{"{league}"} | {"{conference_abbrev}"}"
                      buckets college football as "NCAAF | SEC". {"{exception_keyword}"} is the
                      matched exception keyword ("{"{exception_keyword}"}: {"{league}"}" → "Spanish: EPL").
                    </p>
                  </>
                )}
              </div>

              {/* NCAA Divisions (#811) */}
              {divisions.length > 0 && (
                <div>
                  <Label className="text-sm font-medium">Divisions</Label>
                  <p className="text-xs text-muted-foreground mb-2">
                    Which divisions of this league to ingest. A deselected division is
                    never fetched — no channels, no matching. Games between divisions
                    are filed under both, so they survive either way.
                  </p>
                  <div className="space-y-1.5">
                    {divisions.map((d) => {
                      const checked = localDivisions.includes(d.key)
                      return (
                        <label
                          key={d.key}
                          className="flex items-center gap-2 cursor-pointer text-sm"
                        >
                          <Checkbox
                            checked={checked}
                            onCheckedChange={(next) =>
                              setLocalDivisions(
                                next
                                  ? [...localDivisions, d.key]
                                  : localDivisions.filter((k) => k !== d.key)
                              )
                            }
                          />
                          {d.label}
                        </label>
                      )
                    })}
                  </div>
                  {localDivisions.length === 0 && (
                    <p className="text-xs text-destructive mt-1.5">
                      Keep at least one division — otherwise this league has nothing to ingest.
                    </p>
                  )}
                </div>
              )}

              {/* Feed separation (#862) */}
              <div>
                <Label className="text-sm font-medium">Feed Separation</Label>
                <p className="text-xs text-muted-foreground mb-2">
                  Choose whether HOME/AWAY feeds create separate channels for this league.
                  Default inherits the global setting, which remains the master toggle.
                </p>
                <Select
                  value={
                    localFeedSeparationEnabled === null
                      ? ""
                      : localFeedSeparationEnabled ? "enabled" : "disabled"
                  }
                  onChange={(e) =>
                    setLocalFeedSeparationEnabled(
                      e.target.value === "" ? null : e.target.value === "enabled"
                    )
                  }
                  className="w-64"
                >
                  <option value="">Default (inherit)</option>
                  <option value="enabled">Enabled</option>
                  <option value="disabled">Disabled</option>
                </Select>
              </div>

              {/* Playoff & All-Star bypass (#881) */}
              <div>
                <Label className="text-sm font-medium">Playoff &amp; All-Star Games</Label>
                <p className="text-xs text-muted-foreground mb-2">
                  Whether this league&apos;s playoff and All-Star games skip the team filter.
                  Default inherits the source&apos;s setting, then the global one
                  (Subscriptions → Teams). Only matters while a team filter is active.
                  {playoffName &&
                    ` With "${playoffName}", this league's other postseason games follow the team filter.`}
                </p>
                <Select
                  value={
                    localPlayoffBypass === null
                      ? ""
                      : !localPlayoffBypass
                        ? "filter"
                        : localPlayoffOnly && playoffName
                          ? "playoff"
                          : "include"
                  }
                  onChange={(e) => {
                    const v = e.target.value
                    setLocalPlayoffBypass(v === "" ? null : v !== "filter")
                    setLocalPlayoffOnly(v === "playoff")
                  }}
                  className="w-64"
                >
                  <option value="">Default (inherit)</option>
                  <option value="include">
                    {playoffName ? "Always include: all postseason" : "Always include"}
                  </option>
                  {playoffName && <option value="playoff">Always include: {playoffName}</option>}
                  <option value="filter">Follow team filter</option>
                </Select>
              </div>

              {/* Channel creation window (#851) */}
              <div>
                <Label className="text-sm font-medium">Create Timing</Label>
                <p className="text-xs text-muted-foreground mb-2">
                  When this league&apos;s event channels are created. Default inherits the
                  global setting (Channels → Lifecycle). A channel still needs a matched
                  stream, and when channels are removed stays global.
                </p>
                <div className="flex items-center gap-2">
                  <Select
                    value={localCreateTiming ?? ""}
                    onChange={(e) => setLocalCreateTiming(e.target.value || null)}
                    className="w-64"
                  >
                    <option value="">Default (inherit)</option>
                    <option value="same_day">Same day</option>
                    <option value="before_event">Before event + buffer</option>
                  </Select>
                  {localCreateTiming === "before_event" && (
                    <>
                      <Input
                        type="number"
                        min={0}
                        max={MAX_PRE_BUFFER_HOURS}
                        value={localPreBufferHours}
                        onChange={(e) => {
                          const val = parseInt(e.target.value)
                          if (!isNaN(val)) {
                            setLocalPreBufferHours(
                              Math.max(0, Math.min(MAX_PRE_BUFFER_HOURS, val))
                            )
                          }
                        }}
                        className="w-24"
                        aria-label="Hours before event start"
                      />
                      <span className="text-xs text-muted-foreground">
                        hours before start
                        {localPreBufferHours >= 48 &&
                          ` (${+(localPreBufferHours / 24).toFixed(1)} days)`}
                      </span>
                    </>
                  )}
                </div>
                {localCreateTiming === "before_event" &&
                  localPreBufferHours > matchDaysAhead * 24 && (
                    <p className="text-xs text-amber-600 dark:text-amber-500 mt-1.5">
                      Streams are only matched {matchDaysAhead}{" "}
                      {matchDaysAhead === 1 ? "day" : "days"} ahead, so nothing is created
                      earlier than that. Raise &quot;Event match days ahead&quot; on the
                      Matching page to use the full window.
                    </p>
                  )}
              </div>

              {/* Matchup Order (#692) */}
              <div>
                <Label className="text-sm font-medium">Matchup Order</Label>
                <p className="text-xs text-muted-foreground mb-2">
                  Which team {"{matchup}"} and {"{team1}"}/{"{team2}"} name first for this league.
                  Default inherits the global setting (Settings → General → Localization).
                </p>
                <Select
                  value={localMatchupOrder ?? ""}
                  onChange={(e) => setLocalMatchupOrder(e.target.value || null)}
                  className="w-64"
                >
                  <option value="">Default (inherit)</option>
                  <option value="auto">Auto (sport convention)</option>
                  <option value="away_first">Away first</option>
                  <option value="home_first">Home first</option>
                </Select>
              </div>

              <div className="flex items-center gap-2">
                <Button
                  size="sm"
                  onClick={handleSave}
                  disabled={saving || (divisions.length > 0 && localDivisions.length === 0)}
                >
                  {saving ? "Saving..." : "Save Override"}
                </Button>
                <Button
                  variant="ghost"
                  size="sm"
                  onClick={(e) => {
                    e.stopPropagation()
                    onToggleExpand()
                  }}
                >
                  Cancel
                </Button>
                {hasOverride && (
                  <Button
                    variant="destructive"
                    size="sm"
                    onClick={(e) => {
                      e.stopPropagation()
                      onClear()
                    }}
                  >
                    <Trash2 className="h-4 w-4 mr-1" />
                    Clear Override
                  </Button>
                )}
              </div>
            </div>
          </td>
        </tr>
      )}
    </>
  )
}

/**
 * Per-League Channel Config — the per-league counterpart to the global
 * Dispatcharr Output settings. Overrides channel profiles, channel group, and
 * group mode for a specific league; leagues without an override inherit the
 * global defaults. Lives under Channels → Dispatcharr Output (v2.7.0 IA).
 * Self-contained: re-declares the hooks/queries it needs (React Query dedupes
 * by key) and owns its local UI state.
 */
export function PerLeagueChannelConfig() {
  const { data: leagueConfigsData } = useLeagueConfigs()
  const { data: leagueDivisions } = useLeagueDivisions()
  const upsertLeagueConfigMutation = useUpsertLeagueConfig()
  const deleteLeagueConfigMutation = useDeleteLeagueConfig()
  const dispatcharrStatus = useDispatcharrStatus()
  const { data: epgSettings } = useEPGSettings()

  const { data: subscription } = useSubscription()
  const subscribedLeagueSlugs = useMemo(
    () => new Set(subscription?.leagues ?? []),
    [subscription]
  )

  const { data: leaguesData } = useQuery({
    queryKey: ["cache", "leagues"],
    queryFn: () => getLeagues(),
  })
  const { data: sportsData } = useQuery({
    queryKey: ["sports"],
    queryFn: getSports,
    staleTime: 1000 * 60 * 60,
  })
  const sportsMap = sportsData?.sports

  // #1416: leagues whose postseason is wider than their playoff
  const { data: postseasonChoices } = usePostseasonChoices()
  const channelProfilesQuery = useChannelProfiles(
    dispatcharrStatus.data?.connected ?? false
  )
  const channelGroupsQuery = useChannelGroups(
    false,
    dispatcharrStatus.data?.connected ?? false
  )

  const [expandedLeagueConfig, setExpandedLeagueConfig] = useState<string | null>(null)
  const [leagueSearch, setLeagueSearch] = useState("")
  const [showSubscribedOnly, setShowSubscribedOnly] = useState(true)

  const filteredLeagues = useMemo(() => {
    const all = leaguesData?.leagues ?? []
    const searchLower = leagueSearch.toLowerCase()
    return all
      .filter((l) => {
        if (showSubscribedOnly && !subscribedLeagueSlugs.has(l.slug)) return false
        if (searchLower && !(l.name ?? "").toLowerCase().includes(searchLower)
            && !(l.sport ?? "").toLowerCase().includes(searchLower)) return false
        return true
      })
      .sort((a, b) => {
        const sportCmp = (a.sport ?? "").localeCompare(b.sport ?? "")
        if (sportCmp !== 0) return sportCmp
        return (a.name ?? "").localeCompare(b.name ?? "")
      })
  }, [leaguesData, leagueSearch, showSubscribedOnly, subscribedLeagueSlugs])

  return (
    <Card>
      <CardHeader>
        <CardTitle>Per-League Channel Config</CardTitle>
        <CardDescription>
          Override channel profiles, channel group, group mode, playoff handling and create timing per league. Leagues without overrides inherit the global defaults above.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {/* Search + subscribed-only filter */}
        <div className="flex items-center gap-3">
          <div className="relative flex-1">
            <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground" />
            <Input
              placeholder="Filter leagues..."
              value={leagueSearch}
              onChange={(e) => setLeagueSearch(e.target.value)}
              className="pl-8 h-8"
            />
          </div>
          <label className="flex items-center gap-2 cursor-pointer text-sm whitespace-nowrap">
            <Switch
              checked={showSubscribedOnly}
              onCheckedChange={setShowSubscribedOnly}
            />
            Subscribed only
          </label>
        </div>
        <div className="border rounded-md max-h-96 overflow-y-auto">
          <table className="w-full text-sm">
            <thead className="bg-muted sticky top-0 z-10">
              <tr>
                <th className="px-3 py-2 text-left font-medium w-8"></th>
                <th className="px-3 py-2 text-left font-medium">Sport</th>
                <th className="px-3 py-2 text-left font-medium">League</th>
                <th className="px-3 py-2 text-left font-medium">Profiles</th>
                <th className="px-3 py-2 text-left font-medium">Channel Group</th>
                <th className="px-3 py-2 text-left font-medium">Group Mode</th>
                <th className="px-3 py-2 text-left font-medium">Matchup Order</th>
                <th className="px-3 py-2 text-left font-medium">Feed Separation</th>
                <th className="px-3 py-2 text-left font-medium">Playoffs</th>
                <th className="px-3 py-2 text-left font-medium">Create</th>
                <th className="px-3 py-2 text-right font-medium w-16"></th>
              </tr>
            </thead>
            <tbody className="divide-y">
              {filteredLeagues.map((league) => {
                  const config = leagueConfigsData?.configs?.find(
                    (c) => c.league_code === league.slug
                  )
                  const isExpanded = expandedLeagueConfig === league.slug
                  const hasOverride = !!config
                  return (
                    <LeagueConfigRow
                      key={league.slug}
                      leagueName={league.name}
                      sportName={getSportDisplayName(league.sport, sportsMap)}
                      config={config ?? null}
                      playoffName={postseasonChoices?.leagues[league.slug]?.playoff ?? null}
                      divisions={leagueDivisions?.divisions?.[league.slug] ?? []}
                      isExpanded={isExpanded}
                      hasOverride={hasOverride}
                      channelProfiles={channelProfilesQuery.data ?? []}
                      channelGroups={channelGroupsQuery.data ?? []}
                      includeM3uGroups={false}
                      dispatcharrConnected={dispatcharrStatus.data?.connected ?? false}
                      matchDaysAhead={epgSettings?.event_match_days_ahead ?? 3}
                      onToggleExpand={() =>
                        setExpandedLeagueConfig(isExpanded ? null : league.slug)
                      }
                      onSave={async (data) => {
                        try {
                          await upsertLeagueConfigMutation.mutateAsync({
                            leagueCode: league.slug,
                            data,
                          })
                          toast.success(`Saved config for ${league.name}`)
                          setExpandedLeagueConfig(null)
                        } catch {
                          toast.error(`Failed to save config for ${league.name}`)
                        }
                      }}
                      onClear={async () => {
                        try {
                          await deleteLeagueConfigMutation.mutateAsync(league.slug)
                          toast.success(`Cleared config for ${league.name}`)
                        } catch {
                          toast.error(`Failed to clear config for ${league.name}`)
                        }
                      }}
                    />
                  )
                })}
              {filteredLeagues.length === 0 && (
                <tr>
                  <td colSpan={11} className="px-3 py-4 text-center text-muted-foreground">
                    {leagueSearch ? "No leagues match your search" : "No subscribed leagues"}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
        <p className="text-xs text-muted-foreground mt-2">
          Click a league row to expand and configure overrides. Changes apply on the next EPG generation.
        </p>
      </CardContent>
    </Card>
  )
}
