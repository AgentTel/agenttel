import type { SloStatusCode } from '@/api/client'

/**
 * The status words (design system DS6). The API decides an SLO's status;
 * components only name it and draw it, so two screens can't disagree.
 * A service with no SLO shows "No SLO", never a colour.
 */
export type StatusWord = SloStatusCode | 'no_slo'

export const STATUS_LABEL: Record<StatusWord, string> = {
  healthy: 'Healthy',
  at_risk: 'At risk',
  breached: 'Breached',
  stale: 'Not measured',
  warming_up: 'Warming up',
  no_data: 'No data',
  no_slo: 'No SLO',
}

/** Worst first: the status a group shows when its members disagree (a service from its SLOs, a status bar slice). */
export const STATUS_RANK: Record<StatusWord, number> = {
  breached: 6,
  at_risk: 5,
  stale: 4,
  warming_up: 3,
  healthy: 2,
  no_slo: 1,
  no_data: 0,
}

export function worstStatus(statuses: Iterable<StatusWord>, fallback: StatusWord = 'no_data'): StatusWord {
  let worst: StatusWord | null = null
  for (const s of statuses) if (worst === null || STATUS_RANK[s] > STATUS_RANK[worst]) worst = s
  return worst ?? fallback
}
