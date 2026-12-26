import { useEffect, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api, type SloPreview, type SloPreviewBody, type SloRules } from '@/api/client'
import { useBenchmarks } from '@/hooks/useAgentInsights'
import { formatObjective, formatThreshold } from '@/lib/format'
import { warmupHours, type SloKind } from './sloText'

/**
 * What the SLO forms share (Create, Modify target, the proposal editor): one unit per
 * field, checked as you type against the API's own rules, and a preview of what's typed.
 */

/** Undefined until /benchmarks answers: no range to check or name yet, and the API still refuses one out of range. */
export function useSloRules(): SloRules | undefined {
  return useBenchmarks().data?.slo_rules
}

/** The burn rate the critical alert fires at, 14.4×: its row of the API's alert windows. Undefined while they load. */
export function useCriticalBurnRate(): number | undefined {
  return useBenchmarks().data?.burn_rate_alert_windows?.find(w => w.severity === 'critical')?.burn_rate
}

/**
 * Whether the critical alert can fire at an objective (a fraction): even a full outage, or every request slow, burns
 * at 1 ÷ (1 − objective), so at 90% it burns at 10×, under 14.4×, however bad things get. The backend's
 * windows.can_fire.
 */
export function criticalCanFire(objective: number, burnRate: number): boolean {
  return burnRate * (1 - objective) <= 1 + 1e-9
}

/** The lowest objective the critical alert can fire at, rounded up to 0.1 points: 93.1% at 14.4×. */
export function lowestFiringObjective(burnRate: number): number {
  return Math.ceil((1 - 1 / burnRate) * 1000 - 1e-9) / 1000
}

/** A burn rate as the card says it: "10×", "12.5×". */
export function burnText(rate: number): string {
  return `${Number(rate.toFixed(1))}×`
}

export interface Parsed {
  value: number | null
  error: string
}

const NUMBER = /^(\d+(\.\d+)?|\.\d+)$/

/** A percentage typed for a fraction: "99.9" for 0.999, with the mistakes people make named. */
function parsePercent(text: string, like: string, empty: string, range: { min: number; max: number } | undefined): Parsed {
  const t = text.trim().replace(/\s*%$/, '').replace(',', '.')
  if (!t) return { value: null, error: empty }
  if (!NUMBER.test(t)) return { value: null, error: `Enter a number, like ${like}.` }
  const n = Number(t)
  if (n < 1) {
    return { value: null, error: `That looks like a fraction. Enter a percentage: for ${t}, type ${Number((n * 100).toFixed(3))}.` }
  }
  if (range && (n < range.min * 100 - 1e-9 || n > range.max * 100 + 1e-9)) {
    return { value: null, error: `Enter a value between ${formatObjective(range.min)} and ${formatObjective(range.max)}.` }
  }
  if ((t.split('.')[1] ?? '').length > 3) return { value: null, error: 'Use at most 3 decimal places.' }
  return { value: Math.round(n * 1000) / 100_000, error: '' }
}

/** An availability target as a fraction. The dialog once showed 97.89% and took 0.9789. */
export function parseAvailabilityTarget(raw: string, rules: SloRules | undefined): Parsed {
  return parsePercent(raw, '99.9', 'Enter a target, like 99.9.', rules?.availability_target)
}

/** A latency objective as a fraction. */
export function parseObjective(raw: string, rules: SloRules | undefined): Parsed {
  return parsePercent(raw, '99', 'Enter an objective, like 99.', rules?.latency_objective)
}

/** A latency threshold in milliseconds. */
export function parseThreshold(raw: string, rules: SloRules | undefined): Parsed {
  const t = raw.trim().replace(/\s*ms$/i, '').replace(',', '.')
  if (!t) return { value: null, error: 'Enter a threshold in milliseconds.' }
  if (!NUMBER.test(t)) return { value: null, error: 'Enter a number of milliseconds, like 300.' }
  const n = Number(t)
  const min = rules?.latency_threshold_min_ms
  if (min != null ? n < min : n <= 0) {
    return { value: null, error: min != null ? `Enter a threshold of at least ${min} ms.` : 'Enter a threshold above 0 ms.' }
  }
  return { value: n, error: '' }
}

export function availabilityHint(rules: SloRules | undefined): string | undefined {
  const r = rules?.availability_target
  return r && `Between ${formatObjective(r.min)} and ${formatObjective(r.max)}.`
}

export function thresholdHint(rules: SloRules | undefined): string {
  const from = rules ? `, from ${rules.latency_threshold_min_ms}` : ''
  return `A request slower than this counts against the budget. In milliseconds${from}. Requests within about 2% of it can count as under.`
}

