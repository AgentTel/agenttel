import dayjs from 'dayjs'
import type { PluginFunc } from 'dayjs'
import relativeTime from 'dayjs/plugin/relativeTime'

/**
 * A relative time never rounds up to the next unit. Under an hour reads in minutes ("51 minutes ago"), under a day in
 * hours, then days. Each unit's count is taken down (Math.floor), and a unit is used only once a whole one has passed:
 * under a minute is "a few seconds", 1 min 59 s "a minute", 59 min 59 s "59 minutes", 1 h 59 min "an hour",
 * 23 h 59 min "23 hours", 47 h 59 min "a day". Days run to 30; from 31, which is a calendar month or more, the count is
 * dayjs's calendar months, then calendar years. The same for future times ("in 51 minutes").
 *
 * The plugin reads a count of 1 with the step before it ("1 minutes" is "a minute"), so "a month" and "a year" have no
 * range of their own: they're read when the month or year count is 1. `r` is the most the step's count reaches, in
 * the unit of the last `d` above it.
 */
const neverRoundsUp = {
  rounding: Math.floor,
  thresholds: [
    { l: 's', r: 59, d: 'second' },
    { l: 'm', r: 119 },
    { l: 'mm', r: 59, d: 'minute' },
    { l: 'h', r: 119 },
    { l: 'hh', r: 23, d: 'hour' },
    { l: 'd', r: 47 },
    { l: 'dd', r: 30, d: 'day' },
    { l: 'M', r: 30 },
    { l: 'MM', r: 11, d: 'month' },
    { l: 'y', r: 11 },
    { l: 'yy', d: 'year' },
  ],
}

// dayjs installs a plugin once, with the options of the first extend, and other modules extend relativeTime with
// none. Extending it here first makes theirs no-ops; if one ran first, installing it again under another function
// puts these options in place of the defaults, for every relative time dayjs writes.
dayjs.extend(relativeTime, neverRoundsUp)
const relativeTimeNeverRoundsUp: PluginFunc = (_, c, d) => relativeTime(neverRoundsUp, c, d)
dayjs.extend(relativeTimeNeverRoundsUp)

/** Relative time: "3 minutes ago", "2 hours ago", "just now"; never rounded up to the next unit. */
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

/**
 * An SLO target as people read it: "99.90%" for availability, "300 ms" for latency.
 * Two decimals, or three when two would change it: 99.999% never reads "100.00%".
 */
export function formatSloTarget(sloType: string, target: number): string {
  if (sloType === 'availability') {
    const percent = target * 100
    const fine = Number(percent.toFixed(3))
    return Number(percent.toFixed(2)) === fine ? `${percent.toFixed(2)}%` : `${fine}%`
  }
  // A target is shown as set (a user may pick 12.5 ms); at most 2 decimals.
  return `${Number(target.toFixed(2))} ms`
}

/**
 * A target exactly as set, and no longer than it needs to be: "99.9%", "98.31%",
 * "99.999%" for availability (from the API's 0–1 fraction), "725 ms", "0.33 ms"
 * for latency. Unlike formatSloTarget, 99.999% never reads "100.00%".
 */
export function formatTarget(sloType: string, target: number): string {
  if (sloType === 'availability') return `${Number((target * 100).toFixed(3))}%`
  return `${Number(target.toFixed(2))} ms`
}

/** An objective as people say it, with the digits it has: 0.99 reads "99%", 0.999 "99.9%". */
export function formatObjective(fraction: number): string {
  return `${Number((fraction * 100).toPrecision(10))}%`
}

/**
 * A threshold as it was saved, not rounded like a measurement: "300 ms", "1000 ms", "1.27 ms",
 * "0.003 ms". At most 3 decimals, as the rules go down to 0.001 ms; the API's statements print it the same.
 */
export function formatThreshold(ms: number): string {
  return `${Number(ms.toFixed(3))} ms`
}

/** A measured SLI value (a baseline, the current SLI) in its SLO's unit: "99.93%", "0.3 ms". */
export function formatSloValue(sloType: string, value: number): string {
  if (sloType === 'availability') return `${(value * 100).toFixed(2)}%`
  return formatMs(value)
}

