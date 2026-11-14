/**
 * The chart drill-down's words, in one place.
 *
 * The approved design's words (14 Nov) are used as they are. The design for its limits
 * isn't approved yet: each of its words here is a placeholder marked "Waiting for approval",
 * so swapping them is one edit.
 */
import dayjs from 'dayjs'

const MINUTE = 60_000
const HOUR = 60 * MINUTE
const DAY = 24 * HOUR

// --- The chart ---

/** Said after the chart's own name when it takes focus. */
export const CHART_KEYS = 'Arrow keys move between buckets, Shift and an arrow picks a range, Enter shows details'

/** A range's size in the live region: "12 Nov 14:15 – 15:00, 3 buckets, 897 errors". */
export const bucketCount = (n: number) => `${n} buckets`

// --- A range's length: "14:15 – 15:00 · 45 min" ---

/** "45 min", as the approved design has it. */
const minutes = (n: number) => `${n} min`
/** "3 h", as the charts name their steps ("1 h buckets"). */
const hours = (n: number) => `${n} h`
// Waiting for approval ("3 Nov 12:00 – 12 Nov 12:00 · 9 days")
const days = (n: number) => `${n} days`

/**
 * A range's length: whole days from two, else whole hours, else minutes. Null under a minute or
 * off a whole minute: no chart that picks has steps that small.
 */
export function rangeLength(ms: number): string | null {
  if (!(ms >= MINUTE) || ms % MINUTE) return null
  if (ms >= 2 * DAY && ms % DAY === 0) return days(ms / DAY)
  if (ms % HOUR === 0) return hours(ms / HOUR)
  return minutes(ms / MINUTE)
}

// Waiting for approval. A range of day buckets by its dates: "14 Aug – 12 Nov"
export function daySpan(from: number, to: number): string {
  return `${dayjs(from).format('D MMM')} – ${dayjs(to).format('D MMM')}`
}
