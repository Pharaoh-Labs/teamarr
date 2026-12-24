import { useState, useEffect, useMemo, useRef } from "react"
import { useQuery, useQueries } from "@tanstack/react-query"
import { toast } from "sonner"
import {
  Plus,
  Trash2,
  X,
  LoaderCircle,
  CircleAlert,
  ChevronDown,
  Info,
  Download,
  Upload,
  Pencil,
  Copy,
  ArrowDownUp,
  Globe,
  UserRoundCog,
} from "lucide-react"
import { Button } from "@/components/ui/button"
import { SaveButton } from "@/components/ui/save-button"
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card"
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from "@/components/ui/dialog"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import { Select } from "@/components/ui/select"
import { RichTooltip } from "@/components/ui/rich-tooltip"
import { Label } from "@/components/ui/label"
import { CheckboxListPicker } from "@/components/ui/checkbox-list-picker"
import type { CheckboxListGroup } from "@/components/ui/checkbox-list-picker"
import { cn } from "@/lib/utils"
import {
  useStreamOrderingSettings,
  useUpdateStreamOrderingSettings,
  useStreamOrderingScopes,
  useCreateStreamOrderingScope,
  useUpdateStreamOrderingScope,
  useDeleteStreamOrderingScope,
  useManagedTeamStreamOrderingScope,
  useUpdateManagedTeamStreamOrderingScope,
  useTeamFilterSettings,
  useApplyStreamOrdering,
} from "@/hooks/useSettings"
import { useGroups } from "@/hooks/useGroups"
import { useChannelGroupsWithChannels, useChannelSourceChannels } from "@/hooks/useDispatcharr"
import type { ChannelSourceChannel } from "@/api/dispatcharr"
import { useSubscription } from "@/hooks/useSubscription"
import { getLeagueTeams, getTeamPickerLeagues, getLeagues } from "@/api/teams"
import type { CachedTeam } from "@/api/teams"
import { getSettings } from "@/api/settings"
import type { StreamOrderingRule, StreamOrderingScope, StreamOrderingScopeUpdate } from "@/api/settings"
import { useSports } from "@/hooks/useSports"
import { getSportDisplayName } from "@/lib/utils"

export function TeamMultiSelect({
  selected,
  onChange,
  noSelectionLabel = "No teams selected (inactive)",
}: {
  selected: string[]
  onChange: (ids: string[]) => void
  noSelectionLabel?: string
}) {
  const { data: teamFilter } = useTeamFilterSettings()
  const [isOpen, setIsOpen] = useState(false)
  const [search, setSearch] = useState("")
  const containerRef = useRef<HTMLDivElement>(null)

  const { data: leaguesData, isLoading: leaguesLoading } = useQuery({
    queryKey: ["teamPickerLeagues"],
    queryFn: getTeamPickerLeagues,
    staleTime: 5 * 60 * 1000,
  })

  // Only configured leagues — unconfigured leagues have no user-relevant teams
  const allLeagueSlugs = useMemo(
    () => leaguesData?.leagues.filter(l => l.is_configured).map(l => l.slug) ?? [],
    [leaguesData]
  )

  // Fetch teams for every configured league in parallel
  const teamQueries = useQueries({
    queries: allLeagueSlugs.map(slug => ({
      queryKey: ["leagueTeams", slug],
      queryFn: (): Promise<CachedTeam[]> => getLeagueTeams(slug),
      staleTime: 5 * 60 * 1000,
    })),
  })

  const isLoading = leaguesLoading || teamQueries.some(q => q.isLoading)

  // Build league groups; item value is "provider:provider_team_id"
  const leagueGroups = useMemo(() => {
    if (!leaguesData) return []
    const configured = leaguesData.leagues.filter(l => l.is_configured)
    return configured
      .map((league, i) => ({
        slug: league.slug,
        name: league.name,
        teams: (teamQueries[i]?.data ?? [])
          .map((ct: CachedTeam) => ({
            id: `${ct.provider}:${ct.league}:${ct.provider_team_id}`,
            name: ct.team_name,
            abbrev: ct.team_abbrev,
            logo: ct.logo_url,
          }))
          .sort((a: { name: string }, b: { name: string }) =>
            (a.name ?? "").localeCompare(b.name ?? "")),
      }))
      .filter(g => g.teams.length > 0)
  }, [leaguesData, teamQueries])

  // "Default": team filter include list; league-qualified to avoid cross-sport provider ID collisions
  const defaultIds = useMemo(() => {
    if (teamFilter?.mode !== "include" || !teamFilter.include_teams?.length) return []
    return teamFilter.include_teams.map(te => `${te.provider}:${te.league}:${te.team_id}`)
  }, [teamFilter])

  const defaultIdSet = useMemo(() => new Set(defaultIds), [defaultIds])

  const filteredGroups = useMemo(() => {
    if (!search.trim()) return leagueGroups
    const q = search.toLowerCase()
    return leagueGroups
      .map(g => ({
        ...g,
        teams: g.teams.filter(
          t => t.name.toLowerCase().includes(q) || (t.abbrev?.toLowerCase().includes(q) ?? false)
        ),
      }))
      .filter(g => g.teams.length > 0)
  }, [leagueGroups, search])

  useEffect(() => {
    const handler = (e: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) {
        setIsOpen(false)
      }
    }
    document.addEventListener("mousedown", handler)
    return () => document.removeEventListener("mousedown", handler)
  }, [])

  const selectedSet = useMemo(() => new Set(selected), [selected])
  const [expandedLeagues, setExpandedLeagues] = useState<Set<string>>(new Set())
  const isSearching = search.trim().length >= 3
  const isLeagueExpanded = (slug: string) => isSearching || expandedLeagues.has(slug)

  const toggleLeague = (slug: string) => {
    setExpandedLeagues(prev => {
      const next = new Set(prev)
      if (next.has(slug)) next.delete(slug)
      else next.add(slug)
      return next
    })
  }

  const toggle = (id: string) => {
    const next = new Set(selectedSet)
    if (next.has(id)) next.delete(id)
    else next.add(id)
    onChange(Array.from(next))
  }

  const triggerLabel = selected.length === 0
    ? noSelectionLabel
    : `${selected.length} team${selected.length === 1 ? "" : "s"} selected`

  return (
    <div ref={containerRef} className="relative flex-1">
      <button
        type="button"
        onClick={() => setIsOpen(o => !o)}
        className={cn(
          "flex items-center justify-between w-full h-9 px-3 text-sm",
          "bg-background border border-input rounded-md cursor-pointer",
          "hover:border-ring focus:outline-none focus:ring-1 focus:ring-ring",
          selected.length === 0 && "text-muted-foreground"
        )}
      >
        <span className="truncate">{triggerLabel}</span>
        <ChevronDown className={cn("h-4 w-4 ml-1 shrink-0 opacity-50 transition-transform", isOpen && "rotate-180")} />
      </button>

      {isOpen && (
        <div className="absolute z-50 mt-1 w-full min-w-[240px] bg-card border border-border rounded-md shadow-lg">
          <div className="p-2 border-b">
            <Input
              placeholder="Search teams..."
              value={search}
              onChange={e => setSearch(e.target.value)}
              className="h-7 text-sm"
              autoFocus
            />
          </div>

          <div className="max-h-64 overflow-y-auto">
            {isLoading ? (
              <div className="px-3 py-2 text-sm text-muted-foreground flex items-center gap-2">
                <LoaderCircle className="h-3 w-3 animate-spin" />
                Loading teams...
              </div>
            ) : filteredGroups.length === 0 ? (
              <div className="px-3 py-2 text-sm text-muted-foreground">No teams found</div>
            ) : (
              filteredGroups.map(group => {
                const teamsToShow = isLeagueExpanded(group.slug)
                  ? group.teams
                  : group.teams.filter(t => selectedSet.has(t.id) || defaultIdSet.has(t.id))
                if (teamsToShow.length === 0) return null
                return (
                  <div key={group.slug}>
                    <button
                      type="button"
                      onClick={() => toggleLeague(group.slug)}
                      className="w-full flex items-center justify-between px-3 py-1 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground bg-muted/40 sticky top-0 hover:bg-muted/60"
                    >
                      <span>{group.name}</span>
                      <div className="flex items-center gap-1.5">
                        <span className="normal-case opacity-60">{group.teams.length}</span>
                        <ChevronDown className={cn("h-3 w-3 transition-transform", isLeagueExpanded(group.slug) && "rotate-180")} />
                      </div>
                    </button>
                    {teamsToShow.map(team => {
                      const checked = selectedSet.has(team.id)
                      return (
                        <label
                          key={team.id}
                          className={cn(
                            "flex items-center gap-2 px-3 py-1.5 cursor-pointer hover:bg-accent text-sm",
                            checked && "bg-primary/10"
                          )}
                        >
                          <Checkbox checked={checked} onCheckedChange={() => toggle(team.id)} />
                          {team.logo && (
                            <img
                              src={team.logo}
                              alt=""
                              className="h-4 w-4 object-contain shrink-0"
                              onError={(e) => { (e.target as HTMLImageElement).style.display = "none" }}
                            />
                          )}
                          <span className="truncate">
                            {team.name}
                            {team.abbrev && (
                              <span className="text-muted-foreground ml-1 text-xs">({team.abbrev})</span>
                            )}
                          </span>
                        </label>
                      )
                    })}
                  </div>
                )
              })
            )}
          </div>

          <div className="p-1.5 border-t flex gap-1">
            <Button
              variant="outline"
              size="sm"
              className="h-6 text-xs flex-1"
              onClick={() => onChange(defaultIds)}
              disabled={defaultIds.length === 0}
            >
              Default
            </Button>
            <Button
              variant="ghost"
              size="sm"
              className="h-6 text-xs flex-1"
              onClick={() => onChange([])}
            >
              Clear
            </Button>
          </div>
        </div>
      )}
    </div>
  )
}