/**
 * A latency as people read it: "0.33 ms", "2.4 ms", "633 ms", "1.7 s", "10.7 s",
 * "75 s"; a dash when there's no value. The steps match the SLO agent's targets
 * (whole ms from 10 ms, 0.1 ms from 1 ms, 0.01 ms below), so a target and its
 * baseline agree. Seconds take one decimal under a minute and none from there.
 */
export function formatMs(ms: number | null | undefined): string {
  if (ms == null || !Number.isFinite(ms) || ms < 0) return '—'
  if (ms === 0) return '0 ms'
  if (ms < 0.01) return '<0.01 ms'
  if (ms >= 999.5) {
    // Number drops a ".0": 10,000 reads "10 s", never "10.0 s". What rounds up to a minute reads as a minute
    // does ("60 s", for 59,960), and 9,950 stays "10 s" (toFixed(1) would read 9.95 as 9.9)
    const whole = ms >= 59_950 || (ms >= 9_950 && ms < 10_000)
    return `${Number((ms / 1000).toFixed(whole ? 0 : 1))} s`
  }
  const digits = ms >= 10 ? 0 : ms >= 1 ? 1 : 2
  return `${Number(ms.toFixed(digits))} ms`
}

/**
 * A span of hours as people read it: "45 min", "18 h", "7 d 12 h"; a dash when there's no value. Rounded, for a
 * figure said roughly: a full outage a target allows, when a budget runs out, when the agent asks again. How much
 * data something rests on, and how long the server has been up, are formatDataSpan's.
 */
export function formatHours(hours: number | null | undefined): string {
  return spanText(hours, Math.round)
}

/**
 * How much data something rests on, or how long the server has been up, as formatHours writes it but rounded down
 * at every unit, so it never says more than there is: 59 min 40 s is "59 min", 23 h 40 min "23 h", 9 d 23 h 40 min
 * "9 d 23 h".
 */
export function formatDataSpan(hours: number | null | undefined): string {
  return spanText(hours, Math.floor)
}

/**
 * Minutes under an hour, at least 1; whole hours under 48; then days and hours. The total is taken to its unit
 * before the days are split off, so a carry reads as the next unit, never "60 min" or "9 d 24 h".
 */
function spanText(hours: number | null | undefined, whole: (x: number) => number): string {
  if (hours == null || !Number.isFinite(hours) || hours < 0) return '—'
  const minutes = whole(hours * 60)
  if (minutes < 60) return `${Math.max(1, minutes)} min`
  const total = whole(hours)
  if (total < 48) return `${total} h`
  const days = Math.floor(total / 24)
  const rest = total - days * 24
  return rest > 0 ? `${days} d ${rest} h` : `${days} d`
}

/** Absolute timestamp: "Mar 24, 2:15 PM" */
export function formatTimestamp(iso: string): string {
  return dayjs(iso).format('MMM D, h:mm A')
}

/**
 * Full timestamp with seconds: "Mar 24, 2:15:30 PM"; a dash when there's no valid time,
 * never the current one (dayjs(undefined) is now).
 */
