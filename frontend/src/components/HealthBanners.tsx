import { FlaskConical, PauseCircle, TriangleAlert } from "lucide-react"
import type { HealthResponse } from "@/api/client"

export function HealthBanners({ health }: { health?: HealthResponse }) {
  const schedulerOff = health?.runtime?.scheduler_enabled === false
  const dryRun = health?.runtime?.dry_run === true
  const espnForbidden = health?.espn_recent_403 === true
  if (!schedulerOff && !dryRun && !espnForbidden) return null

  return (
    <div
      role="status"
      className="border-b border-amber-500/40 bg-amber-500/10 text-amber-900 dark:text-amber-200 text-xs"
    >
      <div className="max-w-[1440px] mx-auto px-4 py-1.5 flex flex-wrap items-center gap-x-4 gap-y-1">
        {espnForbidden && (
          <span className="inline-flex items-center gap-1.5 font-medium">
            <TriangleAlert aria-hidden="true" className="h-3.5 w-3.5 shrink-0" />
            ESPN refused a request (HTTP 403). ESPN schedules and guide data can be incomplete.
          </span>
        )}
        {dryRun && (
          <span className="inline-flex items-center gap-1.5 font-medium">
            <FlaskConical className="h-3.5 w-3.5" />
            DRY RUN — outbound writes (Dispatcharr channels, media-server refreshes) are logged,
            not executed
          </span>
        )}
        {schedulerOff && (
          <span className="inline-flex items-center gap-1.5 font-medium">
            <PauseCircle className="h-3.5 w-3.5" />
            SCHEDULER OFF — nothing runs on a timer; manual generation still works
          </span>
        )}
      </div>
    </div>
  )
}
