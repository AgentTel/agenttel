import type { BurnWindow, FiringBurnAlert, SloBudgetHistory, SloBudgetInfo, SloInfo, SloStatusCode, SloStatusReason } from '@/api/client'
import { formatBurn, formatCountOf, formatHours, formatObjective, formatSince, formatSli, formatSloTarget, formatThreshold, formatWhen } from '@/lib/format'

/**
 * The words on the SLO list and the SLO page. Status comes from the API;
 * these only name it and say why, so two screens can't disagree.
 */

export type SloKind = 'availability' | 'latency'

/** Why a latency SLO's slow count isn't exact: it reads beside "Under 300 ms" and "Over 300 ms". */
export const LATENCY_PRECISION =
  'Requests within about 2% of the threshold can count as under it, because latency is stored in histogram buckets, so the slow count can run a little low.'

export function sloKind(slo: Pick<SloInfo, 'slo_type'>): SloKind {
  return slo.slo_type === 'latency' ? 'latency' : 'availability'
}

/** "POST /checkout availability": from the operation and type, never the id. */
export function sloTitle(slo: Pick<SloInfo, 'name' | 'operation_name' | 'service_name' | 'slo_type'>): string {
  const op = slo.operation_name && slo.operation_name !== slo.service_name ? slo.operation_name : null
  return op ? `${op} ${sloKind(slo)}` : slo.name
}

/** "99.9% availability · 30-day rolling" or "99% of requests under 300 ms · 30-day rolling". */
export function sloDefinitionText(slo: Pick<SloInfo, 'statement' | 'window_days'>): string {
  return `${slo.statement} · ${slo.window_days}-day rolling`
}

/** "300 ms": what a latency SLO's requests have to beat. */
export function thresholdText(slo: Pick<SloInfo, 'threshold_ms'>): string {
  return slo.threshold_ms != null && Number.isFinite(slo.threshold_ms) ? formatThreshold(slo.threshold_ms) : 'the threshold'
}

/** A latency SLO saved on a whole service: it isn't measured, however much traffic it sees. */
export function needsOperation(slo: Pick<SloInfo, 'unmeasurable_reason' | 'budget_status_reason'>): boolean {
  // Both: before its first measure a row's reason still reads no_requests, but the definition already says this
  return slo.unmeasurable_reason === 'needs_operation' || slo.budget_status_reason === 'needs_operation'
}

/**
 * An operation that served nothing in the window, though it served before it: its outgoing calls aren't
 * counted while that's so, and its charts still show them, so it isn't "no requests". Every
 * screen that says "no requests" of an SLO asks this first.
 */
export function stoppedServing(reason: SloStatusReason | null | undefined): boolean {
  return reason === 'stopped_serving'
}

/** The window held requests, but too few to measure: "No data" all the same. */
export function tooFewRequests(reason: SloStatusReason | null | undefined): boolean {
  return reason === 'too_few_requests'
}

/** The budget cell's words for a row with no budget, when they aren't "no requests in the window". */
export function noDataText(slo: Pick<SloInfo, 'unmeasurable_reason' | 'budget_status_reason'>): string | undefined {
  if (needsOperation(slo)) return 'needs an operation'
  if (stoppedServing(slo.budget_status_reason)) return 'no requests served in the window'
  return tooFewRequests(slo.budget_status_reason) ? 'too few requests to measure' : undefined
}

/** "1 h", "30 min": an alert window's length. */
export function windowText(hours: number): string {
  return hours >= 1 ? `${Number(hours.toFixed(1))} h` : `${Math.round(hours * 60)} min`
}

/** "the 6 h / 30 min alert" */
export function alertName(alert: Pick<FiringBurnAlert, 'long_window_hours' | 'short_window_minutes'>): string {
  return `${windowText(alert.long_window_hours)} / ${windowText(alert.short_window_minutes / 60)} alert`
}

export type Budget = NonNullable<SloBudgetInfo['budget']>

/** The Error Budget agent's default yellow line (platform/slo/zones.py): at or under it an SLO is at risk. */
export const DEFAULT_AT_RISK_LINE = 0.25

/** Where a budget turns at risk: its service's yellow line, as the agent reads it, or the default on a budget measured without one. */
export function atRiskLine(budget: Pick<Budget, 'at_risk_line'> | null | undefined): number {
  const line = budget?.at_risk_line
  return line != null && Number.isFinite(line) ? line : DEFAULT_AT_RISK_LINE
}

/** "25%": a line as the words give it, to a tenth of a percent where it isn't whole. */
export function lineText(line: number): string {
  return `${Number((line * 100).toFixed(1))}%`
}

/** "At risk at 25% or less": the chart marker's words, and the budget bar's. */
export function atRiskMarker(line: number): string {
  return `At risk at ${lineText(line)} or less`
}

/** The status the API serves for this SLO, or No data while nothing is measured. */
export function sloStatus(slo: SloInfo, budget: Budget | null | undefined): SloStatusCode {
  return budget?.status ?? slo.budget_status ?? 'no_data'
}

