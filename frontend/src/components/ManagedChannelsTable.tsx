import React, { useState, useMemo, useRef, useEffect, useCallback } from "react"
import { toast } from "sonner"
import { CollapsibleSection } from "@/components/ui/collapsible-section"
import { StickyActionBar } from "@/components/ui/sticky-action-bar"
import { Spinner } from "@/components/ui/spinner"
import { RichTooltip } from "@/components/ui/rich-tooltip"
import { useMutation, useQueryClient } from "@tanstack/react-query"
import {
  Trash2,
  LoaderCircle,
  Clock,
  Tv,
  Search,
  TriangleAlert,
  X,
  ChevronRight,
  ChevronDown,
  Info,
} from "lucide-react"
import { Button } from "@/components/ui/button"
import { Card, CardContent } from "@/components/ui/card"
import { Badge } from "@/components/ui/badge"
import { Checkbox } from "@/components/ui/checkbox"
import { Input } from "@/components/ui/input"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { FilterSelect } from "@/components/ui/filter-select"
import {
  useManagedChannels,
  useDeleteManagedChannel,
  usePendingDeletions,
} from "@/hooks/useChannels"
import { useGroups } from "@/hooks/useGroups"
import { useQuery } from "@tanstack/react-query"
import { getLeagues } from "@/api/teams"
import {
  deleteManagedChannel,
  getChannelStreams,
  removeChannelStream,
  restoreChannelStream,
} from "@/api/channels"
import type {
  ManagedChannel,
  ChannelStreamEntry,
  ChannelStreamsResponse,
  RemovedStreamEntry,
  StreamRuleMatch,
} from "@/api/channels"
import { OrphansDialog } from "@/components/managed-channels/OrphansDialog"
import { ResetAllDialog } from "@/components/managed-channels/ResetAllDialog"
import { getLeagueDisplayName, getSportDisplayName } from "@/lib/utils"
import { audioChannelLayout } from "@/lib/audio-channels"
import { useSports } from "@/hooks/useSports"
import { useRowSelection } from "@/hooks/useRowSelection"
import { ConfirmDialog } from "@/components/ui/confirm-dialog"
import { useGenerationProgress } from "@/hooks/useGenerationProgress"
import { useDateFormat } from "@/hooks/useDateFormat"

// Sports whose events aren't a team-vs-team matchup — the event NAME is the
// event (fight card, race weekend, tournament), not the participant pair.
// Mirrors the matcher's EVENT_CARD/RACING categories (classifier.py).
const NON_MATCHUP_SPORTS = new Set(["mma", "boxing", "wrestling", "racing", "golf"])

/**
 * Compact event line (#403): "MLB | LAA/MIN". Team abbreviations when the row
 * has them (rows created before they were populated fall back to full names);
 * card/racing sports show the event name ("UFC 329: McGregor vs. Holloway 2").
 * No feed label here — the feed is a stream variant of the event, and lives in
 * the channel name. Title carries the full matchup.
 */
function eventSummary(
  channel: ManagedChannel,
  leagueLabel: string | null
): { text: string; title: string } {
  if (channel.channel_type === "team") {
    const text = channel.exception_keyword ? "Team keyword channel" : "Persistent team channel"
    return { text, title: text }
  }
  const fullMatchup =
    channel.home_team || channel.away_team
      ? `${channel.away_team ?? ""} / ${channel.home_team ?? ""}`
      : null
  const matchup =
    channel.sport && NON_MATCHUP_SPORTS.has(channel.sport)
      ? (channel.event_name ?? fullMatchup ?? "-")
      : channel.away_team_abbrev && channel.home_team_abbrev
        ? `${channel.away_team_abbrev}/${channel.home_team_abbrev}`
        : (fullMatchup ?? channel.event_name ?? "-")
  const prefix = leagueLabel && leagueLabel !== "-" ? `${leagueLabel} | ` : ""
  return {
    text: `${prefix}${matchup}`,
    title: channel.event_name ?? fullMatchup ?? "",
  }
}

function StreamStatsBadges({ stats }: { stats: Record<string, unknown> | null }) {
  if (!stats) return <span className="text-muted-foreground">—</span>

  const chip = (content: React.ReactNode) => (
    <span className="inline-flex rounded px-1.5 py-0.5 bg-muted text-[11px] font-mono leading-none text-muted-foreground">
      {content}
    </span>
  )

  const chips: React.ReactNode[] = []

  const resolution = stats.resolution as string | undefined
  if (resolution && resolution.includes("x")) {
    chips.push(chip(resolution.replace("x", "×")))
  }

  const fps = stats.source_fps as number | undefined
  if (fps != null) chips.push(chip(`${fps}fps`))

  const bitrate = stats.ffmpeg_output_bitrate as number | undefined
  if (bitrate != null) chips.push(chip(bitrate >= 1000 ? `${(bitrate / 1000).toFixed(1)} Mbps` : `${bitrate} kbps`))

  const audioBitrate = stats.audio_bitrate as number | undefined
  if (audioBitrate != null) chips.push(chip(`${audioBitrate} kbps audio`))

  const sampleRate = stats.sample_rate as number | undefined
  if (sampleRate != null) chips.push(chip(`${(sampleRate / 1000).toFixed(0)} kHz`))

  // 2.0 = stereo, 5.1 = surround; a high audio bitrate alone does not say which (#1234).
  const audioLayout = audioChannelLayout(stats.audio_channels)
  if (audioLayout) chips.push(chip(`${audioLayout} ch`))

  if (chips.length === 0) return <span className="text-muted-foreground">—</span>

  return <div className="flex flex-wrap gap-1 items-center">{chips.map((c, i) => <React.Fragment key={i}>{c}</React.Fragment>)}</div>
}

function getMatchMethodBadge(method: string | null) {
  if (!method) return null
  switch (method) {
    case "epg":
      return <Badge variant="info" className="text-xs">EPG</Badge>
    case "fuzzy":
      return <Badge variant="secondary" className="text-xs">Fuzzy</Badge>
    case "exact":
      return <Badge variant="outline" className="text-xs">Exact</Badge>
    default:
      return <Badge variant="outline" className="text-xs">{method}</Badge>
  }
}

const RULE_TYPE_LABELS: Record<string, string> = {
  m3u: "M3U Account",
  group: "Event Group",
  regex: "Regex",
  stream_type: "Stream Type",
  team_feed: "Specific Team's Feed",
  not_team_feed: "Not That Team's Feed",
  home_feed: "Home Side's Feed",
  away_feed: "Away Side's Feed",
  epg_match: "EPG Match",
  dispatcharr_group: "Dispatcharr Group",
  dispatcharr_channel: "Dispatcharr Channel",
  stats_metric: "Stats Metric",
  catch_all: "Everything else",
}