const RULE_TYPES = [
  { value: "m3u", label: "M3U Account", description: "Match streams by M3U account name" },
  { value: "group", label: "Event Group", description: "Match streams by event group name" },
  { value: "regex", label: "Regex Pattern", description: "Match streams by regex against stream name" },
  { value: "stream_type", label: "Stream Type", description: "Match by how the stream was recognized: event, team, or EPG-matched (time-shared linear)" },
  { value: "team_feed", label: "Specific Team's Feed", description: "Match streams resolved as a particular team's own broadcast — team-branded channels (Brewers.TV), broadcast-market listings, team streams, or home/away markers in the name" },
  { value: "home_feed", label: "Feed Side", description: "Match the home or away side's feed for whichever teams are playing — no team selection needed. Streams whose side we couldn't determine match neither and fall to Everything Else" },
  { value: "dispatcharr_group", label: "Dispatcharr Group", description: "Match channel-source streams by the Dispatcharr channel group you selected as an EPG source" },
  { value: "dispatcharr_channel", label: "Dispatcharr Channel", description: "Match channel-source streams read from one specific Dispatcharr channel" },
  { value: "stats_metric", label: "Stream Stats", description: "Match streams where a numeric stat (resolution, bitrate, fps) meets a threshold" },
] as const

const STREAM_TYPE_OPTIONS = [
  { value: "event", label: "Event stream" },
  { value: "team", label: "Team stream" },
  // EPG-matched is a provenance peer of event/team (came via EPG-guide resolution).
  // Selecting it stores the rule as backend type "epg_match" (see handleStreamTypeChange).
  { value: "epg", label: "EPG matched stream" },
]

function parseStreamTypeValue(value: string) {
  const pipeIdx = value.indexOf("|")
  if (pipeIdx === -1) return { streamType: value, teamIds: [] as string[] }
  return {
    streamType: value.slice(0, pipeIdx),
    teamIds: value.slice(pipeIdx + 1).split(",").filter(Boolean),
  }
}

const NO_VALUE_TYPES = new Set(["team_feed", "not_team_feed", "epg_match", "home_feed", "away_feed", "catch_all"])

// Mirrors backend VALID_RULE_TYPES (database/settings/types.py) — used to validate imports.
const VALID_RULE_TYPES = new Set([
  "m3u", "group", "regex", "stream_type",
  "team_feed", "not_team_feed", "epg_match", "dispatcharr_group", "dispatcharr_channel",
  "home_feed", "away_feed", "stats_metric", "catch_all",
])

interface RuleFormData {
  // Stable client-side id so rows keep their identity across re-sorts.
  // Without this, keying by array index causes focus to follow DOM position
  // instead of the rule, breaking double-digit priority entry (#198).
  _id: number
  type: "m3u" | "group" | "regex" | "stream_type" | "team_feed" | "not_team_feed" | "epg_match" | "dispatcharr_group" | "dispatcharr_channel" | "home_feed" | "away_feed" | "stats_metric" | "catch_all"
  value: string
  priority: number
  // 'priority' rules form the hard first-match band list; 'score' rules add
  // signed points that sum within a band (epic teamarr-5ag). catch_all is always
  // a priority-mode baseline.
  mode: "priority" | "score"
  points: number
  // "Only when" game condition (#539); "" = always
  condition: string
}

const DEFAULT_SCORE_POINTS = 10

// Mirrors backend VALID_RULE_CONDITIONS (database/settings/types.py).
const RULE_CONDITIONS = [
  { value: "", label: "Always" },
  { value: "no_local_broadcast", label: "No local broadcast" },
  { value: "season:postseason", label: "Postseason" },
  { value: "season:regular", label: "Regular season" },
  { value: "season:preseason", label: "Preseason" },
] as const
const VALID_RULE_CONDITIONS = new Set<string>(RULE_CONDITIONS.map(c => c.value))
const CONDITION_HELP =
  "Apply this rule only when the channel's game meets a condition. " +
  "'No local broadcast' uses the broadcasters listed for the game and applies when none is listed for either team — " +
  "an exclusive national game, where a team's own channel is dark. Reliable for US teams; Canadian regional broadcasts are often missing from the listing. " +
  "A game with no listing, and any managed team channel, never meets a condition."

const EMPTY_DP_CHANNELS: ChannelSourceChannel[] = []

const TEAM_FEED_FAMILY = new Set<RuleFormData["type"]>(["team_feed", "not_team_feed"])
// home_feed/away_feed share one UI control (the Feed Side select), collapsed to
// "home_feed" in the outer rule-type dropdown — same pattern as stream_type/epg_match.
const FEED_SIDE_FAMILY = new Set<RuleFormData["type"]>(["home_feed", "away_feed"])
// stream_type and epg_match share one UI control (the Stream Type select). epg_match
// is the backend type emitted when "EPG matched stream" is chosen — the outer rule-type
// dropdown collapses both to "stream_type".
const STREAM_TYPE_FAMILY = new Set<RuleFormData["type"]>(["stream_type", "epg_match"])

function PriorityInput({
  value,
  onCommit,
}: {
  value: number
  onCommit: (next: number) => void
}) {
  // Local string state so the input doesn't re-sort the row mid-keystroke.
  // Commits on blur or Enter; reverts to last valid value if input is invalid.
  const [text, setText] = useState(String(value))

  // Re-sync when the committed value changes externally (render-time "adjust
  // state when props change" pattern — see DispatcharrOutputSettings.tsx).
  const [syncedValue, setSyncedValue] = useState(value)
  if (value !== syncedValue) {
    setSyncedValue(value)
    setText(String(value))
  }

  const commit = () => {
    const parsed = parseInt(text, 10)
    if (!isNaN(parsed) && parsed >= 1 && parsed <= 99) {
      if (parsed !== value) onCommit(parsed)
      else setText(String(value))
    } else {
      setText(String(value))
    }
  }

  return (
    <Input
      type="number"
      min={1}
      max={99}
      value={text}
      onChange={(e) => setText(e.target.value)}
      onBlur={commit}
      onKeyDown={(e) => {
        if (e.key === "Enter") {
          e.preventDefault()
          e.currentTarget.blur()
        }
      }}
      className="text-center"
    />
  )
}

function PointsInput({
  value,
  onCommit,
}: {
  value: number
  onCommit: (next: number) => void
}) {
  // Signed integer points for score-mode rules. Commits on blur/Enter; reverts
  // to the last valid value on invalid input. Range mirrors the backend bound.
  const [text, setText] = useState(String(value))

  // Re-sync when the committed value changes externally (render-time "adjust
  // state when props change" pattern — see PriorityInput above).
  const [syncedValue, setSyncedValue] = useState(value)
  if (value !== syncedValue) {
    setSyncedValue(value)
    setText(String(value))
  }

  const commit = () => {
    const parsed = parseInt(text, 10)
    if (!isNaN(parsed) && parsed >= -100000 && parsed <= 100000) {
      if (parsed !== value) onCommit(parsed)
      else setText(String(value))
    } else {
      setText(String(value))
    }
  }

  return (
    <Input
      type="number"
      min={-100000}
      max={100000}
      value={text}
      onChange={(e) => setText(e.target.value)}
      onBlur={commit}
      onKeyDown={(e) => {
        if (e.key === "Enter") {
          e.preventDefault()
          e.currentTarget.blur()
        }
      }}
      className="text-center"
      placeholder="±pts"
    />
  )
}

