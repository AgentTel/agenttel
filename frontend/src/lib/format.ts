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
  // A target is shown as set (a user may pick 12.5 ms); at most 2 decimals.
  return `${Number(target.toFixed(2))} ms`
}

/** A measured SLI value (a baseline, the current SLI) in its SLO's unit: "99.93%", "0.3 ms". */
export function formatSloValue(sloType: string, value: number): string {
  if (sloType === 'availability') return `${(value * 100).toFixed(2)}%`
  return formatMs(value)
}

/**
 * A latency as people read it: "0.33 ms", "2.4 ms", "633 ms", "1.7 s"; a dash
 * when there's no value. The steps match the SLO agent's targets (whole ms from
 * 10 ms, 0.1 ms from 1 ms, 0.01 ms below), so a target and its baseline agree.
 */
export function formatMs(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return '—'
  if (ms === 0) return '0 ms'
  if (ms < 0.01) return '<0.01 ms'
  if (ms >= 999.5) return `${Number((ms / 1000).toFixed(ms >= 9_950 ? 0 : 1))} s`
  const digits = ms >= 10 ? 0 : ms >= 1 ? 1 : 2
  return `${Number(ms.toFixed(digits))} ms`
}

/** A span of hours as people read it: "45 min", "18 h", "7 d 12 h". */
export function formatHours(hours: number): string {
  if (hours < 1) return `${Math.max(1, Math.round(hours * 60))} min`
  if (hours < 48) return `${Math.round(hours)} h`
  const days = Math.floor(hours / 24)
  const rest = Math.round(hours - days * 24)
  return rest > 0 ? `${days} d ${rest} h` : `${days} d`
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

/**
 * Error budget left, from the API's 0–1 fraction: "74.9%", "0%" once it's spent
 * (an overspent budget is still 0% left), "—" when there's no value.
 */
export function formatBudgetLeft(fraction: number | null | undefined): string {
  if (fraction == null || !Number.isFinite(fraction)) return '—'
  if (fraction <= 0) return '0%'
  return `${(Math.min(fraction, 1) * 100).toFixed(1)}%`
}