export function formatTimestampFull(iso: string | null | undefined): string {
  if (!iso) return '—'
  const at = dayjs(iso)
  return at.isValid() ? at.format('MMM D, h:mm:ss A') : '—'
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

/** A finite number as an exact fraction, [numerator, denominator]: a double is an integer over a power of 2. */
function exactly(x: number): [bigint, bigint] {
  let num = x
  let den = 1n
  // Doubling a double is exact, so this stops at the integer its binary fraction makes
  while (!Number.isInteger(num)) {
    num *= 2
    den *= 2n
  }
  return [BigInt(num), den]
}

/** What an SLI is of: its bad requests and its requests, and the SLI the API gives with them. */
export interface SliCounts {
  bad?: number | null
  total?: number | null
  sli?: number | null
}

/**
 * An SLI as the drill-down and the SLO page show it, the one helper for both, so the two never disagree for the same
 * window: from the counts it's of, the share of `total` requests that aren't `bad`, rounded once, half up, with exact
 * arithmetic on the counts themselves, a sampled count's fraction included, never from an SLI already rounded.
 * 12,159 bad of 797,314 is 98.4750048...%, "98.48%", where the API's six-place 0.98475, rounded again in
 * floating point, read "98.47%". Worded as formatPercent words a share: ">99.99%" and "<0.01%" where rounding would
 * make some bad requests a perfect 100%, or some good ones 0%; a dash with no requests. With no counts (a budget
 * measured before it kept them), the SLI the API gives, rounded once as formatPercent does.
 */
export function formatSli({ bad, total, sli }: SliCounts, digits = 2): string {
  if (bad == null || total == null || !Number.isFinite(bad) || !Number.isFinite(total)) return formatPercent(sli, digits)
  if (!(total > 0)) return '—'
  const step = 10 ** -digits
  if (bad <= 0) return `${(100).toFixed(digits)}%`
  if (bad >= total) return `${(0).toFixed(digits)}%`
  // (total − bad) ÷ total, times 100 and 10^digits, in whole numbers: bn/bd bad of tn/td
  const [bn, bd] = exactly(bad)
  const [tn, td] = exactly(total)
  const scale = 100n * 10n ** BigInt(digits)
  const num = (tn * bd - bn * td) * scale
  const den = tn * bd
  const units = num / den + (2n * (num % den) >= den ? 1n : 0n)
  if (units >= scale) return `>${(100 - step).toFixed(digits)}%`
  if (units <= 0n) return `<${step.toFixed(digits)}%`
  const ten = 10n ** BigInt(digits)
  const whole = (units / ten).toString()
  return digits > 0 ? `${whole}.${(units % ten).toString().padStart(digits, '0')}%` : `${whole}%`
}

/**
 * A 0–1 fraction as a percentage: "99.47%". It never rounds to 100% or 0%
 * unless it is exactly that (">99.99%", "<0.01%"): an SLI of 99.999% is not
 * perfect. A dash when there's no value.
 */
export function formatPercent(fraction: number | null | undefined, digits = 2): string {
  if (fraction == null || !Number.isFinite(fraction)) return '—'
  const text = (fraction * 100).toFixed(digits)
  const step = 10 ** -digits
  if (fraction > 0 && fraction < 1) {
    if (Number(text) >= 100) return `>${(100 - step).toFixed(digits)}%`
    if (Number(text) <= 0) return `<${step.toFixed(digits)}%`
  }
  // toFixed keeps the sign of a tiny negative ("-0.00")
  return `${Number(text) === 0 ? (0).toFixed(digits) : text}%`
}

/**
 * At most three significant figures and one decimal, with k, M and B:
 * "950", "12.4", "12.4k", "125k", "1.2M". Rounding that reaches the next
 * unit moves up to it (999,960 reads "1M", not "1000k").
 */
function compact(n: number): string {
  const units = ['', 'k', 'M', 'B']
  let abs = Math.abs(n)
  let unit = 0
  while (abs >= 999.95 && unit < units.length - 1) {
    abs /= 1000
    unit += 1
  }
  const text = abs >= 99.95 ? abs.toFixed(0) : String(Number(abs.toFixed(1)))
  return `${n < 0 ? '-' : ''}${text}${units[unit]}`
}

/** A count: "950", "12.4k", "1.2M"; a dash when there's no value. */
export function formatCount(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n)) return '—'
  return compact(Math.round(n))
}

/** A count in full, for one a reader checks against another: "402", "1,812", "48,210"; a dash when there's no value. */
export function formatWhole(n: number | null | undefined): string {
  if (n == null || !Number.isFinite(n)) return '—'
  return (Math.round(n) || 0).toLocaleString('en-GB')
}

/** A count and what it counts: "1 service", "3 SLOs", "12.4k spans". */
export function formatCountOf(n: number, one: string, many = `${one}s`): string {
  return `${formatCount(n)} ${n === 1 ? one : many}`
}

