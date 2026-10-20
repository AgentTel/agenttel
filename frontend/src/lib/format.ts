import dayjs from 'dayjs'
import relativeTime from 'dayjs/plugin/relativeTime'

dayjs.extend(relativeTime)

/** Relative time: "3 min ago", "2 hours ago", "just now" */
export function formatRelativeTime(iso: string): string {
  const diff = Date.now() - new Date(iso).getTime()
  if (diff < 30_000) return 'just now'
  return dayjs(iso).fromNow()
}

/**
 * A `datetime-local` input's value ("2026-10-20T14:30", the user's local time,
 * no zone) as an ISO timestamp in UTC; null if it isn't a valid date.
 */
export function localInputToIso(value: string): string | null {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? null : date.toISOString()
}

/** An SLO target as people read it: "99.90%" for availability, "300 ms" for latency. */
export function formatSloTarget(sloType: string, target: number): string {
  if (sloType === 'availability') return `${(target * 100).toFixed(2)}%`
  // Latency thresholds read better as whole milliseconds.
  return `${target % 1 === 0 ? target.toFixed(0) : target.toFixed(1)} ms`
}

/** Absolute timestamp: "Mar 24, 2:15 PM" */
export function formatTimestamp(iso: string): string {
  return dayjs(iso).format('MMM D, h:mm A')
}

/** Full timestamp with seconds: "Mar 24, 2:15:30 PM" */
export function formatTimestampFull(iso: string): string {
  return dayjs(iso).format('MMM D, h:mm:ss A')
}

/** Short time only: "2:15 PM" */
export function formatTime(iso: string): string {
  return dayjs(iso).format('h:mm A')
}

/** Chart axis time: "14:15" */
export function formatChartTime(iso: string): string {
  return dayjs(iso).format('HH:mm')
}

/** Format a metric value with appropriate unit */
export function formatValue(val: number, unit?: string): string {
  if (unit === '%') return `${val.toFixed(2)}%`
  if (unit === 'ms') {
    if (val >= 1000) return `${(val / 1000).toFixed(1)}s`
    return `${val.toFixed(1)}ms`
  }
  if (unit === 'rpm') {
    if (val >= 1000) return `${(val / 1000).toFixed(1)}k rpm`
    return `${val.toFixed(0)} rpm`
  }
  if (unit === 'count') {
    if (val >= 1_000_000) return `${(val / 1_000_000).toFixed(1)}M`
    if (val >= 1000) return `${(val / 1000).toFixed(1)}k`
    return val.toFixed(0)
  }
  return val.toFixed(2)
}
