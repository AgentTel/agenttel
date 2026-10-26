/**
 * Shared error-budget rules, so every screen gives the same answer for the
 * same SLO (the API is the source; these only read what it serves).
 */

/** The budget fields every budget-bearing API row carries. */
export interface MeasuredBudget {
  has_data?: boolean
  warming_up?: boolean
}

/**
 * True when a budget is measured enough to count: it has data and is past
 * warming up. "No data" and "Warming up" SLOs never count as healthy or at risk.
 */
export function budgetIsMeasured(b: MeasuredBudget): boolean {
  return b.has_data !== false && !b.warming_up
}

/**
 * Hours until the budget is gone at the current burn rate; null if it isn't
 * burning down. Mirrors `hours_until_exhausted` in the backend's
 * `platform/slo/windows.py`: the remaining part of a budget that lasts
 * window / burn at this rate.
 */
export function hoursUntilExhausted(
  remaining: number | null | undefined,
  burnRate: number | null | undefined,
  windowDays: number,
): number | null {
  if (remaining == null || burnRate == null || burnRate <= 0) return null
  return (Math.max(0, remaining) * windowDays * 24) / burnRate
}
