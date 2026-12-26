import type { ErrorBudgetServiceStatus, SloInfo, WarmingUpHold } from '@/api/client'
import { formatBudgetLeft, formatHours, formatWhen, measuredOver } from '@/lib/format'
import type { VerdictTone } from './Verdict'

/**
 * "Can I deploy?": one rule, from the Error Budget agent's zones, for its page and
 * its card on Home. The zone and each service's answer come from the API, which Ask
 * Agent answers with too; nothing here judges a budget. So do the services a budget
 * still warming up holds (`warming_up_holds`): the API gives a hold only where it is
 * the service's answer, and it ranks as red, by that budget.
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
  /** Every service judged is safe, and none is held. */
  allSafe: boolean
  /** The service that sets the answer. */
  worst: ErrorBudgetServiceStatus
  /** Its tightest SLO, when the SLO list has it; for a held service, the SLO whose budget holds it. */
  slo: SloInfo | undefined
  /** Whether `slo` is its service's tightest SLO, as the page's detail calls it. */
  sloIsTightest: boolean
  /** The zone of every other service judged or held, each once; a held one's is red, whatever its row's. */
  others: Zone[]
  /**
   * "76.3% of budget left", "17.7% of budget left (measured over 1.1 of 30 days)" while its SLO's history is
   * shorter than its window, then when it runs out. With several services safe, it names the tightest. For a
   * held service, its holding SLO's budget, then when the hold could end (`holdEnds`): nothing on when it runs out.
   */
  facts: string[]
}

/** A service the answer weighs, once: judged, held, or both. */
interface Weighed {
  budget: ErrorBudgetServiceStatus
  zone: Zone
  /** Its budget left as a percentage: a held one's holding SLO's. */
  left: number
  hold: WarmingUpHold | undefined
}

/**
 * Every service judged or held, once, worst first as `worstFirst` ranks them: a held one as red, by its
 * holding SLO's budget left, whatever zone its row has. One held with no row is weighed from its hold alone.
 */
function weigh(budgets: ErrorBudgetServiceStatus[], holds: WarmingUpHold[]): Weighed[] {
  const held = new Map(holds.map(h => [h.service, h]))
  const weighed: Weighed[] = budgets.map(b => {
    const hold = held.get(b.service)
    return hold
      ? { budget: b, zone: 'red' as const, left: hold.min_budget_remaining, hold }
      : { budget: b, zone: zoneOf(b), left: b.min_budget_remaining, hold: undefined }
  })
  for (const hold of holds) {
    if (budgets.some(b => b.service === hold.service)) continue
    const budget: ErrorBudgetServiceStatus = {
      service: hold.service,
      slo_count: 0,
      min_budget_remaining: hold.min_budget_remaining,
      avg_budget_remaining: hold.min_budget_remaining,
      max_burn_rate: null,
      zone: 'red',
      is_frozen: false,
      headline: hold.headline,
    }
    weighed.push({ budget, zone: 'red', left: hold.min_budget_remaining, hold })
  }
  return weighed.sort(
    (a, b) => ZONE_RANK[b.zone] - ZONE_RANK[a.zone] || a.left - b.left || a.budget.service.localeCompare(b.budget.service),
  )
}

/**
 * Every service judged or held, each once, worst first as the answer weighs them (`weigh`): the order the agent's
 * page lists them in, so the service the answer names is the first one under it.
 */
export function servicesWorstFirst(budgets: ErrorBudgetServiceStatus[], holds: WarmingUpHold[]): string[] {
  return weigh(budgets, holds).map(w => w.budget.service)
}

/** "about 1,200 more good requests": up to two figures from 10, exact and without "about" below, as Ask Agent counts them. */
function moreGoodRequests(n: number): string {
  if (n < 10) return `${n} more good request${n === 1 ? '' : 's'}`
  const step = 10 ** (String(n).length - 2)
  return `about ${(Math.ceil(n / step) * step).toLocaleString('en-GB')} more good requests`
}

