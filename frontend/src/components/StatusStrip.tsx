import { useState } from "react"
import { toast } from "sonner"
import { CircleCheckBig, CircleX, TriangleAlert, Clock, Tv, Target, Copy, Check, LoaderCircle } from "lucide-react"
import { useDispatcharrStatus } from "@/hooks/useSettings"
import { useMatchRate, matchRateColor } from "@/hooks/useMatchRate"
import { useDateFormat } from "@/hooks/useDateFormat"
import { useGenerationProgress } from "@/hooks/useGenerationProgress"
import { getTeamXmltvUrl } from "@/api/epg"
import type { GenerationHealth, MediaServerHealth, ProcessingRun } from "@/api/epg"

// While a run is active the strip's values are mid-recompute — this spinner
// renders in their place until the run finishes and the fresh numbers land.
const Spinner = () => <LoaderCircle className="h-3.5 w-3.5 animate-spin text-muted-foreground" />

function formatDuration(ms: number | null | undefined): string | null {
  if (!ms) return null
  const seconds = Math.round(ms / 1000)
  if (seconds < 60) return `${seconds}s`
  const mins = Math.floor(seconds / 60)
  const secs = seconds % 60
  return secs > 0 ? `${mins}m ${secs}s` : `${mins}m`
}

/**
 * Read-only health strip for the Dashboard (epic 7rfd). Answers "is my system
 * healthy?" at a glance: Dispatcharr connection, generation outcome and schedule,
 * managed channel count, and a copy button for the XMLTV URL.
 */
