import type { AgentInfo, SloInfo, TargetRecommendation } from '@/api/client'
import { useAgentInsights } from '@/hooks/useAgentInsights'
import { formatRelativeTime } from '@/lib/format'
import { sloKind } from './sloText'

/** How long a suggestion stays open unless the SLO agent's `recommendation_repeat_hours` says: its 7-day repeat window. */
export const SUGGESTION_OPEN_HOURS = 7 * 24

const HOUR = 3_600_000

/** The SLO agent's repeat window in hours, from its params as the insights route serves them; the default if it isn't a positive number. */
export function suggestionOpenHours(params: AgentInfo['config']['params']): number {
  const raw = params?.recommendation_repeat_hours
  const hours = typeof raw === 'number' || typeof raw === 'string' ? Number(raw) : Number.NaN
  return Number.isFinite(hours) && hours > 0 ? hours : SUGGESTION_OPEN_HOURS
}

/** Two targets as saved and as stored with a suggestion: equal but for float noise (0.999 and 0.9990000000000001). */
function sameTarget(stored: number | null | undefined, current: number): boolean {
  if (stored == null || !Number.isFinite(stored) || !Number.isFinite(current)) return false
  return Math.abs(stored - current) <= 1e-9 * Math.max(1, Math.abs(stored), Math.abs(current))
}

export type OpenSuggestion = TargetRecommendation & { title: string; body: string }

/**
 * The SLO agent's open suggestion for this SLO, or null. Only the newest it made for the SLO (the agent keeps
 * them oldest first), while it's under `openHours` old and was made against the target the SLO has now: an
 * availability SLO's target, or a latency SLO's threshold and objective. So a newer suggestion, the age limit
 * or any change of target ends it, even a change to the suggested value. One stored without the notice's
 * words has none to show.
 */
export function openSuggestion(
  recommendations: readonly TargetRecommendation[] | null | undefined,
  slo: Pick<SloInfo, 'id' | 'slo_type' | 'target' | 'objective'>,
  openHours: number,
  now: number = Date.now(),
): OpenSuggestion | null {
  const newest = [...(recommendations ?? [])].reverse().find(r => r?.slo_id === slo.id)
  if (!newest?.title || !newest.body) return null
  const made = Date.parse(newest.created_at)
  if (!Number.isFinite(made) || now - made >= openHours * HOUR) return null
  if (!sameTarget(newest.old_target, slo.target)) return null
  if (sloKind(slo) === 'latency' && !sameTarget(newest.old_objective, slo.objective)) return null
  return { ...newest, title: newest.title, body: newest.body }
}

/**
 * Under the SLO page's status: the SLO agent's open suggestion for it, in the words of the notice it sent, and
 * that it changes nothing by itself. Read-only, neutral grey: it's neither a state nor an action. Nothing at all
 * while none is open.
 */
export function SuggestionNote({ slo }: { slo: SloInfo }) {
  // A new suggestion and Modify target refresh it at once (the event stream, the dialog): this is the fallback
  const { data } = useAgentInsights('slo-agent', { refetchInterval: 5 * 60_000 })
  const open = openSuggestion(data?.recommendations, slo, suggestionOpenHours(data?.agent?.config?.params))
  if (!open) return null
  return (
    <div role="note" className="rounded-lg border border-line bg-surface-2 px-[11px] py-[9px]">
      <p className="text-[12px] text-text-3">
        {/* The bell's words for when, so the note and the notice read alike */}
        SLO agent · <time dateTime={open.created_at}>{formatRelativeTime(open.created_at)}</time>
      </p>
      <p className="mt-0.5 break-words text-[13px] font-semibold text-text">{open.title}</p>
      <p className="mt-0.5 break-words text-[12.5px] text-text-2">{open.body}</p>
      <p className="mt-[5px] text-[12px] text-text-3">Nothing changes until you use Modify target.</p>
    </div>
  )
}