/** Whole hours of history while warming up: 24 less the time left until it ends. */
export function warmupHours(warmingUpUntil: string | null | undefined, now: Date): number | null {
  if (!warmingUpUntil) return null
  const left = (Date.parse(warmingUpUntil) - now.getTime()) / 3_600_000
  if (!Number.isFinite(left)) return null
  return Math.max(0, Math.min(24, Math.floor(24 - left)))
}

/** One line under the status pill: why it has that status. */
export function statusDetail(
  slo: Pick<SloInfo, 'window_days' | 'unmeasurable_reason'>,
  status: SloStatusCode,
  budget: Budget | null | undefined,
  now: Date,
  /** Why: the budget's own, or GET budget's beside a null budget. */
  reason: SloStatusReason | null | undefined = budget?.status_reason,
): string {
  const windowDays = slo.window_days
  switch (status) {
    case 'healthy':
      return 'No burn alerts firing'
    case 'at_risk':
      if (budget?.status_reason === 'low_traffic') return 'Too few requests to act on'
      return budget?.firing_alert ? `${capitalise(alertName(budget.firing_alert))} firing` : `${lineText(atRiskLine(budget))} or less of the budget left`
    case 'breached':
      return 'Budget spent'
    case 'stale':
      return budget?.computed_at ? `Figures from ${formatWhen(budget.computed_at, now)}` : 'The last measurement failed'
    case 'warming_up': {
      const hours = warmupHours(budget?.warming_up_until, now)
      return hours == null ? 'Numbers shown, no budget warnings yet' : `${hours} of 24 h of history · no budget warnings yet`
    }
    case 'no_data':
      if (needsOperation(slo)) return 'Needs an operation'
      if (stoppedServing(reason)) return `No requests served in ${windowDays} days`
      return tooFewRequests(reason) ? `Too few requests in ${windowDays} days to measure` : `No requests in ${windowDays} days`
  }
}

/** "Runs out in 16 h at this rate", from the API's exhaustion_hours. */
export function runsOutText(status: SloStatusCode, budget: Budget | null | undefined): string {
  if (!budget) return 'Runs out: nothing to project'
  // warming_up can hold while an alert fires and the status reads At risk. Spent needs no history to
  // say, but figures from before a failed measurement can't say it: good requests since may have brought it back
  if (budget.warming_up) return budget.budget_remaining <= 0 && status !== 'stale' ? 'Runs out: already spent' : 'Runs out: too early to say'
  if (status === 'stale') return 'Runs out: figures out of date'
  if (status === 'breached' || budget.budget_remaining <= 0) return 'Runs out: already spent'
  // Only while a burn row fires, which can be with nothing in the last hour: a job between its runs
  const hours = budget.exhaustion_hours
  if (hours != null) return `Runs out in ${formatHours(hours)} at this rate`
  // Nothing counted in the last hour (no requests, or a correction covers it): there is no rate, which isn't
  // the same as a rate that spends nothing.
  if (budget.burn_rate == null) return 'Nothing counted in the last hour'
  // A short spike over 1 doesn't mean the budget is going
  return budget.burn_rate > 1 ? 'Runs out: only if this lasts' : 'Runs out: not at this rate'
}

/** The sentence under the answer row: what the status means for this SLO, in plain words. */
export function statusSentence(
  slo: SloInfo,
  status: SloStatusCode,
  budget: Budget | null | undefined,
  now: Date,
  /** Why: the budget's own, or GET budget's beside a null budget. */
  reason: SloStatusReason | null | undefined = budget?.status_reason,
): string {
  const sentence = statusReasonSentence(slo, status, budget, now, reason)
  const notes: string[] = []
  if (budget?.stale_since && status !== 'stale') {
    notes.push(`The last measurement failed, so these figures are ${budget.computed_at ? `from ${formatWhen(budget.computed_at, now)}` : 'older ones'}.`)
  }
  // A low-traffic status says so in its own sentence
  if (budget?.low_traffic && budget.status_reason !== 'low_traffic') notes.push(LOW_TRAFFIC)
  return [sentence, ...notes].join(' ')
}

const LOW_TRAFFIC = 'Too few requests to act on, so no warning or freeze follows.'

/** "2 slow requests", or one: `bad_noun` is plural. */
function badCount(n: number, noun: string): string {
  return formatCountOf(n, noun.replace(/s$/, ''), noun)
}

