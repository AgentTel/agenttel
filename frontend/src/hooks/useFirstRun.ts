import { useEffect, useState } from 'react'
import type { SloInfo, TelemetryVerification } from '../api/client'
import { useSlos } from './useSlos'
import { useTelemetryVerification } from './useOnboarding'

/**
 * Where a new install is (mock 1), from what the server sees:
 *
 *   waiting ──first span──▶ arriving ──proposals──▶ proposed ──first SLO──▶ warming ──a measured budget──▶ done
 *
 * Home shows the setup checklist until `done`, then its tabs. Setup never goes
 * backwards: see `useFirstRun`.
 */
export type SetupStage = 'waiting' | 'arriving' | 'proposed' | 'warming' | 'done'

const ORDER: SetupStage[] = ['waiting', 'arriving', 'proposed', 'warming', 'done']

/** A budget that's been measured and is past its first 24 h: this install has finished setting up. */
export function hasSettledBudget(slos: SloInfo[]): boolean {
  return slos.some(s => !!s.budget_computed_at && !s.budget_warming_up)
}

/**
 * Proposals waiting: the server's count, else the queue's list. Null when neither
 * could be read: "couldn't load", never none.
 */
export function waitingProposals(v: TelemetryVerification, pending: unknown[] | undefined): number | null {
  return v.pending_proposals ?? pending?.length ?? null
}

/** The server couldn't read the SLO tables, so it can't say whether anything is proposed. */
export function proposalsUnknown(v: TelemetryVerification): boolean {
  return v.checklist.slos_proposed == null
}

export function setupStage(v: TelemetryVerification, slos: SloInfo[]): SetupStage {
  // Done for good: a new SLO warming up later doesn't put an install back into setup
  if (hasSettledBudget(slos)) return 'done'
  // SLOs, none settled: warming up, or not measured yet (the checklist says which)
  if (slos.length > 0) return 'warming'
  if (!v.first_span_at) return 'waiting'
  // A null (a failed read) is no answer: it never moves the stage, and the checklist says so
  if (v.checklist.slos_proposed || (v.pending_proposals ?? 0) > 0) return 'proposed'
  return 'arriving'
}

/** The later of two stages. */
export function furthest(a: SetupStage, b: SetupStage): SetupStage {
  return ORDER.indexOf(a) >= ORDER.indexOf(b) ? a : b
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
 * answers are in.
 *
 * The stage only moves forward while Home is open: an answer that looks earlier
 * (`first_span_at: null` after the services were cleared, say) never takes a set-up
 * install back to "waiting", or makes a first-app key.
 *
 * Polls every 5 seconds until the first span, then every 30.
 */
export function useFirstRun() {
  const slos = useSlos({ refetchInterval: 30_000 })
  const [waiting, setWaiting] = useState(true)
  const verify = useTelemetryVerification(true, waiting ? 5_000 : 30_000)
  const v = verify.data
  const [seen, setSeen] = useState<SetupStage | null>(null)
  const derived = v && slos.data ? setupStage(v, slos.data) : null
  const stage = derived && seen ? furthest(derived, seen) : derived
  useEffect(() => {
    if (stage && stage !== seen) setSeen(stage)
    setWaiting(stage === null || stage === 'waiting')
  }, [stage, seen])
  return {
    verify,
    slos,
    stage,
    warmingUntil: warmingUntil(v, slos.data ?? []),
  }
}
