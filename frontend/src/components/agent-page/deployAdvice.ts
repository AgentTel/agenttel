import type { ErrorBudgetServiceStatus, SloInfo } from '@/api/client'
import { formatBudgetLeft, formatHours, measuredOver } from '@/lib/format'
import type { VerdictTone } from './Verdict'

/**
 * "Can I deploy?": one rule, from the Error Budget agent's zones, for its page and
 * its card on Home. The zone and each service's answer come from the API, which Ask
 * Agent answers with too; nothing here judges a budget.
 */
export type Zone = ErrorBudgetServiceStatus['zone']

/** The agent's zone for a service, as the answer's tone. Its words are the API's `headline`. */
const TONE: Record<Zone, VerdictTone> = { green: 'ok', yellow: 'warn', orange: 'warn', red: 'bad' }

const ZONE_RANK: Record<Zone, number> = { green: 0, yellow: 1, orange: 2, red: 3 }

export function zoneOf(s: ErrorBudgetServiceStatus): Zone {
  return s.is_frozen ? 'red' : s.zone
}

/** Services the agent has judged, the one that needs care first: worst zone, then least budget left. */
export function worstFirst(budgets: ErrorBudgetServiceStatus[]): ErrorBudgetServiceStatus[] {
  return [...budgets].sort(
    (a, b) =>
      ZONE_RANK[zoneOf(b)] - ZONE_RANK[zoneOf(a)] ||
      a.min_budget_remaining - b.min_budget_remaining ||
      a.service.localeCompare(b.service),
  )
}

/** What sets a service's budget, as the agent counts it: measured, not warming up. */
function counts(slo: SloInfo) {
  return slo.budget_status !== 'no_data' && slo.budget_status !== 'warming_up' && !slo.budget_warming_up && slo.budget_remaining != null
}

/** A service's budget is its tightest SLO's: the one with the least left, of those that count. */
export function tightest(slos: SloInfo[], service: string) {
  return slos.filter(s => s.service_name === service && counts(s)).sort((a, b) => (a.budget_remaining ?? 1) - (b.budget_remaining ?? 1))[0]
}

/**
 * When the budget runs out, from the API's exhaustion hours, which are null unless a burn row
 * fires: "won't run out this window", "only runs out if this burn lasts", "runs out in about 10 h
 * at this burn", "budget spent".
 */
function runsOut(slo: SloInfo | undefined): string | null {
  if (!slo) return null
  if ((slo.budget_remaining ?? 1) <= 0 || slo.budget_status_reason === 'budget_spent') return 'budget spent'
  // Only while a burn row fires, which can be with nothing in the last hour: a job between its runs
  const hours = slo.budget_exhaustion_hours
  if (hours != null) return `runs out in about ${formatHours(hours)} at this burn`
  if (slo.burn_rate == null) return "isn't burning"
  // Over 1 without a burn row is a spike, which may not last
  return slo.burn_rate > 1 ? 'only runs out if this burn lasts' : "won't run out this window"
}

export interface DeployAnswer {
  tone: VerdictTone
  /** "Safe to deploy checkout", "Hold deploys to checkout", "Safe to deploy all 3 services". */
  headline: string
  /** Every service judged is safe. */
  allSafe: boolean
  /** The service that sets the answer. */
  worst: ErrorBudgetServiceStatus
  /** Its tightest SLO, when the SLO list has it. */
  slo: SloInfo | undefined
  /**
   * "76.3% of budget left", "17.7% of budget left (measured over 1.1 of 30 days)" while its SLO's history is
   * shorter than its window, then when it runs out. With several services safe, it names the tightest.
   */
  facts: string[]
}

/**
 * The answer, from services worst first (`worstFirst`); null when the agent has judged
 * none, as while every budget warms up: no budget, no verdict.
 */
export function deployAnswer(budgets: ErrorBudgetServiceStatus[], slos: SloInfo[], now: Date = new Date()): DeployAnswer | null {
  const worst = budgets[0]
  if (!worst) return null
  const zone = zoneOf(worst)
  const allSafe = budgets.every(b => zoneOf(b) === 'green')
  const several = allSafe && budgets.length > 1
  const slo = tightest(slos, worst.service)
  // The same number as the service's budget cell: its tightest SLO's, formatted the same way, and over
  // that SLO's history when it covers less than its window, as the agent's messages say it
  const left = slo ? formatBudgetLeft(slo.budget_remaining) : formatBudgetLeft(worst.min_budget_remaining / 100)
  const over = slo ? measuredOver(slo.budget_covered_from, slo.window_days, now) : ''
  return {
    tone: TONE[zone],
    headline: several ? `Safe to deploy all ${budgets.length} services` : worst.headline,
    allSafe,
    worst,
    slo,
    // "All 3 services" with one number: say whose it is, the one with the least left
    facts: [`${several ? `tightest is ${worst.service}: ` : ''}${left} of budget left${over}`, runsOut(slo)].filter((f): f is string => !!f),
  }
}
