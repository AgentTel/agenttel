/** Centralized design tokens — import from here instead of hardcoding hex values */

/** Severity colors used across incidents, alerts, SLOs */
export const severity = {
  critical: { bg: '#fef2f2', text: '#b91c1c', border: '#fecaca', fill: '#ef4444' },
  high:     { bg: '#fff7ed', text: '#c2410c', border: '#fed7aa', fill: '#f97316' },
  medium:   { bg: '#fffbeb', text: '#b45309', border: '#fde68a', fill: '#f59e0b' },
  low:      { bg: '#eff6ff', text: '#1d4ed8', border: '#bfdbfe', fill: '#3b82f6' },
} as const

/** Agent status colors */
export const agentStatus = {
  running:  { bg: '#f0fdf4', text: '#15803d', border: '#bbf7d0', fill: '#22c55e' },
  idle:     { bg: '#fffbeb', text: '#b45309', border: '#fde68a', fill: '#f59e0b' },
  stopped:  { bg: '#f9fafb', text: '#4b5563', border: '#e5e7eb', fill: '#9ca3af' },
  error:    { bg: '#fef2f2', text: '#b91c1c', border: '#fecaca', fill: '#ef4444' },
} as const

/** Chart palette — 6 distinct colors for multi-series charts */
export const chartPalette = [
  '#3b82f6', // blue
  '#10b981', // emerald
  '#f59e0b', // amber
  '#8b5cf6', // violet
  '#ec4899', // pink
  '#06b6d4', // cyan
] as const

/** Burn rate color scale */
export function burnRateColor(rate: number): string {
  if (rate < 1) return '#22c55e'   // green — safe
  if (rate < 2) return '#facc15'   // yellow — elevated
  if (rate < 5) return '#f97316'   // orange — high
  return '#ef4444'                  // red — critical
}

/** Budget remaining color */
export function budgetColor(pct: number): string {
  if (pct > 50) return '#22c55e'
  if (pct > 20) return '#eab308'
  return '#ef4444'
}

/** Health score color */
export function healthColor(score: number): string {
  if (score >= 90) return '#22c55e'
  if (score >= 70) return '#eab308'
  return '#ef4444'
}