// A dispatcharr_channel rule stores "<id>|<name>" (#971); show the name.
function ruleValueLabel(type: string, value: string): string {
  if (type !== "dispatcharr_channel") return value
  const pipe = value.indexOf("|")
  return pipe === -1 ? `Channel #${value}` : value.slice(pipe + 1)
}

// "Only when" game conditions (#539), as shown beside a matched rule.
const RULE_CONDITION_LABELS: Record<string, string> = {
  no_local_broadcast: "no local broadcast",
  "season:postseason": "postseason",
  "season:regular": "regular season",
  "season:preseason": "preseason",
}

// Close a popover on outside-click / Escape. Shared by the click-popovers below
// (same behavior as StatsMetricBuilder's dropdown).
function useOutsideDismiss(
  ref: React.RefObject<HTMLElement | null>,
  open: boolean,
  setOpen: (v: boolean) => void,
) {
  useEffect(() => {
    if (!open) return
    const onMouseDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false)
    }
    const onKeyDown = (e: KeyboardEvent) => { if (e.key === "Escape") setOpen(false) }
    document.addEventListener("mousedown", onMouseDown)
    document.addEventListener("keydown", onKeyDown)
    return () => {
      document.removeEventListener("mousedown", onMouseDown)
      document.removeEventListener("keydown", onKeyDown)
    }
  }, [ref, open, setOpen])
}

// Collapsed-priority stride: once any score rule exists the backend stores
// priority as band*STRIDE - clamped_score (see services/stream_ordering.py
// BAND_STRIDE). The score clamp (STRIDE/2 - 1) guarantees collapsed values land
// >= 500_001, while plain priority/sequential numbers stay <= NO_MATCH_PRIORITY
// (999). We split on that gap, NOT on STRIDE: a band-1 stream with a positive
// score collapses to e.g. 999_975, which is < STRIDE but is still a scored value.
const BAND_STRIDE = 1_000_000
const NO_MATCH_PRIORITY = 999

function decodePriority(priority: number): { band: number; score: number; scored: boolean } {
  if (priority <= NO_MATCH_PRIORITY) return { band: priority, score: 0, scored: false }
  const band = Math.round(priority / BAND_STRIDE)
  return { band, score: band * BAND_STRIDE - priority, scored: true }
}

const fmtSigned = (n: number) => (n > 0 ? `+${n}` : String(n))

// Clickable priority → compact popover explaining a stream's ordering: the hard
// band (priority-mode winner) plus any additive score contributions. The stored
// number is decoded to band(+score); staleness compares stored vs the freshly
// recomputed `expected` priority.
function PriorityCell(
  { priority, expected, rules, sortingScope, generating }:
  { priority: number; expected: number; rules: StreamRuleMatch[]; sortingScope: string; generating: boolean },
) {
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  useOutsideDismiss(ref, open, setOpen)

  // Nothing to explain and not generating → just the number.
  if (rules.length === 0 && !generating) {
    return <span className="text-muted-foreground">{priority}</span>
  }

  const { band, score, scored } = decodePriority(priority)

  // Priority-mode rules (band): winners first, then ascending priority.
  // Score-mode rules (additive contributors) listed after.
  const priorityMatches = [...rules]
    .filter((r) => r.mode !== "score")
    .sort((a, b) => Number(b.is_winner) - Number(a.is_winner) || a.priority - b.priority)
  const scoreMatches = rules.filter((r) => r.mode === "score")

  // The popover evaluates CURRENT rules; the stored number is from the last
  // generation run. If the recomputed `expected` disagrees, rules changed since
  // this stream was ordered and the stored order is stale until the next run.
  // While a generation runs the number is mid-update, so show a spinner instead.
  const stale = !generating && expected !== priority

  return (
    <div className="relative inline-block" ref={ref}>
      <button
        onClick={() => setOpen((v) => !v)}
        className={`inline-flex items-center gap-1 underline decoration-dotted underline-offset-2 ${
          stale
            ? "text-amber-500 decoration-amber-500 hover:text-amber-400"
            : "text-muted-foreground hover:text-foreground"
        }`}
        title={
          generating
            ? "Generation in progress — priority is updating"
            : stale
              ? "Rules changed since last sync — click for details"
              : "Show matched rules"
        }
      >
        {generating ? (
          <LoaderCircle className="h-3 w-3 animate-spin" />
        ) : (
          <>
            <span>{band}{stale && "*"}</span>
            {scored && score !== 0 && (
              <span className={`text-[10px] tabular-nums ${score > 0 ? "text-emerald-500" : "text-rose-500"}`}>
                {fmtSigned(score)}
              </span>
            )}
          </>
        )}
      </button>
      {open && (
        <div className="absolute left-0 top-full z-50 mt-1 w-64 rounded-md border bg-popover p-1.5 shadow-lg">
          <div className="px-1 pb-1 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground/60">
            Matched rules
          </div>
          <div className="px-1 pb-1 text-[10px] text-muted-foreground">
            Sorting scope: <span className="font-medium text-foreground">{sortingScope}</span>
          </div>
          <div className="space-y-0.5">
            {priorityMatches.map((r, i) => (
              <div
                key={`p${i}`}
                className={`flex items-start gap-1.5 rounded px-1 py-0.5 ${
                  r.is_winner ? "bg-primary/10" : ""
                } ${r.type === "catch_all" && !r.is_winner ? "opacity-50" : ""}`}
              >
                <span className="shrink-0 font-mono text-[11px] leading-5 tabular-nums text-muted-foreground">
                  {r.priority}
                </span>
                <span className="min-w-0 flex-1">
                  <span className="flex items-center gap-1.5">
                    <span className="text-[11px] font-medium leading-5 truncate">
                      {RULE_TYPE_LABELS[r.type] ?? r.type}
                    </span>
                    {r.is_winner && (
                      <Badge variant="info" className="shrink-0 text-[9px] px-1 py-0">band</Badge>
                    )}
                  </span>
                  {r.value && (
                    <span className="block truncate font-mono text-[10px] text-muted-foreground" title={r.value}>
                      {ruleValueLabel(r.type, r.value)}
                    </span>
                  )}
                  {r.condition && (
                    <span className="block truncate text-[10px] text-muted-foreground">
                      only when {RULE_CONDITION_LABELS[r.condition] ?? r.condition}
                    </span>
                  )}
                </span>
              </div>
            ))}
            {scoreMatches.map((r, i) => (
              <div key={`s${i}`} className="flex items-start gap-1.5 rounded px-1 py-0.5">
                <span className={`shrink-0 font-mono text-[11px] leading-5 tabular-nums ${r.points > 0 ? "text-emerald-500" : r.points < 0 ? "text-rose-500" : "text-muted-foreground"}`}>
                  {fmtSigned(r.points)}
                </span>
                <span className="min-w-0 flex-1">
                  <span className="text-[11px] font-medium leading-5 truncate">
                    {RULE_TYPE_LABELS[r.type] ?? r.type}
                  </span>
                  {r.value && (
                    <span className="block truncate font-mono text-[10px] text-muted-foreground" title={r.value}>
                      {ruleValueLabel(r.type, r.value)}
                    </span>
                  )}
                  {r.condition && (
                    <span className="block truncate text-[10px] text-muted-foreground">
                      only when {RULE_CONDITION_LABELS[r.condition] ?? r.condition}
                    </span>
                  )}
                </span>
              </div>
            ))}
          </div>
          {scoreMatches.length > 0 && (
            <div className="mt-1 border-t pt-1 px-1 text-[10px] leading-snug text-muted-foreground">
              Band {band} · Score {fmtSigned(scoreMatches.reduce((s, r) => s + (r.points || 0), 0))}
            </div>
          )}
          {generating ? (
            <div className="mt-1 border-t pt-1 text-[10px] leading-snug text-muted-foreground">
              Generation in progress — the order is updating.
            </div>
          ) : stale ? (
            <div className="mt-1 border-t pt-1 text-[10px] leading-snug text-amber-500">
              Rules changed since this stream was ordered. The order above applies on the next
              generation run.
            </div>
          ) : null}
        </div>
      )}
    </div>
  )
}

