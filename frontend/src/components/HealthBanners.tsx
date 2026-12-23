import { FlaskConical, PauseCircle, TriangleAlert } from "lucide-react"
import type { HealthResponse } from "@/api/client"

export function HealthBanners({ health }: { health?: HealthResponse }) {
  const schedulerOff = health?.runtime?.scheduler_enabled === false
  const dryRun = health?.runtime?.dry_run === true
  const espnForbidden = health?.espn_recent_403 === true
  const espnScoreboardsPaused = health?.espn_scoreboards_paused === true

  return (
    <>
      <div role="status">
        {(espnForbidden || espnScoreboardsPaused) && (
          <div className="border-b border-amber-400 bg-amber-100 text-amber-950">
            <div className="mx-auto flex max-w-[1440px] items-start gap-3 px-4 py-3 text-base">
              <TriangleAlert aria-hidden="true" className="mt-0.5 h-5 w-5 shrink-0" />
              <div>
                <p className="font-bold">ESPN data may be incomplete</p>
                <p>
                  {espnForbidden
                    ? "ESPN repeatedly refused requests. Teamarr backs off the affected ESPN server. Some games or guide listings may be missing."
                    : "ESPN could not load a competition scoreboard. Teamarr pauses requests for the affected competition; its guide listings may be incomplete."}
                </p>
              </div>
            </div>
          </div>
        )}
      </div>
      {(schedulerOff || dryRun) && (
        <div
          role="status"
          className="border-b border-amber-500/40 bg-amber-500/10 text-amber-900 dark:text-amber-200 text-xs"
        >
          <div className="max-w-[1440px] mx-auto px-4 py-1.5 flex flex-wrap items-center gap-x-4 gap-y-1">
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
      )}
    </>
  )
}
