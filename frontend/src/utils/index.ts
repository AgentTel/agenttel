/**
 * Format an ISO date string as a relative time (e.g., "5m ago", "2h 30m ago").
 */
export function timeAgo(dateString: string): string {
  const now = Date.now()
  const then = new Date(dateString).getTime()
  if (isNaN(then)) return 'unknown'
  const diffMs = now - then
  const diffMinutes = Math.floor(diffMs / 60000)
  if (diffMinutes < 1) return 'just now'
  if (diffMinutes < 60) return `${diffMinutes}m ago`
  const diffHours = Math.floor(diffMinutes / 60)
  if (diffHours < 24) return `${diffHours}h ${diffMinutes % 60}m ago`
  const diffDays = Math.floor(diffHours / 24)
  return `${diffDays}d ${diffHours % 24}h ago`
}

/**
 * Convert an action_type snake_case string to a human-readable Title Case label.
 */
export function humanizeAction(actionType: string): string {
  return actionType.replace(/_/g, ' ').replace(/\b\w/g, c => c.toUpperCase())
}

/**
 * Format a number with appropriate precision.
 */
export function formatPct(value: number, decimals = 1): string {
  return `${value.toFixed(decimals)}%`
}