export function StatusStrip({
  lastRun,
  generation,
  mediaServers,
}: {
  lastRun?: ProcessingRun
  generation?: GenerationHealth
  mediaServers?: MediaServerHealth[]
}) {
  const dispatcharr = useDispatcharrStatus()
  const matchRate = useMatchRate()
  const { formatDateTime, formatDateTimeWithRelative } = useDateFormat()
  const { isGenerating: generationActive } = useGenerationProgress()
  const isGenerating = generationActive || generation?.in_progress
  const [copied, setCopied] = useState(false)

  const epgUrl = `${window.location.origin}${getTeamXmltvUrl()}`

  const handleCopy = async () => {
    try {
      if (navigator.clipboard && window.isSecureContext) {
        await navigator.clipboard.writeText(epgUrl)
      } else {
        const ta = document.createElement("textarea")
        ta.value = epgUrl
        ta.style.position = "fixed"
        ta.style.opacity = "0"
        document.body.appendChild(ta)
        ta.focus()
        ta.select()
        document.execCommand("copy")
        document.body.removeChild(ta)
      }
      setCopied(true)
      setTimeout(() => setCopied(false), 2000)
      toast.success("EPG URL copied")
    } catch {
      toast.error("Failed to copy URL")
    }
  }

  // --- Dispatcharr connection chip ---
  const d = dispatcharr.data
  let dDot = "bg-muted-foreground/40"
  let dLabel = "Not configured"
  let dTitle: string | undefined
  if (d?.connected) {
    dDot = "bg-green-500"
    dLabel = "Connected"
  } else if (d?.configured && d?.error) {
    dDot = "bg-red-500"
    dLabel = "Error"
    dTitle = d.error
  } else if (d?.configured) {
    dDot = "bg-amber-500"
    dLabel = "Disconnected"
  }

  const success = generation?.last_success
  const attempt = generation?.unresolved_attempt
  const freshness = generation?.last_success_freshness
  const genDuration = formatDuration(success?.duration_ms)
  const SuccessIcon = freshness && freshness !== "fresh" ? TriangleAlert : CircleCheckBig
  const successTone =
    freshness === "very_stale" ? "text-red-500" : freshness === "stale" ? "text-amber-500" : "text-green-600"
  const overdue = generation?.overdue && !isGenerating
  let scheduleLabel = formatDateTime(generation?.next_run_at ?? null)
  if (generation?.schedule === "manual") scheduleLabel = "Manual only"
  if (generation?.schedule === "unavailable") scheduleLabel = "Schedule unavailable"

  // --- Media servers chip (#649): only when a server has failed on
  // consecutive runs — a single miss is noise, three hours of misses is not.
  const failingServers = (mediaServers ?? []).filter((s) => s.failing)
  const mediaTitle = failingServers
    .map((s) => `${s.server} (${s.kind}): ${s.consecutive_failures} failed runs${s.last_error ? ` — ${s.last_error}` : ""}`)
    .join("\n")

  const liveChannels = lastRun?.channels?.active

  return (
    <div className="flex flex-wrap items-center gap-x-5 gap-y-2 rounded-lg border bg-muted/30 px-4 py-2.5 text-sm">
      {/* Dispatcharr */}
      <div className="flex items-center gap-2" title={dTitle}>
        <span className={`inline-block h-2 w-2 rounded-full ${dDot}`} />
        <span className="text-muted-foreground">Dispatcharr</span>
        <span className="font-medium">{dLabel}</span>
      </div>

      <span className="hidden h-4 w-px bg-border sm:inline-block" />

      <div className="flex items-center gap-2">
        {success ? (
          <SuccessIcon className={`h-4 w-4 ${successTone}`} />
        ) : (
          <Clock className="h-4 w-4 text-muted-foreground" />
        )}
        <span className="text-muted-foreground">Last successful generation</span>
        <span className="font-medium">
          {success ? formatDateTimeWithRelative(success.finished_at) : generation ? "None recorded" : "—"}
        </span>
        {genDuration && (
          <span className="text-xs text-muted-foreground">({genDuration})</span>
        )}
      </div>

      {attempt && (
        <div className="flex items-center gap-2">
          <CircleX className="h-4 w-4 text-red-500" />
          <span className="text-muted-foreground">Last attempt</span>
          <span className="font-medium capitalize">{attempt.status}</span>
          <span>{formatDateTimeWithRelative(attempt.finished_at)}</span>
        </div>
      )}

      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        {overdue ? (
          <TriangleAlert className="h-4 w-4 text-amber-500" />
        ) : (
          <Clock className="h-4 w-4 text-muted-foreground" />
        )}
        <span className="text-muted-foreground">Next scheduled run</span>
        <span className="font-medium">{scheduleLabel}</span>
        {overdue && <span className="font-medium text-amber-600">Missed scheduled runs</span>}
      </div>

      {isGenerating && (
        <div className="flex items-center gap-2">
          <Spinner />
          <span className="font-medium text-muted-foreground">Generating…</span>
        </div>
      )}

      <span className="hidden h-4 w-px bg-border sm:inline-block" />

      {/* Live channels */}
      <div className="flex items-center gap-2">
        <Tv className="h-4 w-4 text-muted-foreground" />
        {isGenerating ? <Spinner /> : <span className="font-medium">{liveChannels ?? "—"}</span>}
        <span className="text-muted-foreground">managed channels</span>
      </div>

      {(matchRate.hasData || isGenerating) && (
        <>
          <span className="hidden h-4 w-px bg-border sm:inline-block" />
          <div className="flex items-center gap-2">
            <Target className={`h-4 w-4 ${isGenerating ? "text-muted-foreground" : matchRateColor(matchRate.rate)}`} />
            {isGenerating ? (
              <Spinner />
            ) : (
              <span className={`font-medium ${matchRateColor(matchRate.rate)}`}>{matchRate.rate}%</span>
            )}
            <span className="text-muted-foreground">matched</span>
          </div>
        </>
      )}

      {failingServers.length > 0 && (
        <>
          <span className="hidden h-4 w-px bg-border sm:inline-block" />
          <div className="flex items-center gap-2" title={mediaTitle}>
            <TriangleAlert className="h-4 w-4 text-red-500" />
            <span className="text-muted-foreground">Media servers</span>
            <span className="font-medium text-red-500">
              {failingServers.length} not refreshing
            </span>
          </div>
        </>
      )}

      {/* XMLTV URL + copy — pushed to the right */}
      <div className="ml-auto flex min-w-0 items-center gap-2">
        <span className="shrink-0 text-muted-foreground">EPG URL</span>
        <code
          className="min-w-0 max-w-[22rem] truncate rounded bg-background px-2 py-1 font-mono text-xs text-muted-foreground"
          title={epgUrl}
        >
          {epgUrl}
        </code>
        <button
          onClick={handleCopy}
          title="Copy EPG URL"
          className="inline-flex shrink-0 items-center gap-1 rounded-md border bg-background px-2 py-1 text-xs font-medium text-muted-foreground transition-colors hover:bg-muted hover:text-foreground"
        >
          {copied ? (
            <Check className="h-3.5 w-3.5 text-green-600" />
          ) : (
            <Copy className="h-3.5 w-3.5" />
          )}
          {copied ? "Copied" : "Copy"}
        </button>
      </div>
    </div>
  )
}
