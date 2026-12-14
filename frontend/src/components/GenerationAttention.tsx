import { TriangleAlert } from "lucide-react"
import { Link } from "react-router"
import type { GenerationHealth, GenerationNotice } from "@/api/epg"
import { useDateFormat } from "@/hooks/useDateFormat"
import { useGenerationProgress } from "@/hooks/useGenerationProgress"

const noticeCopy = {
  source_missing: {
    title: "Source missing",
    effect: "Teamarr cannot find this source in Dispatcharr, so it cannot match streams from it.",
    action: "Review source binding",
  },
  guide_failed: {
    title: "Guide reads failed repeatedly",
    effect: "Guide-based matching can miss games even when stream names still match.",
    action: "Review source settings",
  },
  provider_failed: {
    title: "Sports data requests failed repeatedly",
    effect: "Schedules or game details from this provider can be incomplete.",
    action: "Review Generation History",
  },
}

export function GenerationAttention({
  health,
  notices = [],
}: {
  health?: GenerationHealth
  notices?: GenerationNotice[]
}) {
  const { formatDateTime } = useDateFormat()
  const { isGenerating } = useGenerationProgress()
  const overdue = health?.overdue && !isGenerating
  if (!overdue && notices.length === 0) return null

  const lastSuccess = (date: string | null | undefined) =>
    date ? formatDateTime(date) : "None recorded"
  const actionClass = "inline-block py-1.5 font-medium text-primary underline underline-offset-4"

  return (
    <section aria-labelledby="generation-attention-title" className="rounded-lg border border-amber-500/40 p-4">
      <h2 id="generation-attention-title" className="flex items-center gap-2 font-semibold">
        <TriangleAlert aria-hidden="true" className="h-4 w-4 text-amber-600" />
        Needs attention
      </h2>
      <ul className="mt-2 divide-y text-sm">
        {overdue && (
          <li className="py-2">
            <h3 className="font-medium">Missed scheduled runs</h3>
            <p className="text-muted-foreground">The guide and managed channels can be out of date.</p>
            <p className="text-muted-foreground">Last successful generation: {lastSuccess(health?.last_success?.finished_at)}</p>
            <Link className={actionClass} to="/settings?tab=general#schedule">Review schedule</Link>
          </li>
        )}
        {notices.map((notice) => {
          const { title, effect, action } = noticeCopy[notice.kind]
          const isProvider = notice.kind === "provider_failed"
          return (
            <li key={isProvider ? `provider:${notice.name}` : notice.source_id} className="py-2">
              <h3 className="font-medium">{title}: {isProvider ? notice.name.toUpperCase() : notice.name}</h3>
              <p className="text-muted-foreground">{effect}</p>
              <p className="text-muted-foreground">
                {notice.kind === "source_missing" ? "Last seen" : "Last successful read"}: {lastSuccess(notice.last_success_at)}
              </p>
              {notice.kind === "source_missing" && notice.removal_at && (
                <p className="text-muted-foreground">Eligible for automatic removal on {formatDateTime(notice.removal_at)}.</p>
              )}
              {isProvider ? (
                <a className={actionClass} href="#generation-history">{action}</a>
              ) : (
                <Link className={actionClass} to={`/sources/${notice.source_id}`}>{action}</Link>
              )}
            </li>
          )
        })}
      </ul>
    </section>
  )
}