function RuleRow({
  rule,
  index,
  onUpdate,
  onDelete,
  m3uAccounts,
  groupNames,
  dpGroupNames,
  dpChannels,
  managedTeamScope = false,
  disabled = false,
}: {
  rule: RuleFormData
  index: number
  onUpdate: (index: number, rule: RuleFormData) => void
  onDelete: (index: number) => void
  m3uAccounts: string[]
  groupNames: string[]
  dpGroupNames: string[]
  dpChannels: ChannelSourceChannel[]
  managedTeamScope?: boolean
  disabled?: boolean
}) {
  const isCatchAll = rule.type === "catch_all"

  const handleTypeChange = (newType: RuleFormData["type"]) => {
    if (newType === rule.type) return
    // Preserve team selection when staying within the team_feed family
    const value = TEAM_FEED_FAMILY.has(rule.type) && TEAM_FEED_FAMILY.has(newType)
      ? rule.value
      : ""
    onUpdate(index, { ...rule, type: newType, value })
  }

  if (isCatchAll) {
    return (
      <fieldset disabled={disabled} className="flex items-center gap-2 rounded-md border bg-muted/30 p-2 disabled:opacity-60">
        <div className="flex-1 grid grid-cols-1 md:grid-cols-12 gap-2 md:items-center">
          <div className="col-span-12 md:col-span-2">
            <span className="text-sm font-medium px-3">Everything Else</span>
          </div>
          <div className="col-span-12 md:col-span-7">
            <span className="text-sm text-muted-foreground italic px-1">All unmatched streams (Not captured by other rules on this page)</span>
          </div>
          <div className="col-span-10 md:col-span-2">
            <PriorityInput
              value={rule.priority}
              onCommit={(priority) => onUpdate(index, { ...rule, priority })}
            />
          </div>
          <div className="col-span-2 md:col-span-1 flex justify-end">
            <Button
              variant="ghost"
              size="icon"
              onClick={() => onDelete(index)}
              className="h-8 w-8 text-destructive hover:text-destructive"
            >
              <Trash2 className="h-4 w-4" />
            </Button>
          </div>
        </div>
      </fieldset>
    )
  }

  return (
    <fieldset disabled={disabled} className="flex items-center gap-2 rounded-md border bg-card p-2 disabled:opacity-60">
      <div className="flex-1 grid grid-cols-1 md:grid-cols-12 gap-2 md:items-center">
        <div className="col-span-12 md:col-span-2">
          <Select
            value={
              TEAM_FEED_FAMILY.has(rule.type)
                ? "team_feed"
                : FEED_SIDE_FAMILY.has(rule.type)
                  ? "home_feed"
                  : STREAM_TYPE_FAMILY.has(rule.type)
                    ? "stream_type"
                    : rule.type
            }
            onChange={(e) => handleTypeChange(e.target.value as RuleFormData["type"])}
          >
            {RULE_TYPES.map(type => (
              <option key={type.value} value={type.value}>{type.label}</option>
            ))}
          </Select>
        </div>

        <div className="col-span-12 md:col-span-5">
          {rule.type === "m3u" ? (
            <Select
              value={rule.value}
              onChange={(e) => onUpdate(index, { ...rule, value: e.target.value })}
            >
              <option value="">Select M3U account...</option>
              {m3uAccounts.map(account => (
                <option key={account} value={account}>{account}</option>
              ))}
            </Select>
          ) : rule.type === "group" ? (
            <Select
              value={rule.value}
              onChange={(e) => onUpdate(index, { ...rule, value: e.target.value })}
            >
              <option value="">Select event group...</option>
              {groupNames.map(name => (
                <option key={name} value={name}>{name}</option>
              ))}
            </Select>
          ) : rule.type === "dispatcharr_group" ? (
            <div className="flex items-center gap-2">
              <Select
                value={rule.value}
                onChange={(e) => onUpdate(index, { ...rule, value: e.target.value })}
              >
                <option value="">Select Dispatcharr group...</option>
                {dpGroupNames.map(name => (
                  <option key={name} value={name}>{name}</option>
                ))}
              </Select>
              <RichTooltip
                content="Sorts streams brought in via Matching → 'Dispatcharr as a Stream Source'. The list shows the Dispatcharr channel groups you selected there. Only channel-source streams carry a Dispatcharr group; regular matched streams are unaffected."
                side="top"
              >
                <Info className="h-3 w-3 text-muted-foreground/50 cursor-help shrink-0" />
              </RichTooltip>
            </div>
          ) : rule.type === "dispatcharr_channel" ? (() => {
            // Stored as "<id>|<name>": the id is what matches, the name is the
            // label shown when the channel list can't be loaded or the channel
            // is gone (#971).
            const savedId = rule.value.split("|", 1)[0]
            const savedName = rule.value.includes("|") ? rule.value.slice(savedId.length + 1) : ""
            const known = dpChannels.some(c => String(c.id) === savedId)
            return (
              <div className="flex items-center gap-2">
                <Select
                  value={savedId}
                  onChange={(e) => {
                    const picked = dpChannels.find(c => String(c.id) === e.target.value)
                    onUpdate(index, { ...rule, value: picked ? `${picked.id}|${picked.name}` : "" })
                  }}
                >
                  <option value="">Select Dispatcharr channel...</option>
                  {savedId && !known && (
                    <option value={savedId}>{savedName || `Channel #${savedId}`} (not in the current list)</option>
                  )}
                  {dpChannels.map(c => (
                    <option key={c.id} value={String(c.id)}>
                      {c.name}{c.group_name ? ` — ${c.group_name}` : ""}
                    </option>
                  ))}
                </Select>
                <RichTooltip
                  content="Ranks streams read from one specific channel under Matching → 'Dispatcharr as a Stream Source'. Matches on the channel itself, so renaming it in Dispatcharr doesn't break the rule. Streams from M3U sources are unaffected."
                  side="top"
                >
                  <Info className="h-3 w-3 text-muted-foreground/50 cursor-help shrink-0" />
                </RichTooltip>
              </div>
            )
          })() : STREAM_TYPE_FAMILY.has(rule.type) ? (() => {
            const isEpg = rule.type === "epg_match"
            // epg_match carries no value; for stream_type parse event/team(+teams) out of value.
            const { streamType, teamIds } = isEpg
              ? { streamType: "epg", teamIds: [] as string[] }
              : parseStreamTypeValue(rule.value)
            const handleStreamTypeChange = (next: string) => {
              // "epg" flips the backend type to epg_match (no value); event/team stay stream_type.
              if (next === "epg") {
                onUpdate(index, { ...rule, type: "epg_match", value: "" })
              } else if (next === "team") {
                onUpdate(index, { ...rule, type: "stream_type", value: teamIds.length ? `team|${teamIds.join(",")}` : "team" })
              } else {
                // "event" or empty: drop any team portion
                onUpdate(index, { ...rule, type: "stream_type", value: next })
              }
            }
            const typeSelect = (
              <Select value={streamType} onChange={(e) => handleStreamTypeChange(e.target.value)}>
                <option value="">Select stream type...</option>
                {STREAM_TYPE_OPTIONS.map(opt => (
                  <option key={opt.value} value={opt.value}>{opt.label}</option>
                ))}
              </Select>
            )
            if (streamType !== "team") return typeSelect
            return (
              <div className="flex gap-2">
                <div className="w-1/2">{typeSelect}</div>
                <div className="w-1/2">
                  <TeamMultiSelect
                    selected={teamIds}
                    onChange={(ids) => onUpdate(index, { ...rule, value: ids.length ? `team|${ids.join(",")}` : "team" })}
                    noSelectionLabel="All team streams"
                  />
                </div>
              </div>
            )
          })() : TEAM_FEED_FAMILY.has(rule.type) ? (
            <div className="flex items-center gap-2">
              {managedTeamScope && (
                <label className="flex items-center gap-1.5 cursor-pointer select-none shrink-0">
                  <Checkbox
                    checked={rule.value === "[channel team]"}
                    onCheckedChange={(checked) =>
                      onUpdate(index, { ...rule, value: checked ? "[channel team]" : "" })
                    }
                  />
                  <span className="text-sm text-muted-foreground">Managed Team</span>
                  <RichTooltip
                    content="Matches the team that owns each persistent Team Channel. Use Invert to demote identified opponent feeds while leaving ambiguous streams untouched."
                    side="top"
                  >
                    <Info className="h-3 w-3 text-muted-foreground/50 cursor-help shrink-0" />
                  </RichTooltip>
                </label>
              )}
              <label className="flex items-center gap-1.5 cursor-pointer select-none shrink-0">
                <Checkbox
                  checked={rule.type === "not_team_feed"}
                  onCheckedChange={(checked) =>
                    onUpdate(index, { ...rule, type: checked ? "not_team_feed" : "team_feed" })
                  }
                />
                <span className="text-sm text-muted-foreground">Invert</span>
                <RichTooltip
                  content="When checked, matches streams that carry home/away/feed markers but are NOT your selected teams' own broadcast — useful for pushing other teams' feeds to the back."
                  side="top"
                >
                  <Info className="h-3 w-3 text-muted-foreground/50 cursor-help shrink-0" />
                </RichTooltip>
              </label>
              {rule.value !== "[channel team]" && (
                <TeamMultiSelect
                  selected={rule.value ? rule.value.split(",") : []}
                  onChange={(ids) => onUpdate(index, { ...rule, value: ids.join(",") })}
                />
              )}
            </div>
          ) : FEED_SIDE_FAMILY.has(rule.type) ? (
            <div className="flex items-center gap-2">
              <Select
                value={rule.type}
                onChange={(e) => onUpdate(index, { ...rule, type: e.target.value as RuleFormData["type"], value: "" })}
              >
                <option value="home_feed">Home side's feed</option>
                <option value="away_feed">Away side's feed</option>
              </Select>
              <RichTooltip
                content="Applies to whichever teams are playing — no team selection needed. A stream whose side couldn't be determined (no feed signal, or a sport with no home/away such as racing) matches NEITHER rule and falls through to Everything Else. It is never treated as the opposite side."
                side="top"
              >
                <Info className="h-3 w-3 text-muted-foreground/50 cursor-help shrink-0" />
              </RichTooltip>
            </div>
          ) : rule.type === "stats_metric" ? (
            <div className="flex items-center gap-2">
              <RichTooltip
                content="Stat values (resolution, bitrate, fps, etc.) come from Dispatcharr's external stream probe — they're only available after Dispatcharr has probed a stream, so freshly added streams may not match until then."
                side="top"
              >
                <Info className="h-3 w-3 text-muted-foreground/50 cursor-help shrink-0" />
              </RichTooltip>
              <div className="flex-1 min-w-0">
                <StatsMetricBuilder
                  value={rule.value}
                  onChange={(v) => onUpdate(index, { ...rule, value: v })}
                />
              </div>
            </div>
          ) : (
            <Input
              value={rule.value}
              onChange={(e) => onUpdate(index, { ...rule, value: e.target.value })}
              placeholder="Regex pattern (e.g., .*HD.*)"
            />
          )}
        </div>

        <div className="col-span-12 md:col-span-2">
          <Select
            value={rule.condition}
            onChange={(e) => onUpdate(index, { ...rule, condition: e.target.value })}
            aria-label="Only when"
          >
            {RULE_CONDITIONS.map(c => (
              <option key={c.value} value={c.value}>{c.label}</option>
            ))}
          </Select>
        </div>

        <div className="col-span-10 md:col-span-2">
          {rule.mode === "score" ? (
            <PointsInput
              value={rule.points}
              onCommit={(points) => onUpdate(index, { ...rule, points })}
            />
          ) : (
            <PriorityInput
              value={rule.priority}
              onCommit={(priority) => onUpdate(index, { ...rule, priority })}
            />
          )}
        </div>

        <div className="col-span-2 md:col-span-1 flex justify-end">
          <Button
            variant="ghost"
            size="icon"
            onClick={() => onDelete(index)}
            className="h-8 w-8 text-destructive hover:text-destructive"
          >
            <Trash2 className="h-4 w-4" />
          </Button>
        </div>
      </div>
    </fieldset>
  )
}