/**
 * When a hold could end. Spent: that it is, when its alert cleared, and what brings the budget back above 0%, as
 * far as the API can say; just that it's spent while the alert fires. With budget left, only a firing alert holds it.
 */
function holdEnds(spent: boolean, hold: WarmingUpHold, now: Date): string[] {
  const { alert_cleared_at: cleared, requests_to_recover: requests, hours_to_recover: hours } = hold
  // A hold read while the budget was spent, beside an SLO read since: it was never the alert's
  if (!spent) return requests == null ? ['held until the alert clears'] : []
  // Whole hours up, as Ask Agent says them: never sooner than it takes
  const time = hours != null ? `, in about ${formatHours(hours < 1 ? hours : Math.ceil(hours))} at its rate so far` : ''
  return [
    'budget spent',
    ...(cleared ? [`alert cleared ${formatWhen(cleared, now)}`] : []),
    ...(requests != null ? [`back above 0% after ${moreGoodRequests(requests)}${time}`] : []),
  ]
}

/** A held service's answer: its holding SLO's budget, over the span it covers, and when the hold could end. */
function heldAnswer(worst: ErrorBudgetServiceStatus, hold: WarmingUpHold, slos: SloInfo[], others: Zone[], now: Date): DeployAnswer {
  const slo = slos.find(s => s.id === hold.slo_id)
  const remaining = slo?.budget_remaining ?? hold.min_budget_remaining / 100
  const over = slo ? measuredOver(slo.budget_covered_from, slo.window_days, now) : ''
  const spent = remaining <= 0 || slo?.budget_status_reason === 'budget_spent'
  // Its tightest SLO only while no other measured budget of the service has less left
  const sloIsTightest =
    !!slo &&
    !slos.some(
      s => s.service_name === slo.service_name && s.id !== slo.id && s.budget_status !== 'no_data' && s.budget_remaining != null && s.budget_remaining < remaining,
    )
  return {
    tone: 'bad',
    headline: hold.headline,
    allSafe: false,
    worst,
    slo,
    sloIsTightest,
    others,
    facts: [`${formatBudgetLeft(remaining)} of budget left${over}`, ...holdEnds(spent, hold, now)],
  }
}

/**
 * The answer, from services worst first (`worstFirst`) and those a budget still warming up holds (the API's
 * `warming_up_holds`); null when the agent has judged none and none is held, as while every budget warms
 * up with nothing wrong: no budget, no verdict.
 */
export function deployAnswer(
  budgets: ErrorBudgetServiceStatus[],
  slos: SloInfo[],
  now: Date = new Date(),
  holds: WarmingUpHold[] = [],
): DeployAnswer | null {
  const weighed = weigh(budgets, holds)
  const first = weighed[0]
  if (!first) return null
  const others = weighed.slice(1).map(w => w.zone)
  const worst = first.budget
  if (first.hold) return heldAnswer(worst, first.hold, slos, others, now)
  const allSafe = weighed.every(w => w.zone === 'green')
  const several = allSafe && weighed.length > 1
  const slo = tightest(slos, worst.service)
  // The same number as the service's budget cell: its tightest SLO's, formatted the same way, and over
  // that SLO's history when it covers less than its window, as the agent's messages say it
  const left = slo ? formatBudgetLeft(slo.budget_remaining) : formatBudgetLeft(worst.min_budget_remaining / 100)
  const over = slo ? measuredOver(slo.budget_covered_from, slo.window_days, now) : ''
  return {
    tone: TONE[first.zone],
    headline: several ? `Safe to deploy all ${weighed.length} services` : worst.headline,
    allSafe,
    worst,
    slo,
    sloIsTightest: !!slo,
    others,
    // "All 3 services" with one number: say whose it is, the one with the least left
    facts: [`${several ? `tightest is ${worst.service}: ` : ''}${left} of budget left${over}`, runsOut(slo)].filter((f): f is string => !!f),
  }
}

/** How many services warm up with no advice yet: those warming up that no budget holds. */
export function warmingWithoutAdvice(warming: string[], holds: WarmingUpHold[]): number {
  return warming.filter(s => !holds.some(h => h.service === s)).length
}
