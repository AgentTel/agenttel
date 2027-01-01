import type { ServiceInfo, SloInfo } from '@/api/client'
import { formatBudgetLeft, formatHours, formatMs, formatPercent, formatRequests, formatWhen } from '@/lib/format'
import { STATUS_LABEL, STATUS_RANK } from '@/ui'
import { statusOf } from '../slo/sloColumns'
import { needsOperation, sloTitle, stoppedServing, tooFewRequests } from '../slo/sloText'

/**
 * The words on the service page: one sentence that answers "is it OK, and if
 * not, where", from the service summary and its SLOs as the API serves them.
 */

/** The health scorer's parts, in the order the breakdown lists them. */
export const HEALTH_PARTS: { key: string; label: string }[] = [
  { key: 'error_rate', label: 'Error rate' },
  { key: 'latency', label: 'Latency' },
  { key: 'throughput', label: 'Throughput' },
  { key: 'slo_compliance', label: 'SLOs' },
  { key: 'dependency_health', label: 'Dependencies' },
]

export function healthBreakdown(components: ServiceInfo['health_components']): { label: string; weight: number; score: number }[] {
  if (!components) return []
  const known = HEALTH_PARTS.filter(p => components[p.key]).map(p => ({ label: p.label, ...components[p.key]! }))
  const other = Object.entries(components)
    .filter(([key]) => !HEALTH_PARTS.some(p => p.key === key))
    .map(([key, v]) => ({ label: key.replace(/_/g, ' '), ...v }))
  return [...known, ...other]
}

/** The SLO that sets the service's status: the worst, then the one with the least budget left. */
export function worstSlo(slos: SloInfo[]): SloInfo | null {
  let worst: SloInfo | null = null
  for (const slo of slos) {
    if (!worst) worst = slo
    else {
      const d = STATUS_RANK[statusOf(slo)] - STATUS_RANK[statusOf(worst)]
      if (d > 0 || (d === 0 && (slo.budget_remaining ?? 1) < (worst.budget_remaining ?? 1))) worst = slo
    }
  }
  return worst
}

/** "the last 1 hour" from the top bar's label, for a sentence. */
export function windowPhrase(rangeLabel: string): string {
  return rangeLabel.startsWith('Last') ? `the ${rangeLabel.replace(/^Last/, 'last')}` : rangeLabel
}

/** How many SLOs the service has, from its summary: served even while the SLO list loads. */
export function sloCount(service: Pick<ServiceInfo, 'slo_counts'>): number {
  return Object.values(service.slo_counts ?? {}).reduce<number>((n, c) => n + (c ?? 0), 0)
}

/**
 * The sentence under a service's status. `slos` is null while the SLO list loads or
 * after it failed: the sentence then rests on the summary's own counts, never on an
 * empty list (which would read "No SLO yet" beside a Breached pill).
 */