/**
 * Names in a sentence: "checkout", "checkout and search", "a, b, c and 12 more".
 * `total` is how many there are when `names` is a capped list (the server sends
 * ten), so "and N more" counts them all.
 */
export function formatNames(names: string[], { max = 3, total = names.length }: { max?: number; total?: number } = {}): string {
  const shown = names.slice(0, max)
  const more = Math.max(0, total - shown.length)
  if (more > 0) return shown.length ? `${shown.join(', ')} and ${formatCount(more)} more` : formatCountOf(more, 'more', 'more')
  if (shown.length <= 1) return shown.join('')
  return `${shown.slice(0, -1).join(', ')} and ${shown[shown.length - 1]}`
}

/**
 * Requests or errors per unit of time, from a per-second rate, in the unit that
 * reads best: "1.2k/s", "12.4/s", "3.2/min" under one a second, "4.5/h" under
 * one a minute. The label around it says what's counted.
 */
export function formatRate(perSecond: number | null | undefined): string {
  if (perSecond == null || !Number.isFinite(perSecond) || perSecond < 0) return '—'
  if (perSecond === 0) return '0/s'
  if (perSecond >= 1) return `${compact(perSecond)}/s`
  if (perSecond * 60 >= 1) return `${compact(perSecond * 60)}/min`
  const perHour = perSecond * 3600
  return perHour >= 0.05 ? `${compact(perHour)}/h` : '<0.1/h'
}

/**
 * Under this many requests in a range, a request figure is a count, not a rate: one request
 * in seven minutes isn't 8.6 an hour. The backend's MIN_JUDGED_REQUESTS
 * (platform/service_summary.py), under which a service with no failed request gets no health score.
 */
export const MIN_RATE_REQUESTS = 50

/**
 * Requests over a range (a service's, or the calls on an edge): the count when too few to be a
 * rate ("1 request", "3 requests"), else the rate (formatRate). The rate alone when the count is unknown.
 */
export function formatRequests(perSecond: number | null | undefined, requests: number | null | undefined): string {
  // Sampling weights can sum to a fraction: whole requests meet the threshold, as they're shown
  const count = requests != null && Number.isFinite(requests) && requests >= 0 ? Math.round(requests) : null
  if (count != null && count < MIN_RATE_REQUESTS) return formatCountOf(count, 'request')
  return formatRate(perSecond)
}

/**
 * A burn rate, as a multiple of the rate that spends the budget exactly over
 * its window: "0.17×", "1.03×", "6.2×", "12×". A dash when there's no value.
 */
export function formatBurn(rate: number | null | undefined): string {
  if (rate == null || !Number.isFinite(rate) || rate < 0) return '—'
  if (rate === 0) return '0×'
  if (rate < 0.005) return '<0.01×'
  const digits = rate >= 9.95 ? 0 : rate >= 2 ? 1 : 2
  return `${Number(rate.toFixed(digits))}×`
}

/**
 * When something happened, for "since when" lines: relative, then the local
 * clock time. "3 min ago · 14:02", "5 h ago · 09:15", "yesterday · 09:15",
 * "21 Oct · 14:02", and "21 Oct 2025" for another year. Future times read
 * "in 5 min · 14:02", "tomorrow · 09:00". A dash when there's no valid time.
 */
export function formatWhen(iso: string | null | undefined, now: Date = new Date()): string {
  if (!iso) return '—'
  const then = dayjs(iso)
  if (!then.isValid()) return '—'
  const at = dayjs(now)
  const clock = then.format('HH:mm')
  const minutes = Math.floor(Math.abs(at.diff(then)) / 60_000)
  const future = then.isAfter(at)
  if (minutes < 1) return `just now · ${clock}`
  if (minutes < 60) return future ? `in ${minutes} min · ${clock}` : `${minutes} min ago · ${clock}`
  if (then.isSame(at, 'day')) {
    const hours = Math.floor(minutes / 60)
    return future ? `in ${hours} h · ${clock}` : `${hours} h ago · ${clock}`
  }
  if (then.isSame(at.subtract(1, 'day'), 'day')) return `yesterday · ${clock}`
  if (then.isSame(at.add(1, 'day'), 'day')) return `tomorrow · ${clock}`
  if (then.isSame(at, 'year')) return `${then.format('D MMM')} · ${clock}`
  return then.format('D MMM YYYY')
}