export function objectiveHint(rules: SloRules | undefined): string {
  const r = rules?.latency_objective
  return `The share of requests that should be under the threshold.${r ? ` Between ${formatObjective(r.min)} and ${formatObjective(r.max)}.` : ''}`
}

/**
 * An unsaved form's promise, in the API's words. A saved SLO or a proposal has its own
 * `statement`: use that, and this only for what's being typed.
 */
export function previewStatement(kind: SloKind, target: number, objective: number): string {
  return kind === 'latency'
    ? `${formatObjective(objective)} of requests under ${formatThreshold(target)}`
    : `${formatObjective(target)} availability`
}

/** The same where a row has little room, as the API's `statement_short`. */
export function previewStatementShort(kind: SloKind, target: number, objective: number): string {
  return kind === 'latency' ? `${formatObjective(objective)} under ${formatThreshold(target)}` : formatObjective(target)
}

/** "the last 30 days", or what's held when history is shorter: "the last 9 h". */
export function heldPhrase(from: string | null | undefined, windowDays: number, now: Date = new Date()): string {
  const whole = `the last ${windowDays} days`
  const start = from ? Date.parse(from) : NaN
  if (!Number.isFinite(start)) return whole
  const hours = Math.max(0, now.getTime() - start) / 3_600_000
  if (hours < 1) return `the last ${Math.max(1, Math.round(hours * 60))} min`
  if (Math.round(hours) < 24) return `the last ${Math.round(hours)} h`
  // Rounded as the SLO page's "Measured over the last 4.5 of 30 days", so the two agree
  const days = hours / 24
  const rounded = Number(days.toFixed(days >= 9.95 ? 0 : 1))
  return rounded >= windowDays ? whole : `the last ${rounded} ${rounded === 1 ? 'day' : 'days'}`
}

const HOUR_MS = 3_600_000

/**
 * What a proposal's share counted, in its reason's words (`span_words` in platform/slo/proposals.py):
 * "the last 14 days", "the last 30 hours", "the last 1 hour", "less than 1 hour". To when it was
 * read, not to now, so the figure and the sentence say the same span. Change target's preview names its own span in
 * the same words: from its `covered_from` to now, the whole window (`days`) without one. Rounded down at every unit,
 * as the card's Data row is, so it never names more than there is.
 */
export function shareSpan(from: string | null | undefined, readAt: string | null | undefined, days: number): string {
  const start = from ? Date.parse(from) : NaN
  const end = readAt ? Date.parse(readAt) : Date.now()
  if (!Number.isFinite(start) || !Number.isFinite(end)) return `the last ${days} days`
  const ms = Math.max(0, end - start)
  if (ms >= 48 * HOUR_MS) return `the last ${Math.floor(ms / (24 * HOUR_MS))} days`
  // Under an hour as the SLO page says it ("Measured over less than 1 h"): minutes aren't "the last 1 hour"
  if (ms < HOUR_MS) return 'less than 1 hour'
  // Only the whole hours it has: 23.9 isn't "the last 24 hours", and 24 h 40 min ("24 h of traffic") isn't "the last 25"
  const whole = Math.floor(ms / HOUR_MS)
  return `the last ${whole} hour${whole === 1 ? '' : 's'}`
}

/**
 * What a preview's figures are over: its hours while warming up, else what's held of the window.
 */
export function previewSpan(preview: Pick<SloPreview, 'covered_from' | 'warming_up_until'>, windowDays: number, now: Date = new Date()): string {
  const hours = warmupHours(preview.warming_up_until, now)
  if (hours == null) return heldPhrase(preview.covered_from, windowDays, now)
  return hours ? `the last ${hours} h` : 'less than 1 h'
}

/** Long enough that a pause, not each key, asks: every preview reads the store. */
const PREVIEW_DELAY_MS = 350

/**
 * What the definition being typed would measure now, debounced, or null: nothing to ask yet, the
 * answer isn't in, or the store can't give one. The form still works without it, and it never
 * shows an answer for what was typed before.
 */
export function useSloPreview(body: SloPreviewBody | null): SloPreview | null {
  const key = body ? JSON.stringify(body) : null
  const [settled, setSettled] = useState(key)
  useEffect(() => {
    const timer = setTimeout(() => setSettled(key), PREVIEW_DELAY_MS)
    return () => clearTimeout(timer)
  }, [key])
  const current = key != null && settled === key
  const query = useQuery({
    queryKey: ['slo-preview', key],
    queryFn: () => api.previewSlo(body!),
    enabled: current,
    retry: false,
    staleTime: 30_000,
  })
  return current && !query.isError ? (query.data ?? null) : null
}
