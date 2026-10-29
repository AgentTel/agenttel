import { useEffect, useState } from 'react'
import type { SloInfo, TelemetryVerification } from '../api/client'
import { useSlos } from './useSlos'
import { useTelemetryVerification } from './useOnboarding'

/**
 * Where a new install is (mock 1), from what the server sees:
 *
 *   waiting ──first span──▶ arriving ──proposals──▶ proposed ──first SLO──▶ warming ──24 h of data──▶ done
 *
 * Home shows the setup checklist until `done`, then its tabs.
 */
export type SetupStage = 'waiting' | 'arriving' | 'proposed' | 'warming' | 'done'

export function setupStage(v: TelemetryVerification, slos: SloInfo[]): SetupStage {
  if (!v.first_span_at) return 'waiting'
  if (slos.length > 0) {
    // A budget not measured yet is still on its way to its first 24 h
    if (slos.some(s => s.budget_warming_up) || slos.every(s => !s.budget_computed_at)) return 'warming'
    return 'done'
  }
  if (v.checklist.slos_proposed || (v.pending_proposals ?? 0) > 0) return 'proposed'
  return 'arriving'
}

/** When the last warming-up budget gets its 24 h, from the SLO list (or the checklist's own answer). */
export function warmingUntil(v: TelemetryVerification | undefined, slos: SloInfo[]): string | null {
  const ends = slos.flatMap(s => (s.budget_warming_up && s.budget_warming_up_until ? [s.budget_warming_up_until] : []))
  if (v?.budgets_warming_until) ends.push(v.budgets_warming_until)
  if (!ends.length) return null
  return ends.reduce((a, b) => (Date.parse(a) >= Date.parse(b) ? a : b))
}

/**
 * The checklist's data and the stage it puts Home in; `stage` is null until both
 * answers are in. Polls every 5 seconds while setting up, every 30 once done.
 */
export function useFirstRun() {
  const slos = useSlos({ refetchInterval: 30_000 })
  // The stage of the last answer sets the pace of the next poll
  const [settled, setSettled] = useState(false)
  const verify = useTelemetryVerification(true, settled ? 30_000 : 5_000)
  const v = verify.data
  const stage = v && slos.data ? setupStage(v, slos.data) : null
  useEffect(() => setSettled(stage === 'done'), [stage])
  return {
    verify,
    slos,
    stage,
    warmingUntil: warmingUntil(v, slos.data ?? []),
  }
}