/** A moment by its date and clock, never "ago": "3 Nov, 02:00", or "3 Nov 2025, 02:00" in another year. */
export function formatAt(iso: string | null | undefined, now: Date = new Date()): string {
  if (!iso) return '—'
  const then = dayjs(iso)
  if (!then.isValid()) return '—'
  return `${then.format(then.isSame(dayjs(now), 'year') ? 'D MMM' : 'D MMM YYYY')}, ${then.format('HH:mm')}`
}

/** "3 Nov, 02:00 to 04:00": the day said once when both ends are on it. */
export function formatAtSpan(start: string, end: string, now: Date = new Date()): string {
  const sameDay = dayjs(start).isValid() && dayjs(start).isSame(dayjs(end), 'day')
  return `${formatAt(start, now)} to ${sameDay ? dayjs(end).format('HH:mm') : formatAt(end, now)}`
}

/** A day as the heading of a dated list: "Today · Thu 29 Oct", "Yesterday · Wed 28 Oct", "Mon 26 Oct". */
export function formatDayHeading(iso: string | null | undefined, now: Date = new Date()): string {
  if (!iso) return '—'
  const day = dayjs(iso)
  if (!day.isValid()) return '—'
  const at = dayjs(now)
  const base = day.format(day.isSame(at, 'year') ? 'ddd D MMM' : 'ddd D MMM YYYY')
  if (day.isSame(at, 'day')) return `Today · ${base}`
  if (day.isSame(at.subtract(1, 'day'), 'day')) return `Yesterday · ${base}`
  return base
}

/**
 * When a status began, for "since when" next to a status: "since 13:42 (47 min)",
 * "since yesterday 09:15 (29 h)", "since 21 Oct, 14:02 (8 days)". A dash when there's
 * no valid time.
 */
export function formatSince(iso: string | null | undefined, now: Date = new Date()): string {
  if (!iso) return '—'
  const then = dayjs(iso)
  if (!then.isValid()) return '—'
  const at = dayjs(now)
  const clock = then.format('HH:mm')
  const when = then.isSame(at, 'day')
    ? clock
    : then.isSame(at.subtract(1, 'day'), 'day')
      ? `yesterday ${clock}`
      : then.isSame(at, 'year')
        ? `${then.format('D MMM')}, ${clock}`
        : then.format('D MMM YYYY')
  const minutes = Math.max(0, Math.round(at.diff(then) / 60_000))
  const hours = Math.round(minutes / 60)
  const ago = minutes < 60 ? `${minutes} min` : hours < 48 ? `${hours} h` : `${Math.round(hours / 24)} days`
  return `since ${when} (${ago})`
}

/** "4.5 days", "1 day", "18 hours", "40 minutes": how much history there is. */
function historyAmount(ms: number): { amount: string; unit: string; days: number } {
  const hours = ms / 3_600_000
  if (hours < 1) {
    const minutes = Math.max(1, Math.round(ms / 60_000))
    return { amount: String(minutes), unit: minutes === 1 ? 'minute' : 'minutes', days: 0 }
  }
  if (Math.round(hours) < 24) {
    const whole = Math.round(hours)
    return { amount: String(whole), unit: whole === 1 ? 'hour' : 'hours', days: 0 }
  }
  const days = hours / 24
  const rounded = Number(days.toFixed(days >= 9.95 ? 0 : 1))
  return { amount: String(rounded), unit: rounded === 1 ? 'day' : 'days', days: rounded }
}

/**
 * How much history there is and where it starts: "4.5 days, since 23 Oct", and
 * "334 days, since 2 Dec 2025" from another year. Null when there's no valid time.
 */