export function serviceVerdict(
  service: ServiceInfo,
  slos: SloInfo[] | null,
  pendingProposals: number | null,
  rangeLabel: string,
  now: Date = new Date(),
): string {
  const window = windowPhrase(rangeLabel)
  const status = service.status ?? 'no_data'
  // Its traffic over the range, as a sentence; unknown, never "—", while the telemetry store can't answer (no rate)
  const traffic = service.requests_per_second == null
    ? `The telemetry store isn't answering, so its traffic over ${window} is unknown.`
    : `Over ${window} it served ${formatRequests(service.requests_per_second, service.requests)} with ${formatPercent(service.error_rate)} errors and a p99 of ${formatMs(service.p99_ms)}.`

  const count = slos ? slos.length : sloCount(service)

  if (service.requests_per_second === 0) {
    const last = service.last_seen ? ` Its last span arrived ${formatWhen(service.last_seen, now)}.` : ''
    const idle = count ? ' Its SLOs measure nothing while it is idle, so they can\'t alert.' : ''
    return `No requests in ${window}.${last}${idle}`
  }
  if (status === 'no_slo' || count === 0) {
    const proposals = pendingProposals
      ? ` The SLO agent has ${pendingProposals} ${pendingProposals === 1 ? 'proposal' : 'proposals'} for it waiting in Decisions.`
      : ''
    return `No SLO yet, so nothing here can be at risk. ${traffic}${proposals}`
  }
  if (!slos) {
    const counts = service.slo_counts ?? {}
    const parts = (['breached', 'at_risk', 'stale', 'warming_up', 'healthy', 'no_data'] as const)
      .filter(k => counts[k])
      .map(k => `${counts[k]} ${STATUS_LABEL[k].toLowerCase()}`)
    return `Its ${count === 1 ? 'SLO' : `${count} SLOs`}: ${parts.join(' · ')}. ${traffic}`
  }

  const worst = worstSlo(slos)!
  const title = sloTitle(worst)
  switch (statusOf(worst)) {
    case 'breached':
      return `${title} is breached: its error budget for the ${worst.window_days}-day window is spent.`
    case 'at_risk': {
      // While warming up, or by too few requests to act on, a spent budget reads At risk, not Breached
      if (worst.budget_remaining != null && worst.budget_remaining <= 0) {
        const quiet = worst.budget_status_reason === 'low_traffic' ? ', but by too few requests to act on' : ''
        return `${title} is at risk: its budget is spent${quiet}.`
      }
      const runsOut = worst.budget_exhaustion_hours != null ? `, and at this rate it runs out in ${formatHours(worst.budget_exhaustion_hours)}` : ''
      return `${title} is at risk: ${formatBudgetLeft(worst.budget_remaining)} of its budget is left${runsOut}.`
    }
    case 'stale':
      return `${title} couldn't be measured lately, so its figures are older ones and may not hold now. ${traffic}`
    case 'warming_up':
      return `${service.name}'s SLOs are warming up: they are measured, but raise no budget warnings until they have 24 hours of history. ${traffic}`
    case 'healthy':
      if (slos.length === 1) {
        return `Its one SLO is on target: ${title} has ${formatBudgetLeft(worst.budget_remaining)} of its budget left.`
      }
      {
        const onTarget = slos.filter(s => statusOf(s) === 'healthy').length
        const quiet = slos.filter(s => statusOf(s) !== 'healthy')
        if (!quiet.length) return `All ${slos.length} of its SLOs are on target. ${traffic}`
        return `${onTarget} of its ${slos.length} SLOs ${onTarget === 1 ? 'is' : 'are'} on target; ${noRequests(quiet)}. ${traffic}`
      }
    case 'no_data':
      if (needsOperation(worst)) return `${title} needs an operation, so it isn't measured. ${traffic}`
      if (anyStoppedServing(slos)) return `Its SLOs are on operations that served no requests in their windows, so they can't alert. ${traffic}`
      return anyTooFew(slos)
        ? `Its SLOs saw too few requests in their windows to measure, so they can't alert. ${traffic}`
        : `Its SLOs saw no requests in their windows, so they can't alert. ${traffic}`
  }
}

/** An operation among them stopped serving: its outgoing calls go on, and this page's traffic counts them. */
function anyStoppedServing(slos: SloInfo[]): boolean {
  return slos.some(s => stoppedServing(s.budget_status_reason))
}

/** One among them had requests, but too few to measure. */
function anyTooFew(slos: SloInfo[]): boolean {
  return slos.some(s => tooFewRequests(s.budget_status_reason))
}

/** "1 saw no requests in its window": the words for SLOs that measured nothing, nothing served or not; "saw too
 * few requests" when one among them had some, but too few to measure. */
function sawNone(n: number, tooFew = false): string {
  const windows = n === 1 ? 'its window' : 'their windows'
  return tooFew ? `${n} saw too few requests in ${windows} to measure` : `${n} saw no requests in ${windows}`
}

/**
 * "1 is on an operation that served no requests in its window" when an operation among them stopped
 * serving, as the SLO list says of it; that's also true of one nothing called. Else "1 saw no requests".
 * A whole-service latency SLO, which needs an operation and isn't measured, is on no operation: it
 * keeps "saw no requests", after the others.
 */
function noRequests(slos: SloInfo[]): string {
  const onOperations = slos.filter(s => !needsOperation(s))
  if (!anyStoppedServing(onOperations)) return sawNone(slos.length, anyTooFew(slos))
  const one = onOperations.length === 1
  const served = `${onOperations.length} ${one ? 'is on an operation' : 'are on operations'} that served no requests in ${one ? 'its window' : 'their windows'}`
  const unmeasured = slos.length - onOperations.length
  return unmeasured ? `${served}; ${sawNone(unmeasured)}` : served
}
