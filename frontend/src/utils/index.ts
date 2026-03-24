export { formatRelativeTime as timeAgo } from '../lib/format'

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