export function formatHistorySpan(iso: string | null | undefined, now: Date = new Date()): string | null {
  if (!iso) return null
  const from = dayjs(iso)
  if (!from.isValid()) return null
  const { amount, unit } = historyAmount(Math.max(0, now.getTime() - from.valueOf()))
  return `${amount} ${unit}, since ${from.format(from.isSame(dayjs(now), 'year') ? 'D MMM' : 'D MMM YYYY')}`
}

export interface CoverageLine {
  /** "Measured over the last 4.5 of 30 days" */
  text: string
  /** Why, for the tooltip: what the store holds and what isn't counted. */
  explanation: string
}

/** A budget cell's short units: "18 h of 30 d", "15 min of 7 d". */
const SHORT_UNIT: Record<string, string> = { minute: 'min', minutes: 'min', hour: 'h', hours: 'h' }

/**
 * How much history there is and the share of the window it is, in words and in a budget cell's short units,
 * or null when it covers the whole window.
 */
function coverage(coveredFromIso: string | null | undefined, windowDays: number, now: Date) {
  if (!coveredFromIso) return null
  const from = new Date(coveredFromIso).getTime()
  if (Number.isNaN(from)) return null
  const { amount, unit, days } = historyAmount(Math.max(0, now.getTime() - from))
  // As rounded for reading, it covers the whole window: nothing to say
  if (days >= windowDays) return null
  const of = `of ${windowDays} ${windowDays === 1 ? 'day' : 'days'}`
  // "4.5 of 30 days" shares the unit; "18 hours of 30 days" needs its own
  return {
    amount,
    unit,
    share: days > 0 ? `${amount} ${of}` : `${amount} ${unit} ${of}`,
    short: days > 0 ? `${amount} of ${windowDays} d` : `${amount} ${SHORT_UNIT[unit]} of ${windowDays} d`,
  }
}

/**
 * The coverage line for a budget measured over less than its window, because
 * the telemetry store's history starts inside it (`covered_from`). Null when
 * the history covers the whole window.
 */
export function formatCoverage(
  coveredFromIso: string | null | undefined,
  windowDays: number,
  now: Date = new Date(),
): CoverageLine | null {
  const covered = coverage(coveredFromIso, windowDays, now)
  if (!covered) return null
  const { amount, unit, share } = covered
  return {
    text: `Measured over the last ${share}`,
    explanation: `The telemetry store holds ${amount} ${unit} of history for this SLO. Older requests aren't counted.`,
  }
}

/**
 * How much of its window a budget covers, as the coverage line says it: "1.1 of 30 days",
 * "18 hours of 30 days". Null when it covers the whole window, or has no valid start. The
 * agents' messages say it the same way (backend platform/slo/windows.py, coverage_span);
 * both read the same cases (`__tests__/coverage-span-cases.json`).
 */
export function coverageSpan(
  coveredFromIso: string | null | undefined,
  windowDays: number,
  now: Date = new Date(),
): string | null {
  return coverage(coveredFromIso, windowDays, now)?.share ?? null
}

/**
 * That span in a budget cell's short units: "1.1 of 30 d", "18 h of 30 d", "15 min of 7 d". Null when it
 * covers the whole window, or has no valid start. Its cases are in the same table as `coverageSpan`'s.
 */
export function coverageSpanShort(
  coveredFromIso: string | null | undefined,
  windowDays: number,
  now: Date = new Date(),
): string | null {
  return coverage(coveredFromIso, windowDays, now)?.short ?? null
}

/**
 * What follows "{left} left" when that budget covers less than its SLO's window:
 * " (measured over 1.1 of 30 days)", as the agents' messages have it; '' over the whole window.
 */
export function measuredOver(
  coveredFromIso: string | null | undefined,
  windowDays: number,
  now: Date = new Date(),
): string {
  const span = coverageSpan(coveredFromIso, windowDays, now)
  return span ? ` (measured over ${span})` : ''
}

/** A server's sentence as written, ending in a stop: it may come with one or without. */
export function asSentence(text: string): string {
  return /[.!?:]$/.test(text) ? text : `${text}.`
}