const METHOD_INFO: Record<string, { label: string; desc: string }> = {
  epg: { label: "EPG", desc: "Matched via Dispatcharr's program guide (program title / sub-title)." },
  fuzzy: { label: "Fuzzy", desc: "Matched by fuzzy comparison of the stream name to the event." },
  exact: { label: "Exact", desc: "Exact name match." },
  cache: { label: "Cache", desc: "Reused a previously cached match for this stream." },
  alias: { label: "Alias", desc: "Matched via a user-defined team alias." },
  pattern: { label: "Pattern", desc: "Matched via a team-name pattern." },
  keyword: { label: "Keyword", desc: "Matched via an event keyword (e.g. UFC / boxing cards)." },
  user_corrected: { label: "Pinned", desc: "Manually corrected by you — pinned, never auto-rematched." },
  no_match: { label: "No match", desc: "No event matched this stream." },
}

// Which side of the matchup a stream's feed is (#533). Tri-state: home, away,
// or unknown — rendered as an em dash, NOT as one of the two sides. Unknown
// means either no feed signal on the stream or a sport with no home/away at
// all, and it deliberately matches neither feed-side ordering rule.
function FeedSideCell({ side }: { side?: string | null }) {
  if (side !== "home" && side !== "away") {
    return <span className="text-muted-foreground/60">—</span>
  }
  const isHome = side === "home"
  return (
    <span
      className={`inline-flex items-center rounded px-1.5 py-0.5 text-[11px] font-medium ${
        isHome
          ? "bg-emerald-500/10 text-emerald-600 dark:text-emerald-400"
          : "bg-sky-500/10 text-sky-600 dark:text-sky-400"
      }`}
    >
      {isHome ? "HOME" : "AWAY"}
    </span>
  )
}

// Clickable match-method badge → popover explaining how/why the stream matched
// its event. Combines fields always on the stream (method, type, exception
// keyword) with cache-derived detail (matched event, user correction) that's
// only present for fingerprint-cached matches.
function MethodCell({ stream }: { stream: ChannelStreamEntry }) {
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  useOutsideDismiss(ref, open, setOpen)
  const { formatRelativeTime } = useDateFormat()

  const badge = getMatchMethodBadge(stream.match_method)
  if (!badge) return <span className="text-muted-foreground">—</span>

  const info = stream.match_method ? METHOD_INFO[stream.match_method] : undefined
  // The finer cache method only adds value when it differs from the badge method.
  const finer =
    stream.cache_match_method && stream.cache_match_method !== stream.match_method
      ? METHOD_INFO[stream.cache_match_method] ?? { label: stream.cache_match_method, desc: "" }
      : undefined

  return (
    <div className="relative inline-block" ref={ref}>
      <button onClick={() => setOpen((v) => !v)} title="Show match details" className="cursor-pointer">
        {badge}
      </button>
      {open && (
        <div className="absolute left-0 top-full z-50 mt-1 w-72 rounded-md border bg-popover p-2 shadow-lg space-y-1.5">
          <div className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground/60">
            Match details
          </div>
          <div>
            <span className="text-[11px] font-medium">{info?.label ?? stream.match_method}</span>
            {info?.desc && <p className="text-[10px] text-muted-foreground leading-snug">{info.desc}</p>}
          </div>
          {finer && (
            <div className="text-[10px] text-muted-foreground">
              Cache method: <span className="font-medium text-foreground">{finer.label}</span>
            </div>
          )}
          {stream.cache_created_at && (
            <div className="text-[10px] text-muted-foreground">
              Cached {formatRelativeTime(stream.cache_created_at)}
            </div>
          )}
          {[...stream.match_aliases, ...stream.match_patterns].length > 0 && (
            <div className="text-[10px] text-muted-foreground">
              {[...stream.match_aliases, ...stream.match_patterns].map((a, i) => (
                <div key={i} className="flex items-center gap-1">
                  <span className="font-mono text-foreground">{a.text}</span>
                  <span className="text-muted-foreground/60">→</span>
                  <span className="font-medium text-foreground truncate">{a.team}</span>
                </div>
              ))}
            </div>
          )}
          {stream.matched_event && (
            <div className="text-[10px] text-muted-foreground">
              Matched event:{" "}
              <span className="font-medium text-foreground">{stream.matched_event}</span>
              {stream.matched_league && <span className="uppercase"> ({stream.matched_league})</span>}
            </div>
          )}
          {stream.match_type && (
            <div className="text-[10px] text-muted-foreground">
              Type: <span className="font-medium text-foreground">{stream.match_type === "team" ? "Team" : "Event"}</span>
            </div>
          )}
          {stream.exception_keyword && (
            <div className="text-[10px] text-muted-foreground">
              Keyword: <span className="font-mono text-foreground">{stream.exception_keyword}</span>
            </div>
          )}
          {stream.user_corrected && (
            <div className="flex items-center gap-1.5">
              <Badge variant="info" className="text-[9px] px-1 py-0">pinned</Badge>
              <span className="text-[10px] text-muted-foreground">
                Corrected by you{stream.corrected_at ? ` ${formatRelativeTime(stream.corrected_at)}` : ""}
              </span>
            </div>
          )}
        </div>
      )}
    </div>
  )
}

function getSyncStatusBadge(status: string) {
  switch (status) {
    case "in_sync":
      return <Badge variant="success">In Sync</Badge>
    case "pending":
      return <Badge variant="secondary">Pending</Badge>
    case "created":
      return <Badge variant="info">Created</Badge>
    case "drifted":
      return <Badge variant="warning">Drifted</Badge>
    case "orphaned":
      return <Badge variant="destructive">Orphaned</Badge>
    case "error":
      return <Badge variant="destructive">Error</Badge>
    default:
      return <Badge variant="outline">{status}</Badge>
  }
}