const METRIC_LABELS: Record<string, string> = {
  resolution_width: "Res W",
  resolution_height: "Res H",
  ffmpeg_output_bitrate: "Bitrate",
  source_fps: "FPS",
  audio_bitrate: "Audio",
  sample_rate: "Sample",
  audio_channels: "Audio Ch",
}
const OP_SYMBOLS: Record<string, string> = {
  ">=": "≥", "<=": "≤", ">": ">", "<": "<", "=": "=", is_unknown: "?",
}
// #1171: a stat key typed by hand (one a stream checker writes) may not
// contain the separators the rule value is built from.
const cleanStatKey = (key: string) => key.replace(/[|;]/g, "").trim()
// #1171: a scaled condition's threshold is "step:baseline:max".
const parseScale = (threshold: string) => {
  const [unit = "", baseline = "", cap = ""] = threshold.split(":")
  return { unit, baseline, cap }
}
const scaleSummary = (label: string, threshold: string) => {
  const { unit, baseline, cap } = parseScale(threshold)
  const from = baseline && Number(baseline) !== 0 ? ` above ${baseline}` : ""
  const limit = cap && Number(cap) !== 0 ? `, max ${cap} pts` : ""
  return `${label}: pts per ${unit || "…"}${from}${limit}`
}

function StatsMetricBuilder({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  const [isOpen, setIsOpen] = useState(false)
  const containerRef = useRef<HTMLDivElement>(null)

  type Cond = { metric: string; operator: string; threshold: string }
  // Rows switched to "Custom key…" whose key is still empty: the value string
  // cannot hold that choice, so it lives here until a key is typed (#1171).
  const [customRows, setCustomRows] = useState<Set<number>>(new Set())
  const conditions: Cond[] = (() => {
    const parsed = value.split(";").filter(Boolean).map(cond => {
      const parts = cond.split("|", 3)
      return { metric: parts[0] ?? "", operator: parts[1] ?? ">=", threshold: parts[2] ?? "" }
    })
    return parsed.length > 0 ? parsed : [{ metric: "", operator: ">=", threshold: "" }]
  })()
  const isCustom = (cond: Cond, ci: number) =>
    customRows.has(ci) || (cond.metric !== "" && !(cond.metric in METRIC_LABELS))
  const hasScaled = conditions.some(c => c.operator === "per")

  const serialize = (conds: Cond[]) => conds.map(c => `${c.metric}|${c.operator}|${c.threshold}`).join(";")
  const updateCond = (ci: number, patch: Partial<Cond>) =>
    onChange(serialize(conditions.map((c, i) => i === ci ? { ...c, ...patch } : c)))
  const removeCond = (ci: number) => {
    // Row numbers shift; a row with a typed key is still recognised as custom.
    setCustomRows(new Set())
    onChange(serialize(conditions.filter((_, i) => i !== ci)))
  }
  const addCond = () => onChange(serialize([...conditions, { metric: "", operator: ">=", threshold: "" }]))

  useEffect(() => {
    const onMouseDown = (e: MouseEvent) => {
      if (containerRef.current && !containerRef.current.contains(e.target as Node)) setIsOpen(false)
    }
    const onKeyDown = (e: KeyboardEvent) => { if (e.key === "Escape") setIsOpen(false) }
    document.addEventListener("mousedown", onMouseDown)
    document.addEventListener("keydown", onKeyDown)
    return () => {
      document.removeEventListener("mousedown", onMouseDown)
      document.removeEventListener("keydown", onKeyDown)
    }
  }, [])

  const summary = conditions
    .filter(c => c.metric)
    .map(c => c.operator === "is_unknown"
      ? `${METRIC_LABELS[c.metric] ?? c.metric} unknown`
      : c.operator === "per"
        ? scaleSummary(METRIC_LABELS[c.metric] ?? c.metric, c.threshold)
        : `${METRIC_LABELS[c.metric] ?? c.metric} ${OP_SYMBOLS[c.operator] ?? c.operator} ${c.threshold || "…"}`)
    .join(" AND ")

  const isMulti = conditions.length > 1

  return (
    <div ref={containerRef} className="relative">
      <button
        type="button"
        onClick={() => setIsOpen(o => !o)}
        className={cn(
          "flex h-9 w-full items-center justify-between rounded-md border border-input px-3 text-sm shadow-sm transition-colors",
          "bg-secondary text-foreground cursor-pointer",
          "focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring focus-visible:border-primary",
          isOpen && "ring-1 ring-ring border-primary",
        )}
      >
        <span className={cn("truncate", !summary && "text-muted-foreground italic text-sm")}>
          {summary || "Configure conditions…"}
        </span>
        <ChevronDown className={cn("h-4 w-4 ml-2 shrink-0 text-muted-foreground opacity-50 transition-transform", isOpen && "rotate-180")} />
      </button>

      {isOpen && (
        <div className="absolute z-50 left-0 mt-1 w-full min-w-[360px] rounded-md border border-border bg-card shadow-lg p-3 flex flex-col gap-2">
          {conditions.map((cond, ci) => (
            <div key={ci} className="flex items-center gap-1.5">
              {isMulti && (
                <span className="w-7 shrink-0 text-center text-[10px] font-semibold text-muted-foreground">
                  {ci === 0 ? "" : "AND"}
                </span>
              )}
              <div className="flex flex-col gap-1.5 flex-1 min-w-0">
              <div className="grid gap-1.5 grid-cols-[1fr_84px_84px] min-w-0 items-center">
                <Select
                  value={isCustom(cond, ci) ? "__custom__" : cond.metric}
                  onChange={(e) => {
                    const custom = e.target.value === "__custom__"
                    setCustomRows(rows => {
                      const next = new Set(rows)
                      if (custom) next.add(ci)
                      else next.delete(ci)
                      return next
                    })
                    updateCond(ci, { metric: custom ? "" : e.target.value })
                  }}
                >
                  <option value="">Metric…</option>
                  <option value="resolution_width">Resolution Width (px)</option>
                  <option value="resolution_height">Resolution Height (px)</option>
                  <option value="ffmpeg_output_bitrate">Bitrate (kbps)</option>
                  <option value="source_fps">FPS</option>
                  <option value="audio_bitrate">Audio Bitrate (kbps)</option>
                  <option value="sample_rate">Sample Rate (Hz)</option>
                  <option value="audio_channels">Audio Channels (2 = stereo, 6 = 5.1)</option>
                  <option value="__custom__">Custom key…</option>
                </Select>
                <Select
                  value={cond.operator}
                  onChange={(e) => {
                    const operator = e.target.value
                    // A threshold and a scale are different shapes: start clean.
                    const wasScaled = cond.operator === "per"
                    const threshold = (operator === "per") !== wasScaled ? "" : cond.threshold
                    updateCond(ci, { operator, threshold })
                  }}
                >
                  <option value=">=">≥</option>
                  <option value="<=">≤</option>
                  <option value=">">{">"}</option>
                  <option value="<">{"<"}</option>
                  <option value="=">=</option>
                  <option value="is_unknown">Unknown</option>
                  <option value="per" disabled={hasScaled && cond.operator !== "per"}>Scaled</option>
                </Select>
                {cond.operator === "per" ? (
                  <span className="text-xs text-muted-foreground">see below</span>
                ) : (
                  <Input
                    type="number"
                    value={cond.threshold}
                    onChange={(e) => updateCond(ci, { threshold: e.target.value })}
                    placeholder="Value"
                    disabled={cond.operator === "is_unknown"}
                  />
                )}
              </div>
              {isCustom(cond, ci) && (
                <Input
                  value={cond.metric}
                  onChange={(e) => updateCond(ci, { metric: cleanStatKey(e.target.value) })}
                  placeholder="Stat key exactly as it appears in the stream's stats, e.g. alive"
                  aria-label="Custom stat key"
                  className="h-8 text-xs font-mono"
                />
              )}
              {cond.operator === "per" && (() => {
                const scale = parseScale(cond.threshold)
                const setScale = (patch: Partial<typeof scale>) => {
                  const next = { ...scale, ...patch }
                  updateCond(ci, { threshold: `${next.unit}:${next.baseline}:${next.cap}` })
                }
                return (
                  <div className="flex flex-wrap items-center gap-1.5 text-xs text-muted-foreground">
                    <span>Points for every</span>
                    <Input type="number" min={0} value={scale.unit} onChange={(e) => setScale({ unit: e.target.value })} placeholder="step" aria-label="Step" className="h-7 w-20" />
                    <span>above</span>
                    <Input type="number" value={scale.baseline} onChange={(e) => setScale({ baseline: e.target.value })} placeholder="0" aria-label="Baseline" className="h-7 w-20" />
                    <span>up to</span>
                    <Input type="number" min={0} value={scale.cap} onChange={(e) => setScale({ cap: e.target.value })} placeholder="no max" aria-label="Maximum points" className="h-7 w-20" />
                    <span>pts</span>
                  </div>
                )
              })()}
              </div>
              {isMulti && (
                <button type="button" onClick={() => removeCond(ci)} className="shrink-0 text-muted-foreground hover:text-destructive">
                  <X className="h-3.5 w-3.5" />
                </button>
              )}
            </div>
          ))}
          <button
            type="button"
            onClick={addCond}
            className="flex items-center gap-1 self-start text-xs text-muted-foreground hover:text-foreground mt-0.5"
          >
            <Plus className="h-3 w-3" />
            AND condition
          </button>
          {hasScaled && (
            <p className="text-[11px] text-muted-foreground">
              Scaled: the rule earns its Points once for every full step the stat is above the
              baseline. Bitrate, every 200, up to 50, with 1 point scores a 6000 kbps stream 30.
              It applies to Scoring rules; on a Priority rule it only decides the match.
            </p>
          )}
        </div>
      )}
    </div>
  )
}

// Monotonic source for RuleFormData._id — module-level (not a ref) so it is
// safe to call during render; ids only need to be unique, gaps are fine.
let nextRuleId = 0
const allocateId = () => ++nextRuleId

const isScoringRule = (rule: { mode: RuleFormData["mode"] }) => rule.mode === "score"
const isPriorityRule = (rule: { mode: RuleFormData["mode"] }) => rule.mode === "priority"

interface ScopeDraft {
  id?: number
  name: string
  sports: string[]
  leagues: string[]
}

export function StreamOrderingManager() {
  const { data: settings, isLoading, error } = useStreamOrderingSettings()
  const updateSettings = useUpdateStreamOrderingSettings()
  const { data: scopes = [], isLoading: scopesLoading } = useStreamOrderingScopes()
  const createScope = useCreateStreamOrderingScope()
  const updateScope = useUpdateStreamOrderingScope()
  const deleteScope = useDeleteStreamOrderingScope()
  const { data: managedTeamScope } = useManagedTeamStreamOrderingScope()
  const updateManagedTeamScope = useUpdateManagedTeamStreamOrderingScope()
  const { data: groupsData } = useGroups(true) // Include disabled groups
  const { data: subscription } = useSubscription()

  const [activeTab, setActiveTab] = useState("global")
  const [rules, setRules] = useState<RuleFormData[]>([])
  const [useGlobalScoring, setUseGlobalScoring] = useState(true)
  const [useGlobalPriority, setUseGlobalPriority] = useState(true)
  const [hasChanges, setHasChanges] = useState(false)
  // #1187: the live-event #1 pin as a setting (global only; default on).
  const [pinTopWhileLive, setPinTopWhileLive] = useState(true)
  // #1170: stream limit per channel (global only; 0 = unlimited).
  const [maxStreams, setMaxStreams] = useState(0)
  const [orderingEnabled, setOrderingEnabled] = useState(true)
  const [keepUnmanaged, setKeepUnmanaged] = useState(false)
  const [scopeDraft, setScopeDraft] = useState<ScopeDraft | null>(null)
  const [isImporting, setIsImporting] = useState(false)
  const [exportWarning, setExportWarning] = useState(false)
  const fileInputRef = useRef<HTMLInputElement>(null)

  const isManagedTeamScope = activeTab === "managed-team"
  const activeScope = activeTab === "global" || isManagedTeamScope
    ? undefined
    : scopes.find((scope) => scope.id === Number(activeTab.slice("scope-".length)))
  const isScoped = !!activeScope || isManagedTeamScope

  if (activeTab !== "global" && !isManagedTeamScope && !activeScope && !scopesLoading) {
    setActiveTab("global")
  }
  // The managed-team tab exists only while a managed team channel does. Once
  // the last one is disabled the tab is gone, so the editor must not stay on
  // it (#1196). Undefined = still loading, which is not "no channels".
  if (isManagedTeamScope && managedTeamScope && !managedTeamScope.has_managed_channels) {
    setActiveTab("global")
  }

  // Extract unique M3U account names and group names from groups
  const { m3uAccounts, groupNames } = useMemo(() => {
    if (!groupsData?.groups) {
      return { m3uAccounts: [], groupNames: [] }
    }

    const accounts = new Set<string>()
    const names = new Set<string>()

    for (const group of groupsData.groups) {
      if (group.m3u_account_name) {
        accounts.add(group.m3u_account_name)
      }
      if (group.name) {
        names.add(group.name)
      }
    }

    return {
      m3uAccounts: Array.from(accounts).sort(),
      groupNames: Array.from(names).sort(),
    }
  }, [groupsData])

  // "Dispatcharr Group" rule: the dropdown lists the DP channel groups the user
  // selected as an EPG source (ybt.3) — resolve the saved group ids to names.
  // Shares useChannelGroupsWithChannels with the picker that WRITES those ids
  // (#633): a second, differently-filtered fetch let the two lists disagree, so
  // ids the picker offered resolved to nothing here and silently vanished.
  const { data: appSettings } = useQuery({ queryKey: ["settings"], queryFn: getSettings })
  const { data: dpChannelGroups } = useChannelGroupsWithChannels()
  const { data: dpChannels } = useChannelSourceChannels()
  const dpGroupNames = useMemo(() => {
    const selected = new Set(appSettings?.epg?.epg_channel_source_groups ?? [])
    if (!selected.size || !dpChannelGroups) return []
    return dpChannelGroups.filter(g => selected.has(g.id)).map(g => g.name).sort()
  }, [appSettings, dpChannelGroups])

  const { data: sportsData } = useSports()
  const { data: leaguesData } = useQuery({ queryKey: ["leagues"], queryFn: () => getLeagues() })
  const sportsMap = useMemo(() => sportsData?.sports ?? {}, [sportsData])
  const configuredLeagues = subscription?.leagues
  const subscribedLeagues = useMemo(() => configuredLeagues ?? [], [configuredLeagues])
  const sportItems = useMemo(() =>
    [...new Set(
      (leaguesData?.leagues ?? [])
        .filter((league) => subscribedLeagues.includes(league.slug))
        .map((league) => league.sport),
    )]
      .map((sport) => ({ value: sport, label: getSportDisplayName(sport, sportsMap) }))
      .sort((a, b) => a.label.localeCompare(b.label)),
    [leaguesData, sportsMap, subscribedLeagues],
  )
  const leagueGroups: CheckboxListGroup[] = useMemo(() => {
    const bySport: Record<string, { slug: string; name: string }[]> = {}
    for (const league of leaguesData?.leagues ?? []) {
      if (!subscribedLeagues.includes(league.slug)) continue
      if (!bySport[league.sport]) bySport[league.sport] = []
      bySport[league.sport].push({ slug: league.slug, name: league.name })
    }
    return Object.entries(bySport)
      .sort(([a], [b]) => a.localeCompare(b))
      .map(([sport, leagues]) => ({
        key: sport,
        label: getSportDisplayName(sport, sportsMap),
        items: leagues
          // A league can reach here without a display name (#1316): one
          // unguarded compare threw during render and blanked the page.
          .sort((a, b) => (a.name ?? a.slug).localeCompare(b.name ?? b.slug))
          .map((league) => ({ value: league.slug, label: league.name ?? league.slug })),
      }))
  }, [leaguesData, sportsMap, subscribedLeagues])
  const unavailableScopes = useMemo(() => {
    const sports = new Set<string>()
    const leagues = new Set<string>()
    for (const scope of scopes) {
      if (scope.id === scopeDraft?.id) continue
      scope.sports.forEach((sport) => sports.add(sport))
      scope.leagues.forEach((league) => leagues.add(league))
    }
    return { sports, leagues }
  }, [scopes, scopeDraft?.id])
  const selectableSportItems = useMemo(
    () => sportItems.filter((item) => !unavailableScopes.sports.has(item.value)
      || scopeDraft?.sports.includes(item.value)),
    [sportItems, unavailableScopes, scopeDraft?.sports],
  )
  const selectableLeagueGroups = useMemo(
    () => leagueGroups.map((group) => ({
      ...group,
      items: group.items.filter((item) => !unavailableScopes.leagues.has(item.value)
        || scopeDraft?.leagues.includes(item.value)),
    })).filter((group) => group.items.length > 0),
    [leagueGroups, unavailableScopes, scopeDraft?.leagues],
  )

  // Initialize rules from settings. Legacy rows without mode default to
  // 'priority' (backend already coerces, but guard here for safety). The
  // catch_all baseline is optional — no longer auto-injected.
  // (render-time "adjust state when props change" pattern — see
  // DispatcharrOutputSettings.tsx).
  const currentRules = isManagedTeamScope
    ? managedTeamScope?.rules
    : activeScope?.rules ?? settings?.rules
  const currentSource = isManagedTeamScope ? managedTeamScope : activeScope ?? settings
  const scopedSource = isManagedTeamScope ? managedTeamScope : activeScope
  const globalRuleForms = useMemo<RuleFormData[]>(() => (settings?.rules ?? []).map((rule) => ({
    ...rule,
    _id: allocateId(),
    condition: rule.condition ?? "",
  })), [settings])
  const [syncedSource, setSyncedSource] = useState<typeof currentSource>(undefined)
  if (currentRules && currentSource !== syncedSource) {
    setSyncedSource(currentSource)
    const loaded: RuleFormData[] = currentRules.map(r => ({
      _id: allocateId(),
      type: r.type,
      value: r.value,
      priority: r.priority,
      mode: r.mode ?? "priority",
      points: r.points ?? 0,
      condition: r.condition ?? "",
    }))
    setRules(loaded)
    setUseGlobalScoring(scopedSource?.use_global_scoring ?? false)
    setUseGlobalPriority(scopedSource?.use_global_priority ?? false)
    setPinTopWhileLive(settings?.pin_top_stream_while_live ?? true)
    setMaxStreams(settings?.max_streams_per_channel ?? 0)
    setOrderingEnabled(settings?.stream_ordering_enabled ?? true)
    setKeepUnmanaged(settings?.keep_unmanaged_streams ?? false)
    setHasChanges(false)
  }

  // New rules default to Score (the common case); the Priority section adds
  // hard-band rules explicitly.
  const handleAddScoreRule = () => {
    setRules([
      ...rules,
      { _id: allocateId(), type: "regex", value: "", priority: 99, mode: "score", points: DEFAULT_SCORE_POINTS, condition: "" },
    ])
    setHasChanges(true)
  }

  const handleAddPriorityRule = () => {
    // Find next available priority among priority-mode rules.
    const usedPriorities = new Set(
      [
        ...rules,
        ...(isScoped && useGlobalPriority ? globalRuleForms : []),
      ].filter(r => r.mode === "priority").map(r => r.priority)
    )
    let nextPriority = 1
    while (usedPriorities.has(nextPriority) && nextPriority < 99) {
      nextPriority++
    }
    setRules([
      ...rules,
      { _id: allocateId(), type: "m3u", value: "", priority: nextPriority, mode: "priority", points: 0, condition: "" },
    ])
    setHasChanges(true)
  }

  const handleAddBaseline = () => {
    setRules([
      ...rules,
      { _id: allocateId(), type: "catch_all", value: "", priority: 99, mode: "priority", points: 0, condition: "" },
    ])
    setHasChanges(true)
  }

  const handleUpdateRule = (index: number, updatedRule: RuleFormData) => {
    const newRules = [...rules]
    newRules[index] = updatedRule
    setRules(newRules)
    setHasChanges(true)
  }

  const handleDeleteRule = (index: number) => {
    setRules(rules.filter((_, i) => i !== index))
    setHasChanges(true)
  }

  const serializedRules = (source: RuleFormData[] = rules): StreamOrderingRule[] => source.map((r) => ({
    type: r.type,
    value: r.value.trim(),
    priority: r.priority,
    mode: r.mode,
    points: r.mode === "score" ? r.points : 0,
    // The baseline has no condition: it is what everything else falls to.
    condition: r.type === "catch_all" ? "" : r.condition,
  }))

  const saveScope = (scope: StreamOrderingScope, overrides: Partial<StreamOrderingScopeUpdate> = {}) =>
    updateScope.mutateAsync({
      id: scope.id,
      data: {
        name: scope.name,
        sports: scope.sports,
        leagues: scope.leagues,
        rules: serializedRules(),
        use_global_scoring: useGlobalScoring,
        use_global_priority: useGlobalPriority,
        ...overrides,
      },
    })

  // Reorder-only pass (#576). Disabled while there are unsaved rule edits so
  // the button always applies what the page shows as saved.
  const applyOrdering = useApplyStreamOrdering()
  const handleApplyNow = async () => {
    try {
      const r = await applyOrdering.mutateAsync()
      toast.success(
        `Reordered ${r.channels_reordered} channel${r.channels_reordered === 1 ? "" : "s"} ` +
          `(${r.streams_reordered} streams); stats refreshed for ${r.stats_refreshed}`
      )
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to reorder streams")
    }
  }

  const handleSave = async () => {
    // Validate rules — no-value types (team_feed, not_team_feed, catch_all) don't require a value
    const invalidRules = rules.filter(r => !NO_VALUE_TYPES.has(r.type) && !r.value.trim())

    if (invalidRules.length > 0) {
      toast.error("Please fill in all rule values or remove empty rules")
      return
    }

    try {
      if (activeScope) await saveScope(activeScope)
      else if (isManagedTeamScope) {
        await updateManagedTeamScope.mutateAsync({
          rules: serializedRules(),
          use_global_scoring: useGlobalScoring,
          use_global_priority: useGlobalPriority,
        })
      } else
        await updateSettings.mutateAsync({
          rules: serializedRules(),
          pin_top_stream_while_live: pinTopWhileLive,
          max_streams_per_channel: maxStreams,
          stream_ordering_enabled: orderingEnabled,
          keep_unmanaged_streams: keepUnmanaged,
        })
      toast.success("Stream ordering rules saved")
      setHasChanges(false)
    } catch {
      toast.error("Failed to save stream ordering rules")
    }
  }

  const copyGlobalFamily = (family: "scoring" | "priority") => {
    if (!confirm(`Replace this scope's ${family} rules with the Global rules?`)) return
    const globalRules = settings?.rules ?? []
    const copied = globalRules.filter((rule) =>
      family === "scoring" ? isScoringRule(rule) : isPriorityRule(rule),
    )
    setRules((current) => [
      ...current.filter((rule) => family === "scoring" ? !isScoringRule(rule) : !isPriorityRule(rule)),
      ...copied.map((rule) => ({ ...rule, _id: allocateId(), condition: rule.condition ?? "" })),
    ])
    if (family === "scoring") setUseGlobalScoring(false)
    else setUseGlobalPriority(false)
    setHasChanges(true)
  }

  const clearLocalFamily = (family: "scoring" | "priority") => {
    if (!confirm(`Clear all local ${family} rules for this scope?`)) return
    setRules((current) => current.filter((rule) =>
      family === "scoring" ? !isScoringRule(rule) : !isPriorityRule(rule),
    ))
    setHasChanges(true)
  }

  // Always exports the last *saved* rules, never unsaved editor edits.
  const doExport = () => {
    const payload = {
      rules: (currentRules ?? []).map((r) => ({
        type: r.type,
        value: r.value,
        priority: r.priority,
        mode: r.mode,
        points: r.points,
        condition: r.condition ?? "",
      })),
    }
    const blob = new Blob([JSON.stringify(payload, null, 2)], { type: "application/json" })
    const url = URL.createObjectURL(blob)
    const a = document.createElement("a")
    a.href = url
    a.download = "stream-ordering-rules.json"
    document.body.appendChild(a)
    a.click()
    document.body.removeChild(a)
    URL.revokeObjectURL(url)
    toast.success("Exported stream ordering rules")
  }

  const handleExport = () => {
    // Warn that unsaved edits won't be included, since export uses saved state.
    if (hasChanges) {
      setExportWarning(true)
      return
    }
    doExport()
  }

  const handleImportClick = () => {
    fileInputRef.current?.click()
  }

  const handleImportFile = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0]
    if (!file) return

    setIsImporting(true)
    try {
      const text = await file.text()
      const parsed = JSON.parse(text)
      // Accept either a bare rules array or a { rules: [...] } envelope.
      const importedRules = Array.isArray(parsed) ? parsed : parsed?.rules
      if (!Array.isArray(importedRules)) {
        throw new Error("Invalid format: expected a rules array")
      }

      // Validate against the same constraints the backend PUT enforces.
      // Legacy files predate mode/points: missing mode → 'priority', points → 0.
      const clean: {
        type: RuleFormData["type"]
        value: string
        priority: number
        mode: RuleFormData["mode"]
        points: number
        condition: string
      }[] = []
      for (const r of importedRules) {
        if (!r || typeof r.type !== "string" || !VALID_RULE_TYPES.has(r.type)) continue
        const priority = Number(r.priority)
        if (!Number.isInteger(priority) || priority < 1 || priority > 99) continue
        const value = typeof r.value === "string" ? r.value.trim() : ""
        if (!NO_VALUE_TYPES.has(r.type) && !value) continue
        const mode: RuleFormData["mode"] = r.mode === "score" ? "score" : "priority"
        const pointsRaw = Number(r.points)
        const points =
          mode === "score" && Number.isInteger(pointsRaw)
            ? Math.max(-100000, Math.min(100000, pointsRaw))
            : 0
        // Files exported before #539 carry no condition; an unknown one is dropped.
        const condition =
          typeof r.condition === "string" && VALID_RULE_CONDITIONS.has(r.condition) ? r.condition : ""
        clean.push({ type: r.type as RuleFormData["type"], value, priority, mode, points, condition })
      }

      if (clean.length === 0) {
        throw new Error("No valid rules found in file")
      }

      const accepted = clean.length
      const skipped = importedRules.length - accepted
      // catch_all is optional now — do not force-inject one on import.

      if (activeScope) {
        await saveScope(activeScope, {
          rules: clean,
          use_global_scoring: false,
          use_global_priority: false,
        })
      } else if (isManagedTeamScope) {
        await updateManagedTeamScope.mutateAsync({
          rules: clean,
          use_global_scoring: false,
          use_global_priority: false,
        })
      } else {
        await updateSettings.mutateAsync({ rules: clean })
      }
      const message = skipped > 0
        ? `Imported ${accepted} rules (${skipped} skipped - invalid)`
        : `Imported ${accepted} rules`
      toast.success(message)
      setHasChanges(false)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to import rules")
    } finally {
      setIsImporting(false)
      if (fileInputRef.current) {
        fileInputRef.current.value = ""
      }
    }
  }

  const handleScopeDraftSave = async () => {
    if (!scopeDraft?.name.trim()) {
      toast.error("Enter a name for this ruleset")
      return
    }
    try {
      if (scopeDraft.id && activeScope) {
        await saveScope(activeScope, {
          name: scopeDraft.name.trim(),
          sports: scopeDraft.sports,
          leagues: scopeDraft.leagues,
        })
        setHasChanges(false)
      } else {
        const created = await createScope.mutateAsync({
          name: scopeDraft.name.trim(),
          sports: scopeDraft.sports,
          leagues: scopeDraft.leagues,
          rules: [],
          use_global_scoring: true,
          use_global_priority: true,
        })
        setActiveTab(`scope-${created.id}`)
      }
      setScopeDraft(null)
      toast.success(scopeDraft.id ? "Ruleset updated" : "Ruleset created")
    } catch {
      toast.error(scopeDraft.id ? "Failed to update ruleset" : "Failed to create ruleset")
    }
  }

  const handleDeleteScope = async () => {
    if (!activeScope || !confirm(`Delete the ${activeScope.name} ruleset?`)) return
    try {
      await deleteScope.mutateAsync(activeScope.id)
      setActiveTab("global")
      toast.success("Ruleset deleted")
    } catch {
      toast.error("Failed to delete ruleset")
    }
  }

  if (isLoading) {
    return (
      <Card>
        <CardContent className="flex items-center justify-center py-8">
          <LoaderCircle className="h-6 w-6 animate-spin text-muted-foreground" />
        </CardContent>
      </Card>
    )
  }

  if (error) {
    return (
      <Card>
        <CardContent className="flex items-center gap-2 py-8 text-destructive">
          <CircleAlert className="h-5 w-5" />
          <span>Failed to load stream ordering settings</span>
        </CardContent>
      </Card>
    )
  }

  // Inherited sections render the saved Global family first, followed by their
  // local rules. The Global rows are read-only, while scope-specific rules stay
  // editable and are evaluated alongside their inherited family.
  const displayedRules = isScoped
    ? [
        ...(useGlobalScoring ? globalRuleForms.filter(isScoringRule) : []),
        ...rules.filter(isScoringRule),
        ...(useGlobalPriority ? globalRuleForms.filter(isPriorityRule) : []),
        ...rules.filter(isPriorityRule),
      ]
    : rules

  // Split rules by class for the two sections. catch_all is the optional
  // baseline and sorts among the other Priority rows by its band number.
  const priorityRules = displayedRules.filter(r => r.mode === "priority")
  const scoreRules = displayedRules.filter(r => r.mode === "score")
  const catchAll = displayedRules.find(r => r.type === "catch_all")

  const renderRow = (rule: RuleFormData) => (
    <RuleRow
      key={rule._id}
      rule={rule}
      index={rules.indexOf(rule)}
      onUpdate={handleUpdateRule}
      onDelete={handleDeleteRule}
      m3uAccounts={m3uAccounts}
       groupNames={groupNames}
       dpGroupNames={dpGroupNames}
       dpChannels={dpChannels ?? EMPTY_DP_CHANNELS}
       managedTeamScope={isManagedTeamScope}
       disabled={isScoped && globalRuleForms.includes(rule)}
    />
  )

  return (
    <>
    <div className="mb-0 flex flex-wrap items-end gap-2 border-b">
      <div role="tablist" aria-label="Stream priority rulesets" className="-mb-px flex flex-wrap items-end gap-1">
        {[
          { key: "global", label: "Global" },
          ...(managedTeamScope?.has_managed_channels
            ? [{ key: "managed-team", label: managedTeamScope.name }]
            : []),
          ...scopes.map((scope) => ({ key: `scope-${scope.id}`, label: scope.name })),
        ].map((tab) => {
          const isActive = activeTab === tab.key
          return (
            <button
              key={tab.key}
              type="button"
              role="tab"
              aria-selected={isActive}
              aria-controls="stream-priority-panel"
              onClick={() => setActiveTab(tab.key)}
              className={cn(
                "inline-flex items-center rounded-t-md border border-b-0 px-3 py-1.5 text-sm font-medium transition-colors",
                isActive
                  ? "border-border bg-card text-foreground"
                  : "border-transparent text-muted-foreground hover:bg-muted hover:text-foreground",
              )}
            >
              {tab.key === "global" && (
                <Globe className="mr-1.5 h-3.5 w-3.5 shrink-0 opacity-60" />
              )}
              {tab.key === "managed-team" && (
                <UserRoundCog className="mr-1.5 h-3.5 w-3.5 shrink-0 opacity-60" />
              )}
              {tab.label}
            </button>
          )
        })}
      </div>
      <div className="ml-auto flex gap-2 pb-1">
        {activeScope && (
          <>
            <Button
              variant="outline"
              size="sm"
              onClick={() => setScopeDraft({
                id: activeScope.id,
                name: activeScope.name,
                sports: activeScope.sports,
                leagues: activeScope.leagues,
              })}
            >
              <Pencil className="h-4 w-4 mr-1" />
              Edit scope
            </Button>
            <Button variant="outline" size="sm" onClick={handleDeleteScope} disabled={deleteScope.isPending}>
              <Trash2 className="h-4 w-4 mr-1" />
              Delete
            </Button>
          </>
        )}
        <Button
          variant="outline"
          size="sm"
          onClick={() => setScopeDraft({ name: "", sports: [], leagues: [] })}
        >
          <Plus className="h-4 w-4 mr-1" />
          Add scope
        </Button>
      </div>
    </div>
    <Card className="rounded-t-none border border-t-0">
      <CardHeader>
        <div className="flex flex-col md:flex-row md:items-center justify-between gap-4">
          <div className="space-y-1.5">
            <CardTitle>Stream Priority</CardTitle>
            <CardDescription>
              Order streams within a channel. <strong>Scoring</strong> rules add up points (highest
              total first); <strong>Priority</strong> rules set hard bands that always outrank scoring.
            </CardDescription>
          </div>
          <div className="flex flex-wrap items-center gap-2 shrink-0">
            <Button variant="outline" size="sm" onClick={handleExport} disabled={!currentRules?.length}>
              <Download className="h-4 w-4 mr-1" />
              Export
            </Button>
            <Button variant="outline" size="sm" onClick={handleImportClick} disabled={isImporting}>
              {isImporting ? (
                <LoaderCircle className="h-4 w-4 mr-1 animate-spin" />
              ) : (
                <Upload className="h-4 w-4 mr-1" />
              )}
              Import
            </Button>
            <input
              ref={fileInputRef}
              type="file"
              accept=".json"
              className="hidden"
              onChange={handleImportFile}
            />
          </div>
        </div>
      </CardHeader>
      <CardContent id="stream-priority-panel" role="tabpanel" className="space-y-6">
        {/* Scoring section (primary — new rules default here) */}
        <div className="space-y-2">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="space-y-0.5">
            <div className="flex items-center gap-3">
              <h3 className="text-sm font-semibold">Scoring</h3>
              {isScoped && (
                <label className="flex items-center gap-1.5 text-xs text-muted-foreground cursor-pointer">
                  <Checkbox
                    checked={useGlobalScoring}
                    onCheckedChange={(checked) => {
                      setUseGlobalScoring(checked === true)
                      setHasChanges(true)
                    }}
                  />
                  Inherit Global
                </label>
              )}
            </div>
            <p className="text-xs text-muted-foreground">
              Every matching rule adds its points; streams sort by total (highest first) within
              their band. Use negative points to push streams down.
            </p>
            </div>
            {isScoped && !useGlobalScoring && (
              <div className="flex gap-1">
                <Button variant="ghost" size="sm" onClick={() => copyGlobalFamily("scoring")}>
                  <Copy className="h-4 w-4 mr-1" />
                  Clone from Global
                </Button>
                <Button variant="ghost" size="sm" onClick={() => clearLocalFamily("scoring")}>
                  <Trash2 className="h-4 w-4 mr-1" />
                  Clear rules
                </Button>
              </div>
            )}
          </div>

          <div className="space-y-2">
          {scoreRules.length > 0 && (
            <div className="space-y-2">
              <div className="hidden md:grid grid-cols-12 gap-2 px-2 text-xs font-medium text-muted-foreground">
                <div className="col-span-2">Type</div>
                <div className="col-span-5">Value</div>
                <div className="col-span-2 flex items-center gap-1">
                  Only when
                  <RichTooltip content={CONDITION_HELP} side="top">
                    <Info className="h-3 w-3 text-muted-foreground/50 cursor-help shrink-0" />
                  </RichTooltip>
                </div>
                <div className="col-span-2 text-center">Points</div>
                <div className="col-span-1"></div>
              </div>
              {scoreRules.slice().sort((a, b) => b.points - a.points).map(renderRow)}
            </div>
          )}

          <Button variant="outline" size="sm" onClick={handleAddScoreRule}>
            <Plus className="h-4 w-4 mr-1" />
            Add scoring rule
          </Button>
          </div>
        </div>

        {/* Priority section (hard-order escape hatch) */}
        <div className="space-y-2 border-t pt-4">
          <div className="flex flex-wrap items-start justify-between gap-2">
            <div className="space-y-0.5">
            <div className="flex items-center gap-3">
              <h3 className="text-sm font-semibold">
              Priority <span className="font-normal text-muted-foreground">— hard order</span>
              </h3>
              {isScoped && (
                <label className="flex items-center gap-1.5 text-xs text-muted-foreground cursor-pointer">
                  <Checkbox
                    checked={useGlobalPriority}
                    onCheckedChange={(checked) => {
                      setUseGlobalPriority(checked === true)
                      setHasChanges(true)
                    }}
                  />
                  Inherit Global
                </label>
              )}
            </div>
            <p className="text-xs text-muted-foreground">
              The first rule a stream matches sets its band, and bands always outrank scoring — use
              these for “must always win/lose”. Lower number = higher. Optional.
            </p>
            </div>
            {isScoped && !useGlobalPriority && (
              <div className="flex gap-1">
                <Button variant="ghost" size="sm" onClick={() => copyGlobalFamily("priority")}>
                  <Copy className="h-4 w-4 mr-1" />
                  Clone from Global
                </Button>
                <Button variant="ghost" size="sm" onClick={() => clearLocalFamily("priority")}>
                  <Trash2 className="h-4 w-4 mr-1" />
                  Clear rules
                </Button>
              </div>
            )}
          </div>

          <div className="space-y-2">
          {(priorityRules.length > 0 || catchAll) && (
            <div className="space-y-2">
              <div className="hidden md:grid grid-cols-12 gap-2 px-2 text-xs font-medium text-muted-foreground">
                <div className="col-span-2">Type</div>
                <div className="col-span-5">Value</div>
                <div className="col-span-2 flex items-center gap-1">
                  Only when
                  <RichTooltip content={CONDITION_HELP} side="top">
                    <Info className="h-3 w-3 text-muted-foreground/50 cursor-help shrink-0" />
                  </RichTooltip>
                </div>
                <div className="col-span-2 text-center">Priority</div>
                <div className="col-span-1"></div>
              </div>
              {priorityRules.slice().sort((a, b) => a.priority - b.priority).map(renderRow)}
            </div>
          )}

          <div className="flex flex-wrap gap-2">
            <Button variant="outline" size="sm" onClick={handleAddPriorityRule}>
              <Plus className="h-4 w-4 mr-1" />
              Add priority rule
            </Button>
            {!catchAll && (
              <Button variant="ghost" size="sm" onClick={handleAddBaseline}>
                <Plus className="h-4 w-4 mr-1" />
                Add baseline (Everything Else)
              </Button>
            )}
          </div>
          </div>
        </div>

        {displayedRules.length === 0 && (
          <p className="text-center text-xs text-muted-foreground pt-1">
            No rules yet — streams keep their addition order.
          </p>
        )}

        {!isScoped && (
          <div className="pt-2 border-t space-y-1">
            <label className="flex items-center gap-2 text-sm cursor-pointer">
              <Checkbox
                checked={orderingEnabled}
                onCheckedChange={(checked) => {
                  setOrderingEnabled(checked === true)
                  setHasChanges(true)
                }}
              />
              Teamarr orders the streams on each channel
            </label>
            <p className="text-xs text-muted-foreground pl-6 pb-2">
              {orderingEnabled
                ? "On: streams are ordered by the rules on this page, every run."
                : "Off: Teamarr never changes the order of a channel's streams, so an order set in Dispatcharr or by another tool stays. It still adds a newly matched stream at the end and removes one that is gone. The rules on this page, the two settings below and all scoped rules do not apply. A stream another tool takes off a channel is added back while it still matches."}
            </p>
            <label className="flex items-center gap-2 text-sm cursor-pointer">
              <Checkbox
                disabled={orderingEnabled}
                checked={!orderingEnabled && keepUnmanaged}
                onCheckedChange={(checked) => {
                  setKeepUnmanaged(checked === true)
                  setHasChanges(true)
                }}
              />
              Leave streams Teamarr did not add
            </label>
            <p className="text-xs text-muted-foreground pl-6 pb-2">
              {orderingEnabled
                ? "Available when Teamarr does not order the streams. While it does, a stream on a channel that Teamarr did not put there is removed."
                : "On: a stream that you or another tool put on a channel stays where it is. Off: it is removed on the next run. Either way, a stream Teamarr itself took off a channel stays off."}
            </p>
            <label className="flex items-center gap-2 text-sm cursor-pointer">
              <Checkbox
                disabled={!orderingEnabled}
                checked={pinTopWhileLive}
                onCheckedChange={(checked) => {
                  setPinTopWhileLive(checked === true)
                  setHasChanges(true)
                }}
              />
              Keep the top stream fixed once the event starts
            </label>
            <p className="text-xs text-muted-foreground pl-6">
              On: the stream a viewer is watching stays #1 for the whole event. Off: rules can
              move the top stream during the event, for example when a stream checker reports
              better stats.
            </p>
            <label className="flex items-center gap-2 text-sm pt-2">
              Maximum streams per channel
              <Input
                type="number"
                min={0}
                max={500}
                disabled={!orderingEnabled}
                value={maxStreams}
                onChange={(e) => {
                  const value = Number.parseInt(e.target.value, 10)
                  setMaxStreams(Number.isNaN(value) ? 0 : Math.min(Math.max(value, 0), 500))
                  setHasChanges(true)
                }}
                className="h-7 w-20"
              />
            </label>
            <p className="text-xs text-muted-foreground">
              0 = no limit. Otherwise each channel keeps its best streams by the rules above, up
              to this number, and the rest are held back until they rank higher. The stream
              kept at #1 during a live event is never held back, and streams matched by an
              exception keyword are not counted. Applies to event and team channels.
            </p>
          </div>
        )}

        <div className="flex items-center justify-between gap-3 pt-2 border-t">
          <RichTooltip
            content={
              <>
                Re-sorts every managed channel's streams by the saved rules right now, pulling
                fresh Stream Stats from Dispatcharr first. Nothing else runs — no matching, no
                EPG rebuild. Like a manual generation, this can move a live channel's #1 stream.
              </>
            }
          >
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={handleApplyNow}
              disabled={applyOrdering.isPending || hasChanges || !orderingEnabled}
            >
              {applyOrdering.isPending ? (
                <LoaderCircle className="h-4 w-4 mr-2 animate-spin" />
              ) : (
                <ArrowDownUp className="h-4 w-4 mr-2" />
              )}
              Order streams now
            </Button>
          </RichTooltip>
          <SaveButton
            onClick={handleSave}
            pending={updateSettings.isPending || updateScope.isPending || updateManagedTeamScope.isPending}
            disabled={!hasChanges}
          />
        </div>

        <p className="text-xs text-muted-foreground">
          Changes take effect on the next EPG generation. Existing channel streams will be reordered.
        </p>
      </CardContent>
    </Card>

    <Dialog open={exportWarning} onOpenChange={(open) => !open && setExportWarning(false)}>
      <DialogContent onClose={() => setExportWarning(false)}>
        <DialogHeader>
          <DialogTitle>Unsaved changes</DialogTitle>
          <DialogDescription>
            Export uses your last saved rules — the changes you haven't saved yet won't be
            included. Save first if you want them in the file.
          </DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button variant="outline" onClick={() => setExportWarning(false)}>
            Cancel
          </Button>
          <Button
            onClick={() => {
              setExportWarning(false)
              doExport()
            }}
          >
            Export saved rules
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>

    <Dialog open={!!scopeDraft} onOpenChange={(open) => !open && setScopeDraft(null)}>
      <DialogContent onClose={() => setScopeDraft(null)} className="max-w-xl">
        <DialogHeader>
          <DialogTitle>{scopeDraft?.id ? "Edit stream ordering scope" : "Add stream ordering scope"}</DialogTitle>
          <DialogDescription>
            Apply this ruleset to any combination of sports and leagues. A matching league takes
            precedence over a sport-only scope.
          </DialogDescription>
        </DialogHeader>
        {scopeDraft && (
          <div className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="stream-ordering-scope-name">Name</Label>
              <Input
                id="stream-ordering-scope-name"
                value={scopeDraft.name}
                onChange={(event) => setScopeDraft({ ...scopeDraft, name: event.target.value })}
                placeholder="e.g., Baseball"
                autoFocus
              />
            </div>
            <div className="space-y-1.5">
              <Label>Sports (optional)</Label>
              <CheckboxListPicker
                selected={scopeDraft.sports}
                onChange={(sports) => setScopeDraft({ ...scopeDraft, sports })}
                items={selectableSportItems}
                searchPlaceholder="Search sports..."
                maxHeight="max-h-36"
              />
            </div>
            <div className="space-y-1.5">
              <Label>Leagues (optional)</Label>
              <CheckboxListPicker
                selected={scopeDraft.leagues}
                onChange={(leagues) => setScopeDraft({ ...scopeDraft, leagues })}
                groups={selectableLeagueGroups}
                searchPlaceholder="Search leagues..."
                maxHeight="max-h-48"
              />
            </div>
          </div>
        )}
        <DialogFooter>
          <Button variant="outline" onClick={() => setScopeDraft(null)}>Cancel</Button>
          <Button
            onClick={handleScopeDraftSave}
            disabled={
              createScope.isPending || updateScope.isPending || !scopeDraft?.name.trim()
              || (!scopeDraft?.sports.length && !scopeDraft?.leagues.length)
            }
          >
            {(createScope.isPending || updateScope.isPending) && <LoaderCircle className="h-4 w-4 mr-1 animate-spin" />}
            {scopeDraft?.id ? "Update scope" : "Create scope"}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
    </>
  )
}