function statusReasonSentence(
  slo: SloInfo,
  status: SloStatusCode,
  budget: Budget | null | undefined,
  now: Date,
  reason: SloStatusReason | null | undefined,
): string {
  const latency = sloKind(slo) === 'latency'
  const target = latency ? formatObjective(slo.objective) : formatSloTarget('availability', slo.target)
  const op = slo.operation_name || slo.service_name
  if (status === 'no_data') {
    if (needsOperation(slo)) return `No data: this SLO covers all of ${slo.service_name}, so it isn't measured.`
    if (stoppedServing(reason)) {
      return (
        `No data: ${op} served no requests in the last ${slo.window_days} days, so there is nothing to measure and nothing can alert. ` +
        "The charts still show its outgoing calls, which aren't counted for an operation that serves requests."
      )
    }
    if (tooFewRequests(reason)) {
      return `No data: ${op} had too few requests in the last ${slo.window_days} days to measure, so nothing can alert yet.`
    }
    return `No data: nothing called ${op} in the last ${slo.window_days} days, so there is nothing to measure and nothing can alert.`
  }
  if (status === 'stale') {
    return `Out of date: the last measurement of this SLO failed, so these figures are older ones and may not hold now.`
  }
  if (status === 'warming_up') {
    const until = budget?.warming_up_until ? ` Budget warnings and freezes start ${formatWhen(budget.warming_up_until, now)}.` : ''
    return `Warming up: budgets swing on a few hours of data, so this SLO shows its numbers but raises no budget warnings or freezes until it has 24 h of history.${until} Burn alerts can fire before then, once their windows fill.`
  }
  const sli = budget?.sli
  // From its counts, rounded once, as the SLO page's figure and the drill-down's are (formatSli)
  const sliText = formatSli(budget ?? {})
  /** The share over the window against what it promised: "97.80% of requests were under 300 ms over the 30-day window, below the 99% objective". */
  const short = latency
    ? `${sliText} of requests were under ${thresholdText(slo)} over the ${slo.window_days}-day window, below the ${target} objective`
    : `the SLI over the ${slo.window_days}-day window is ${sliText}, under the ${target} target`
  if (status === 'healthy') {
    if (!latency) return 'Healthy: the SLI is above target and no burn-rate alert is firing.'
    return sli == null
      ? 'Healthy: no burn-rate alert is firing.'
      : `Healthy: ${sliText} of requests were under ${thresholdText(slo)} over the ${slo.window_days}-day window, within the ${target} objective, and no burn-rate alert is firing.`
  }
  if (status === 'breached') return `Breached: ${short}, so the error budget is spent.`
  if (budget?.status_reason === 'low_traffic') {
    const counted = budget.bad != null && budget.total != null ? `, but that's ${badCount(budget.bad, slo.bad_noun)} in ${formatCountOf(budget.total, 'request')}` : ''
    const allowed = budget.allowed_bad == null
      ? ''
      : ` The budget allows only ${Number(budget.allowed_bad.toFixed(1))} ${budget.allowed_bad === 1 ? slo.bad_noun.replace(/s$/, '') : slo.bad_noun}, so one request moves it a long way.`
    return `At risk: ${short}${counted}. ${LOW_TRAFFIC}${allowed}`
  }
  const alert = budget?.firing_alert
  if (!alert) return `At risk: ${lineText(atRiskLine(budget))} or less of the budget is left.`
  const since = budget?.status_since ? ` ${formatSince(budget.status_since, now)}` : ''
  return (
    `At risk: the ${alertName(alert)} has been firing${since}. ${latency ? 'Slow requests' : 'Errors'} ran at ${formatBurn(alert.long_burn_rate)} the sustainable rate ` +
    `over the last ${windowText(alert.long_window_hours)} and ${formatBurn(alert.short_burn_rate)} over the last ` +
    `${windowText(alert.short_window_minutes / 60)}. Both are over the ${alert.threshold}× line.`
  )
}

function capitalise(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1)
}

/**
 * What a burn row's Firing cell says when it isn't firing. A rate over its threshold doesn't
 * make a row fire, and a row short of history or failures isn't healthy, so these are its words.
 */
export function burnRowQuiet(
  row: Pick<BurnWindow, 'covered' | 'enough_traffic' | 'can_fire' | 'long_burn_rate' | 'short_burn_rate' | 'threshold'>,
  slo: Pick<SloInfo, 'slo_type' | 'bad_noun'>,
): string {
  if (row.can_fire === false) return `Can't fire at this ${sloKind(slo) === 'latency' ? 'objective' : 'target'}`
  if (!row.covered) return 'Not enough history'
  if (row.long_burn_rate == null || row.short_burn_rate == null) return 'No data'
  const over = row.long_burn_rate >= row.threshold && row.short_burn_rate >= row.threshold
  return over && row.enough_traffic === false ? `Too few ${slo.bad_noun}` : 'No'
}

/** "line at 1×, the sustainable rate" or "lines at 1×, 6× and 14.4×". */
export function burnLinesText(lines: readonly number[]): string {
  const words = lines.map(l => `${l}×`)
  if (words.length < 2) return 'line at 1×, the sustainable rate'
  return `lines at ${words.slice(0, -1).join(', ')} and ${words[words.length - 1]}`
}

/**
 * Whether the burn-down's points rest on all of the window. A point with a figure and `partial`
 * is over what the store holds, and can swing; nothing else warns of that.
 */
export function budgetHistoryNote(history: Pick<SloBudgetHistory, 'points'>, now: Date): string | null {
  const shown = history.points.filter(p => p.budget_remaining != null)
  const partial = shown.filter(p => p.partial)
  if (!partial.length) return null
  const last = partial[partial.length - 1]
  return last === shown[shown.length - 1]
    ? 'over the history held so far, so it can swing'
    : `points up to ${formatWhen(last?.at, now)} rest on part of the window`
}