interface ChannelRowProps {
  channel: ManagedChannel
  expanded: boolean
  selected: boolean
  streams: ChannelStreamEntry[] | undefined
  removedStreams: RemovedStreamEntry[] | undefined
  currentEvent: ChannelStreamsResponse["current_event"] | undefined
  loading: boolean
  isGenerating: boolean
  sportLabel: string
  leagueLabel: string
  groupTitle: string | undefined
  onToggleExpand: (id: number) => void
  onToggleSelect: (id: number) => void
  onDelete: (channel: ManagedChannel) => void
  onRemoveStream: (channel: ManagedChannel, stream: ChannelStreamEntry, isLast: boolean) => void
  onRestoreStream: (channel: ManagedChannel, stream: RemovedStreamEntry) => void
}

// Memoized so per-row state changes (expand, select) don't re-render the whole
// table. All callbacks passed in are identity-stable.
const ChannelRow = React.memo(function ChannelRow({
  channel,
  expanded,
  selected,
  streams,
  removedStreams,
  currentEvent,
  loading,
  isGenerating,
  sportLabel,
  leagueLabel,
  groupTitle,
  onToggleExpand,
  onToggleSelect,
  onDelete,
  onRemoveStream,
  onRestoreStream,
}: ChannelRowProps) {
  const { formatDateTime, formatRelativeTime, timezone } = useDateFormat()
  const isTeamChannel = channel.channel_type === "team"
  return (
    <>
      <TableRow className={expanded ? "border-b-0" : ""}>
        <TableCell className="px-1">
          <button
            onClick={() => onToggleExpand(channel.id)}
            className="flex items-center justify-center w-6 h-6 text-muted-foreground hover:text-foreground"
            aria-label={expanded ? "Collapse" : "Expand"}
          >
            {expanded
              ? <ChevronDown className="h-4 w-4" />
              : <ChevronRight className="h-4 w-4" />}
          </button>
        </TableCell>
        <TableCell>
          <Checkbox
            checked={selected}
            onCheckedChange={() => onToggleSelect(channel.id)}
            disabled={isTeamChannel}
          />
        </TableCell>
        <TableCell>
          <div className="flex items-center gap-2">
            {channel.logo_url && (
              <img
                src={channel.logo_url}
                alt=""
                className="h-6 w-6 object-contain"
              />
            )}
            <div>
              <div className="font-medium">{channel.channel_name}</div>
              <div className="text-xs text-muted-foreground">
                {channel.channel_number ? `#${channel.channel_number}` : ""}{" "}
                {channel.tvg_id}
              </div>
            </div>
          </div>
        </TableCell>
        <TableCell>
          <div className="max-w-xs">
            <div className="truncate text-sm" title={eventSummary(channel, leagueLabel).title}>
              {eventSummary(channel, leagueLabel).text}
            </div>
            <div className="truncate text-xs text-muted-foreground">
              {channel.event_date && (
                <>
                  {new Date(channel.event_date).toLocaleString("en-US", {
                    timeZone: timezone,
                    weekday: "short",
                    month: "short",
                    day: "numeric",
                    hour: "numeric",
                    minute: "2-digit",
                  })}
                  {" · "}
                </>
              )}
              <span className="font-mono" title={`${channel.event_provider} event id`}>
                {channel.event_provider}:{channel.event_id}
              </span>
            </div>
          </div>
        </TableCell>
        <TableCell className="text-sm truncate" title={groupTitle}>
          {sportLabel}
        </TableCell>
        <TableCell>
          <Badge variant="secondary" className="text-xs">{leagueLabel}</Badge>
        </TableCell>
        <TableCell>{getSyncStatusBadge(channel.sync_status)}</TableCell>
        <TableCell className="text-muted-foreground">
          {channel.scheduled_delete_at ? formatRelativeTime(channel.scheduled_delete_at) : "-"}
        </TableCell>
        <TableCell>
          <div className="flex items-center justify-end">
            {!isTeamChannel && (
              <Button
                variant="ghost"
                size="sm"
                onClick={() => onDelete(channel)}
                title="Delete"
              >
                <Trash2 className="h-4 w-4 text-destructive" />
              </Button>
            )}
          </div>
        </TableCell>
        <TableCell></TableCell>
      </TableRow>
      {expanded && (
        <TableRow className="hover:bg-transparent border-b border-border/40">
          <TableCell colSpan={10} className="p-0 pb-2">
            <div className="ml-4 border-l-2 border-border/50 pl-2 pr-4 pt-2">
              {loading ? (
                <div className="flex items-center gap-2 py-2 text-xs text-muted-foreground">
                  <LoaderCircle className="h-3 w-3 animate-spin" />
                  Loading streams…
                </div>
              ) : (
                <>
                  {isTeamChannel && currentEvent && (
                    <div className="mb-2 rounded bg-muted/50 px-2 py-1.5 text-xs">
                      <div className="font-semibold">
                        {currentEvent.is_attached
                          ? "Attached Event"
                          : "Next Event"}: {currentEvent.title ?? "Unknown"}
                      </div>
                      {currentEvent.sub_title && (
                        <div className="text-muted-foreground">{currentEvent.sub_title}</div>
                      )}
                      <div className="mt-1 flex flex-wrap gap-x-3 gap-y-0.5 text-muted-foreground">
                        {currentEvent.start && <span>Start: {formatDateTime(currentEvent.start)}</span>}
                        {currentEvent.stop && <span>Stop: {formatDateTime(currentEvent.stop)}</span>}
                        {currentEvent.attach_at && <span>Attach: {formatDateTime(currentEvent.attach_at)}</span>}
                        {currentEvent.detach_at && <span>Detach: {formatDateTime(currentEvent.detach_at)}</span>}
                      </div>
                    </div>
                  )}
                  {(streams ?? []).length === 0 ? (
                    <p className="text-xs text-muted-foreground py-1">
                      {isTeamChannel ? "No assigned streams." : "No active streams."}
                    </p>
                  ) : (
                    <>
                      {isTeamChannel && (
                        <p className="mb-1 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground/60">
                          Assigned streams
                        </p>
                      )}
                      <table className="w-full text-xs">
                <colgroup>
                  <col className="w-[24%]" />
                  <col className="w-[16%]" />
                  <col className="w-[14%]" />
                  <col className="w-[10%]" />
                  <col className="w-[8%]" />
                  <col className="w-[6%]" />
                  <col className="w-[18%]" />
                  <col className="w-[4%]" />
                </colgroup>
                <thead>
                  <tr>
                    <th className="text-left text-[10px] font-semibold uppercase tracking-wider text-muted-foreground/60 pb-1.5 pr-4">Stream</th>
                    <th className="text-left text-[10px] font-semibold uppercase tracking-wider text-muted-foreground/60 pb-1.5 pr-4">Group</th>
                    <th className="text-left text-[10px] font-semibold uppercase tracking-wider text-muted-foreground/60 pb-1.5 pr-4">Account</th>
                    <th className="text-left text-[10px] font-semibold uppercase tracking-wider text-muted-foreground/60 pb-1.5 pr-4">Method</th>
                    <th className="text-left text-[10px] font-semibold uppercase tracking-wider text-muted-foreground/60 pb-1.5 pr-4">
                      <span className="inline-flex items-center gap-1">
                        Feed
                        <RichTooltip
                          content="Which side of the matchup this stream's feed belongs to. “—” means unknown — either the stream carries no feed signal, or the sport has no home/away at all (racing, combat). Unknown is never assumed to be one side or the other, and it matches neither the Home nor the Away feed-side ordering rule."
                          side="top"
                        >
                          <Info className="h-3 w-3 text-muted-foreground/50 cursor-help shrink-0" />
                        </RichTooltip>
                      </span>
                    </th>
                    <th className="text-left text-[10px] font-semibold uppercase tracking-wider text-muted-foreground/60 pb-1.5 pr-2">Sort</th>
                    <th className="text-left text-[10px] font-semibold uppercase tracking-wider text-muted-foreground/60 pb-1.5">
                      <span className="inline-flex items-center gap-1">
                        Stats
                        <RichTooltip
                          content="External stream stats (resolution, bitrate, fps, etc.) populated by Dispatcharr's stream probe. Only present once Dispatcharr has probed the stream."
                          side="top"
                        >
                          <Info className="h-3 w-3 text-muted-foreground/50 cursor-help shrink-0" />
                        </RichTooltip>
                      </span>
                    </th>
                    <th className="pb-1.5"><span className="sr-only">Actions</span></th>
                  </tr>
                </thead>
                <tbody>
                  {(streams ?? []).map((stream) => (
                    <tr key={stream.dispatcharr_stream_id} className="border-t border-border/30">
                      <td className="py-1 pr-4 font-medium">
                        {stream.stream_name ?? `#${stream.dispatcharr_stream_id}`}
                        {stream.over_limit && (
                          <span
                            className="ml-2 rounded border border-border px-1 py-px text-[10px] font-normal text-muted-foreground"
                            title="Past the Maximum streams per channel setting, so it is not attached unless it is the stream held at #1 during a live event. It is attached when it ranks inside the limit."
                          >
                            over limit
                          </span>
                        )}
                      </td>
                      <td className="py-1 pr-4 text-muted-foreground">{stream.source_group ?? "—"}</td>
                      <td className="py-1 pr-4 text-muted-foreground">{stream.m3u_account_name ?? "—"}</td>
                      <td className="py-1 pr-4"><MethodCell stream={stream} /></td>
                      <td className="py-1 pr-4"><FeedSideCell side={stream.feed_side} /></td>
                      <td className="py-1 pr-4"><PriorityCell priority={stream.priority} expected={stream.expected_priority} rules={stream.matched_rules} sortingScope={stream.sorting_scope} generating={isGenerating} /></td>
                      <td className="py-1"><StreamStatsBadges stats={stream.stream_stats} /></td>
                      <td className="py-1 text-right">
                        <button
                          type="button"
                          onClick={() => onRemoveStream(channel, stream, (streams ?? []).length === 1)}
                          className="inline-flex h-5 w-5 items-center justify-center rounded text-muted-foreground hover:bg-destructive/10 hover:text-destructive"
                          title={isTeamChannel
                            ? "Remove this stream from this channel for this game"
                            : "Remove this stream from this channel"}
                          aria-label={`Remove ${stream.stream_name ?? `stream ${stream.dispatcharr_stream_id}`}`}
                        >
                          <X className="h-3.5 w-3.5" />
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
                      </table>
                    </>
                  )}
                  {(removedStreams ?? []).length > 0 && (
                    <div className="mt-2">
                      <p className="mb-1 inline-flex items-center gap-1 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground/60">
                        Removed by you
                        <RichTooltip
                          content={isTeamChannel
                            ? "Streams you removed from this channel for this game. Runs do not add them back. Undo restores one."
                            : "Streams you removed from this channel. Runs do not add them back while the channel exists. Undo restores one."}
                          side="top"
                        >
                          <Info className="h-3 w-3 text-muted-foreground/50 cursor-help shrink-0" />
                        </RichTooltip>
                      </p>
                      <ul className="text-xs">
                        {(removedStreams ?? []).map((stream) => (
                          <li
                            key={stream.dispatcharr_stream_id}
                            className="flex items-center gap-4 border-t border-border/30 py-1 text-muted-foreground/70"
                          >
                            <span className="min-w-0 flex-1 truncate">
                              {stream.stream_name ?? `#${stream.dispatcharr_stream_id}`}
                              <span className="ml-3 text-muted-foreground/50">
                                {[stream.source_group, stream.m3u_account_name].filter(Boolean).join(" · ")}
                              </span>
                            </span>
                            <Button
                              variant="ghost"
                              size="sm"
                              className="h-5 px-2 text-xs"
                              onClick={() => onRestoreStream(channel, stream)}
                            >
                              Undo
                            </Button>
                          </li>
                        ))}
                      </ul>
                    </div>
                  )}
                </>
              )}
            </div>
          </TableCell>
        </TableRow>
      )}
    </>
  )
})

export function ManagedChannelsTable() {
  const { formatDateTime } = useDateFormat()
  // Filter states
  const [nameFilter, setNameFilter] = useState<string>("")
  const [sportFilter, setSportFilter] = useState<string>("")
  const [leagueFilter, setLeagueFilter] = useState<string>("")
  const [statusFilter, setStatusFilter] = useState<string>("")

  // Expand states
  const [expandedChannels, setExpandedChannels] = useState<Set<number>>(new Set())
  const [channelStreams, setChannelStreams] = useState<Map<number, ChannelStreamEntry[]>>(new Map())
  const [channelRemovedStreams, setChannelRemovedStreams] = useState<Map<number, RemovedStreamEntry[]>>(new Map())
  const [channelCurrentEvents, setChannelCurrentEvents] = useState<Map<number, ChannelStreamsResponse["current_event"]>>(new Map())
  const [loadingStreams, setLoadingStreams] = useState<Set<number>>(new Set())

  const { isGenerating } = useGenerationProgress()

  // UI states
  const [deleteConfirm, setDeleteConfirm] = useState<ManagedChannel | null>(null)
  const [bulkDeleteConfirm, setBulkDeleteConfirm] = useState(false)
  const [orphansModalOpen, setOrphansModalOpen] = useState(false)
  const [resetModalOpen, setResetModalOpen] = useState(false)

  const queryClient = useQueryClient()

  const { data: groups } = useGroups()
  const { data: sportsData } = useSports()
  const sportsMap = sportsData?.sports ?? {}
  const { data: leaguesData } = useQuery({
    queryKey: ["leagues"],
    queryFn: () => getLeagues(),
    staleTime: 1000 * 60 * 60, // 1 hour
  })
  const {
    data: channelsData,
    isLoading,
    error,
    refetch,
  } = useManagedChannels(undefined, false)
  const { data: pendingData } = usePendingDeletions()

  // Fetch all channels including deleted for the Recently Deleted section.
  // No polling: mutations invalidate ["managedChannels"] so this refreshes on
  // deletions without a second full-table 30s poll.
  const { data: allChannelsData } = useManagedChannels(undefined, true, { poll: false })

  // Filter to get only deleted channels (last 50, sorted by deletion time)
  const deletedChannels = useMemo(() => {
    if (!allChannelsData?.channels) return []
    return allChannelsData.channels
      .filter((ch) => ch.deleted_at !== null)
      .sort((a, b) => {
        const dateA = new Date(a.deleted_at!).getTime()
        const dateB = new Date(b.deleted_at!).getTime()
        return dateB - dateA // Most recent first
      })
      .slice(0, 50)
  }, [allChannelsData])

  const deleteMutation = useDeleteManagedChannel()

  // Extract unique filter values from data
  const { sports, leagues, statuses } = useMemo(() => {
    const channels = channelsData?.channels ?? []
    const sportSet = new Set<string>()
    const leagueSet = new Set<string>()
    const statusSet = new Set<string>()
    for (const ch of channels) {
      if (ch.sport) sportSet.add(ch.sport)
      if (ch.league) leagueSet.add(ch.league)
      if (ch.sync_status) statusSet.add(ch.sync_status)
    }
    return {
      sports: Array.from(sportSet).sort(),
      leagues: Array.from(leagueSet).sort(),
      statuses: Array.from(statusSet).sort(),
    }
  }, [channelsData])

  // Group ID -> name lookup
  const groupLookup = useMemo(() => {
    const map = new Map<number, string>()
    for (const g of groups?.groups ?? []) {
      map.set(g.id, g.name)
    }
    return map
  }, [groups])

  // League slug -> display name lookup (uses {league} variable resolution: alias first, then name)
  const getLeagueDisplay = useMemo(() => {
    const map = new Map<string, string>()
    for (const league of leaguesData?.leagues ?? []) {
      // {league} variable uses league_alias if available, otherwise display_name (name field)
      map.set(league.slug, getLeagueDisplayName(league, true))
    }
    return (slug: string | null | undefined) => {
      if (!slug) return "-"
      return map.get(slug) ?? slug.toUpperCase()
    }
  }, [leaguesData])

  // Apply client-side filters
  const filteredChannels = useMemo(() => {
    let channels = channelsData?.channels ?? []
    if (nameFilter) {
      const searchLower = nameFilter.toLowerCase()
      channels = channels.filter((ch) =>
        ch.channel_name.toLowerCase().includes(searchLower)
      )
    }
    if (sportFilter) {
      channels = channels.filter((ch) => ch.sport === sportFilter)
    }
    if (leagueFilter) {
      channels = channels.filter((ch) => ch.league === leagueFilter)
    }
    if (statusFilter) {
      channels = channels.filter((ch) => ch.sync_status === statusFilter)
    }
    return channels
  }, [channelsData, nameFilter, sportFilter, leagueFilter, statusFilter])

  const teamChannels = filteredChannels.filter((channel) => channel.channel_type === "team")
  const eventChannels = filteredChannels.filter((channel) => channel.channel_type === "event")
  // Unfiltered: the section stays, with an empty-state line, when a filter
  // leaves no team rows (#1288) instead of disappearing.
  const hasTeamChannels = (channelsData?.channels ?? []).some(
    (channel) => channel.channel_type === "team"
  )

  const {
    selectedIds,
    toggle: toggleSelect,
    toggleAll: toggleSelectAll,
    isAllSelected,
    setSelectedIds,
  } = useRowSelection(eventChannels)

  // Mutation for bulk delete
  const bulkDeleteMutation = useMutation({
    mutationFn: async (ids: number[]) => {
      const results = await Promise.allSettled(
        ids.map((id) => deleteManagedChannel(id))
      )
      const succeeded = results.filter((r) => r.status === "fulfilled").length
      const failed = results.filter((r) => r.status === "rejected").length
      return { succeeded, failed }
    },
    onSuccess: (result) => {
      queryClient.invalidateQueries({ queryKey: ["managed-channels"] })
      refetch()
      toast.success(`Deleted ${result.succeeded} channel(s)${result.failed > 0 ? `, ${result.failed} failed` : ""}`)
      setSelectedIds(new Set())
      setBulkDeleteConfirm(false)
    },
    onError: () => {
      toast.error("Bulk delete failed")
    },
  })

  // Fetch (or refetch) the stream detail for one channel into local state.
  const fetchStreams = useCallback(async (channelId: number) => {
    setLoadingStreams((prev) => new Set(prev).add(channelId))
    try {
      const data = await getChannelStreams(channelId)
      setChannelStreams((prev) => new Map(prev).set(channelId, data.streams))
      setChannelRemovedStreams((prev) => new Map(prev).set(channelId, data.removed_streams ?? []))
      setChannelCurrentEvents((prev) => new Map(prev).set(channelId, data.current_event))
    } catch {
      setChannelStreams((prev) => new Map(prev).set(channelId, []))
    } finally {
      setLoadingStreams((prev) => { const s = new Set(prev); s.delete(channelId); return s })
    }
  }, [])

  // Refs so handleToggleExpand can stay identity-stable for the memo'd rows.
  // Latest-ref pattern, updated post-commit: only read from event handlers,
  // which always fire after the effect has run.
  const channelStreamsRef = useRef(channelStreams)
  const expandedRef = useRef(expandedChannels)
  useEffect(() => {
    channelStreamsRef.current = channelStreams
    expandedRef.current = expandedChannels
  }, [channelStreams, expandedChannels])

  const handleToggleExpand = useCallback((channelId: number) => {
    setExpandedChannels((prev) => {
      const next = new Set(prev)
      if (next.has(channelId)) {
        next.delete(channelId)
      } else {
        next.add(channelId)
      }
      return next
    })
    // Opening (wasn't expanded before) with no cached detail → fetch.
    if (!expandedRef.current.has(channelId) && !channelStreamsRef.current.has(channelId)) {
      fetchStreams(channelId)
    }
  }, [fetchStreams])

  // When a generation run finishes, stream priorities/membership may have
  // changed. Refresh the channels list and any expanded stream tables so the
  // priority spinners resolve to the new ordering.
  const wasGeneratingRef = useRef(isGenerating)
  useEffect(() => {
    if (wasGeneratingRef.current && !isGenerating) {
      queryClient.invalidateQueries({ queryKey: ["managedChannels"] })
      expandedRef.current.forEach((id) => { void fetchStreams(id) })
    }
    wasGeneratingRef.current = isGenerating
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [isGenerating])

  // Remove one stream from one channel (#1173). Identity-stable for the
  // memo'd rows: everything it reads arrives as an argument.
  const handleRemoveStream = useCallback(async (
    channel: ManagedChannel,
    stream: ChannelStreamEntry,
    isLast: boolean,
  ) => {
    const name = stream.stream_name ?? `stream ${stream.dispatcharr_stream_id}`
    const scope = channel.channel_type === "team"
      ? "Runs will not add it back to this channel for this game."
      : "Runs will not add it back to this channel."
    const last = isLast ? "\n\nThis leaves the channel with no streams." : ""
    if (!confirm(`Remove "${name}" from ${channel.channel_name}?\n\n${scope} Other channels are not affected.${last}`)) return
    try {
      await removeChannelStream(channel.id, stream.dispatcharr_stream_id)
      toast.success(`Removed ${name}`)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to remove stream")
    }
    void fetchStreams(channel.id)
  }, [fetchStreams])

  const handleRestoreStream = useCallback(async (
    channel: ManagedChannel,
    stream: RemovedStreamEntry,
  ) => {
    const name = stream.stream_name ?? `stream ${stream.dispatcharr_stream_id}`
    try {
      await restoreChannelStream(channel.id, stream.dispatcharr_stream_id)
      toast.success(`Restored ${name}`)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to restore stream")
    }
    void fetchStreams(channel.id)
  }, [fetchStreams])

  const handleDelete = async () => {
    if (!deleteConfirm || deleteConfirm.channel_type === "team") return
    try {
      const result = await deleteMutation.mutateAsync(deleteConfirm.id)
      if (result.success) {
        toast.success(result.message)
      } else {
        toast.error(result.message)
      }
      setDeleteConfirm(null)
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to delete channel")
    }
  }

  const handleBulkDelete = () => {
    bulkDeleteMutation.mutate(
      Array.from(selectedIds).filter((id) =>
        filteredChannels.some((channel) => channel.id === id && channel.channel_type === "event")
      )
    )
  }

  const renderChannelRows = (channels: ManagedChannel[]) => channels.map((channel) => (
    <ChannelRow
      key={channel.id}
      channel={channel}
      expanded={expandedChannels.has(channel.id)}
      selected={selectedIds.has(channel.id)}
      streams={channelStreams.get(channel.id)}
      removedStreams={channelRemovedStreams.get(channel.id)}
      currentEvent={channelCurrentEvents.get(channel.id)}
      loading={loadingStreams.has(channel.id)}
      isGenerating={isGenerating}
      sportLabel={channel.sport ? getSportDisplayName(channel.sport, sportsMap) : "-"}
      leagueLabel={getLeagueDisplay(channel.league)}
      groupTitle={channel.event_epg_group_id ? groupLookup.get(channel.event_epg_group_id) : undefined}
      onToggleExpand={handleToggleExpand}
      onToggleSelect={toggleSelect}
      onDelete={setDeleteConfirm}
      onRemoveStream={handleRemoveStream}
      onRestoreStream={handleRestoreStream}
    />
  ))

  const renderTableHeader = (isEventTable: boolean) => (
    <TableHeader>
      <TableRow>
        <TableHead className="w-8"></TableHead>
        <TableHead className="w-10">
          {isEventTable && <Checkbox checked={isAllSelected} onCheckedChange={toggleSelectAll} />}
        </TableHead>
        <TableHead className="w-[25%]">Channel</TableHead>
        <TableHead className="w-[25%]">Event</TableHead>
        <TableHead className="w-28">Sport</TableHead>
        <TableHead className="w-20">League</TableHead>
        <TableHead className="w-20">Status</TableHead>
        <TableHead className="w-24">Delete At</TableHead>
        <TableHead className="w-16 text-right">Actions</TableHead>
        <TableHead className="w-6"></TableHead>
      </TableRow>
    </TableHeader>
  )

  if (error) {
    return (
      <div className="space-y-2">
        <h1 className="text-xl font-bold">Managed Channels</h1>
        <Card className="border-destructive">
          <CardContent className="pt-6">
            <p className="text-destructive">Error loading channels: {error.message}</p>
            <Button className="mt-4" onClick={() => refetch()}>
              Retry
            </Button>
          </CardContent>
        </Card>
      </div>
    )
  }

  return (
    <div className="space-y-2">
      <CollapsibleSection
        title="Managed Channels"
        icon={<Tv className="h-5 w-5 text-muted-foreground" />}
        count={
          filteredChannels.length !== (channelsData?.channels.length ?? 0)
            ? `(${filteredChannels.length} of ${channelsData?.channels.length ?? 0})`
            : `(${channelsData?.channels.length ?? 0})`
        }
        persistKey="channels.active"
      >

      {/* Section actions — live inside the collapsible body so they only show
          when the section is expanded. */}
      <div className="flex justify-end gap-2 mb-3">
        <Button
          variant="outline"
          size="sm"
          onClick={() => setOrphansModalOpen(true)}
        >
          <Search className="h-4 w-4 mr-1" />
          Find Orphans
        </Button>
        <Button
          variant="destructive"
          size="sm"
          onClick={() => setResetModalOpen(true)}
        >
          <TriangleAlert className="h-4 w-4 mr-1" />
          Reset All
        </Button>
      </div>

      {/* Fixed Batch Operations Bar */}
      {selectedIds.size > 0 && (
        <StickyActionBar
          label={
            <>
                {selectedIds.size} channel{selectedIds.size > 1 ? "s" : ""} selected
            </>
          }
        >
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => setSelectedIds(new Set())}
                >
                  Clear Selection
                </Button>
                <Button
                  variant="destructive"
                  size="sm"
                  onClick={() => setBulkDeleteConfirm(true)}
                >
                  <Trash2 className="h-4 w-4 mr-1" />
                  Delete Selected
                </Button>
        </StickyActionBar>
      )}

      {/* Pending Deletions Info */}
      {pendingData && pendingData.count > 0 && (
        <Card className="bg-muted/50">
          <CardContent className="py-3">
            <div className="flex items-center gap-2">
              <Clock className="h-4 w-4 text-muted-foreground" />
              <span className="text-sm">
                <strong>{pendingData.count}</strong> channel{pendingData.count > 1 ? "s" : ""} pending deletion
                {pendingData.channels[0] && (
                  <span className="text-muted-foreground">
                    {" "}— Next: {pendingData.channels[0].channel_name}
                  </span>
                )}
              </span>
            </div>
          </CardContent>
        </Card>
      )}

      {/* Channels List */}
          {isLoading ? (
            <Spinner />
          ) : (channelsData?.channels.length ?? 0) === 0 ? (
            <div className="text-center py-8 text-muted-foreground">
              No managed channels found.
            </div>
          ) : (
            <div className="mt-3 space-y-4">
              {/* One filter bar for both lists (#1288): the filters always
                  narrowed team and event rows alike, but the controls sat in
                  the event table's header and read as event-only. */}
              <div className="flex flex-wrap items-end gap-3">
                <label className="flex flex-col gap-0.5 text-[0.65rem] text-muted-foreground">
                  Channel
                  <div className="relative w-48">
                    <Input type="text" placeholder="Filter..." value={nameFilter} onChange={(e) => setNameFilter(e.target.value)} className="h-[18px] text-[0.65rem] italic px-1 pr-4 rounded-sm" />
                    {nameFilter && <button type="button" aria-label="Clear channel filter" onClick={() => setNameFilter("")} className="absolute right-0.5 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"><X className="h-2.5 w-2.5" /></button>}
                  </div>
                </label>
                <label className="flex w-32 flex-col gap-0.5 text-[0.65rem] text-muted-foreground">
                  Sport
                  <FilterSelect value={sportFilter} onChange={setSportFilter} options={[{ value: "", label: "All" }, ...sports.map((s) => ({ value: s, label: getSportDisplayName(s, sportsMap) }))]} />
                </label>
                <label className="flex w-32 flex-col gap-0.5 text-[0.65rem] text-muted-foreground">
                  League
                  <FilterSelect value={leagueFilter} onChange={setLeagueFilter} options={[{ value: "", label: "All" }, ...leagues.map((l) => ({ value: l, label: l }))]} />
                </label>
                <label className="flex w-32 flex-col gap-0.5 text-[0.65rem] text-muted-foreground">
                  Status
                  <FilterSelect value={statusFilter} onChange={setStatusFilter} options={[{ value: "", label: "All" }, ...statuses.map((s) => ({ value: s, label: s }))]} />
                </label>
              </div>
              {hasTeamChannels && (
                <CollapsibleSection
                  title="Team Channels"
                  variant="subsection"
                  count={`(${teamChannels.length})`}
                  persistKey="channels.active.team"
                  defaultCollapsed={false}
                >
                  <Table>
                    {renderTableHeader(false)}
                    <TableBody>
                      {teamChannels.length === 0 ? (
                        <TableRow>
                          <TableCell colSpan={10} className="text-center py-8 text-muted-foreground">
                            No team channels match the current filters.
                          </TableCell>
                        </TableRow>
                      ) : renderChannelRows(teamChannels)}
                    </TableBody>
                  </Table>
                </CollapsibleSection>
              )}
              <CollapsibleSection
                title="Event Channels"
                variant="subsection"
                count={`(${eventChannels.length})`}
                persistKey="channels.active.event"
                defaultCollapsed={false}
              >
                <Table>
                  {renderTableHeader(true)}
                  <TableBody>
                    {eventChannels.length === 0 ? (
                      <TableRow>
                        <TableCell colSpan={10} className="text-center py-8 text-muted-foreground">
                          No event channels match the current filters.
                        </TableCell>
                      </TableRow>
                    ) : renderChannelRows(eventChannels)}
                  </TableBody>
                </Table>
              </CollapsibleSection>
            </div>
          )}

      </CollapsibleSection>

      {/* Recently Deleted */}
      {deletedChannels.length > 0 && (
        <CollapsibleSection
          title="Recently Deleted"
          icon={<Clock className="h-4 w-4 text-muted-foreground" />}
          count={`(${deletedChannels.length})`}
          persistKey="channels.deleted"
        >
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>Channel</TableHead>
                  <TableHead>Event</TableHead>
                  <TableHead>Sport</TableHead>
                  <TableHead>League</TableHead>
                  <TableHead>Deleted</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {deletedChannels.map((channel) => (
                  <TableRow key={channel.id} className="text-muted-foreground">
                    <TableCell>
                      <div className="flex items-center gap-2">
                        {channel.logo_url && (
                          <img
                            src={channel.logo_url}
                            alt=""
                            className="h-6 w-6 object-contain opacity-50"
                          />
                        )}
                        <div>
                          <div className="font-medium">{channel.channel_name}</div>
                          <div className="text-xs">{channel.tvg_id}</div>
                        </div>
                      </div>
                    </TableCell>
                    <TableCell>
                      <div
                        className="max-w-xs truncate text-sm"
                        title={eventSummary(channel, getLeagueDisplay(channel.league)).title}
                      >
                        {eventSummary(channel, getLeagueDisplay(channel.league)).text}
                      </div>
                    </TableCell>
                    <TableCell className="text-sm">
                      {channel.sport ? getSportDisplayName(channel.sport, sportsMap) : "-"}
                    </TableCell>
                    <TableCell>
                      <Badge variant="secondary" className="text-xs">{getLeagueDisplay(channel.league)}</Badge>
                    </TableCell>
                    <TableCell className="text-sm">
                      {channel.deleted_at ? formatDateTime(channel.deleted_at) : "-"}
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
        </CollapsibleSection>
      )}

      {/* Delete Confirmation */}
      <ConfirmDialog
        open={deleteConfirm !== null}
        onOpenChange={(open) => !open && setDeleteConfirm(null)}
        title="Delete Channel"
        description={`Are you sure you want to delete "${deleteConfirm?.channel_name}"? This will also remove it from Dispatcharr if configured.`}
        confirmLabel="Delete"
        isPending={deleteMutation.isPending}
        onConfirm={handleDelete}
      />

      {/* Bulk Delete Confirmation */}
      <ConfirmDialog
        open={bulkDeleteConfirm}
        onOpenChange={setBulkDeleteConfirm}
        title={`Delete ${selectedIds.size} Channels`}
        description={`Are you sure you want to delete ${selectedIds.size} channel${selectedIds.size > 1 ? "s" : ""}? This will also remove them from Dispatcharr if configured.`}
        confirmLabel="Delete All"
        isPending={bulkDeleteMutation.isPending}
        onConfirm={handleBulkDelete}
      />

      {/* Find Orphans Modal */}
      <OrphansDialog open={orphansModalOpen} onOpenChange={setOrphansModalOpen} />

      {/* Reset All Modal */}
      <ResetAllDialog
        open={resetModalOpen}
        onOpenChange={setResetModalOpen}
        onReset={() => {
          refetch()
          queryClient.invalidateQueries({ queryKey: ["reconciliation"] })
        }}
      />
    </div>
  )
}
