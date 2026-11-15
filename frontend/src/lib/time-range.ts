import dayjs from 'dayjs'

/**
 * The app-wide time range: the grammar the API takes (backend platform/time_range.py)
 * and what people type into the time control. Pure: everything that reads the clock
 * takes `now`, so the tests pin it.
 *
 *   params ──▶ now, now-<n>m|h|d, or ISO 8601 (naive means UTC, as on the server)
 *   typed ───▶ 15m, 3h, 2d, 90d · Oct 20 - Oct 22 · Oct 20–22 · Oct 20 (local days)
 *   rules ───▶ from < to, at most 90 days, to no later than now (a minute of clock skew)
 */

export const MINUTE = 60_000
export const HOUR = 60 * MINUTE
export const DAY = 24 * HOUR
export const MAX_RANGE_MS = 90 * DAY
/** Traces and spans are looked up over at most this: raw spans aren't kept longer. */
export const MAX_TRACE_RANGE_MS = 7 * DAY
/** How far past this browser's clock a range may end: the server's clock can be a little ahead of it. */
export const CLOCK_SKEW_MS = MINUTE

export const NOW = 'now'
/** A page with no default of its own shows the last hour, as the API does. */
export const DEFAULT_FROM = 'now-1h'

export interface Preset {
  from: string
  label: string
  /** What you'd type for it, shown beside the label. */
  shortcut: string
  ms: number
}

export const PRESETS: Preset[] = [
  { from: 'now-15m', shortcut: '15m', label: 'Last 15 minutes', ms: 15 * MINUTE },
  { from: 'now-1h', shortcut: '1h', label: 'Last 1 hour', ms: HOUR },
  { from: 'now-6h', shortcut: '6h', label: 'Last 6 hours', ms: 6 * HOUR },
  { from: 'now-24h', shortcut: '24h', label: 'Last 24 hours', ms: DAY },
  { from: 'now-7d', shortcut: '7d', label: 'Last 7 days', ms: 7 * DAY },
  { from: 'now-30d', shortcut: '30d', label: 'Last 30 days', ms: 30 * DAY },
  // The API's maximum
  { from: 'now-90d', shortcut: '90d', label: 'Last 90 days', ms: 90 * DAY },
]

export const TYPING_HINT = 'Try 15m, 3h, 2d, or Oct 20 - Oct 22.'

/**
 * A page's own list for the time control, in place of PRESETS: the Report offers
 * Last 7 days, Last 30 days and Last week. `range` reads the clock, so "Last week"
 * stays the week before this one.
 */
export interface PagePreset {
  label: string
  /** Beside the label, as a preset's shortcut is: "7d", "Mon–Sun". */
  hint: string
  range: (now: Date) => { from: string; to: string }
}

/** One of PRESETS as a page's choice: it ends now. */
export function pagePreset(from: string): PagePreset {
  const preset = PRESETS.find(p => p.from === from)
  if (!preset) throw new Error(`${from} isn't one of the presets`)
  return { label: preset.label, hint: preset.shortcut, range: () => ({ from: preset.from, to: NOW }) }
}

/**
 * Monday to Monday of the last whole week, in UTC, as bare dates (the API reads a date
 * as midnight UTC, and the Report's days are UTC days). `to` is exclusive: Sunday counts.
 */
export function lastWeekUtc(now: Date): { from: string; to: string } {
  const today = Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), now.getUTCDate())
  const sinceMonday = (now.getUTCDay() + 6) % 7
  const thisMonday = today - sinceMonday * DAY
  const date = (ms: number) => new Date(ms).toISOString().slice(0, 10)
  return { from: date(thisMonday - 7 * DAY), to: date(thisMonday) }
}

/** The page preset a range is: relative ones by duration (1d is 24h), others exactly. */
export function pagePresetFor(presets: readonly PagePreset[], from: string, to: string, now: Date): PagePreset | null {
  const fromOffset = relativeOffset(from)
  return presets.find(p => {
    const r = p.range(now)
    const rOffset = relativeOffset(r.from)
    if (rOffset != null && relativeOffset(r.to) === 0) return fromOffset === rOffset && relativeOffset(to) === 0
    return r.from === from && r.to === to
  }) ?? null
}

const RELATIVE = /^now(?:-(\d+)([mhd]))?$/
const UNIT_MS: Record<string, number> = { m: MINUTE, h: HOUR, d: DAY }

/** How far before now a relative param points, in ms: 0 for `now`, null for an ISO time. */
export function relativeOffset(value: string): number | null {
  const m = RELATIVE.exec(value.trim())
  if (!m) return null
  return m[1] ? Number(m[1]) * UNIT_MS[m[2]!]! : 0
}

// A date, optionally a time, and a zone only with a time: what Python's fromisoformat reads
const ISO = /^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:?\d{2})?)?$/i
const ZONE = /(?:Z|[+-]\d{2}:?\d{2})$/i

/** One `from` or `to` param as an instant, or null when the API wouldn't read it. */
export function parseTimeParam(value: string, now: Date): Date | null {
  const text = value.trim()
  const offset = relativeOffset(text)
  if (offset != null) return new Date(now.getTime() - offset)
  if (!ISO.test(text)) return null
  let iso = text.replace(' ', 'T')
  if (iso.includes('T')) {
    // Naive means UTC on the server; JavaScript would read it as local time
    if (!ZONE.test(iso)) iso += 'Z'
    else iso = iso.replace(/([+-]\d{2})(\d{2})$/, '$1:$2')
  }
  const ms = Date.parse(iso)
  return Number.isNaN(ms) ? null : new Date(ms)
}

export interface ResolvedRange {
  start: Date
  end: Date
}

export function resolveRange(from: string, to: string, now: Date): ResolvedRange | null {
  const start = parseTimeParam(from, now)
  const end = parseTimeParam(to, now)
  return start && end ? { start, end } : null
}

/** Why the API would refuse [start, end), in plain English; null when it's fine. */
export function rangeError(start: Date, end: Date, now: Date): string | null {
  if (start.getTime() > now.getTime()) return 'That range starts in the future.'
  if (end.getTime() > now.getTime() + CLOCK_SKEW_MS) return 'That range ends in the future.'
  if (start.getTime() >= end.getTime()) return 'The start has to be before the end.'
  if (end.getTime() - start.getTime() > MAX_RANGE_MS) return 'A range covers at most 90 days.'
  return null
}

/** The error for a pair of params, or null when the API takes them. */
export function paramsError(from: string, to: string, now: Date): string | null {
  const r = resolveRange(from, to, now)
  if (!r) return TYPING_HINT
  return rangeError(r.start, r.end, now)
}

/** Why a page that looks at most `maxMs` back refuses a pair of params; null when it fits. */
export function rangeOverPageLimit(from: string, to: string, maxMs: number, now: Date): string | null {
  const r = resolveRange(from, to, now)
  if (!r || r.end.getTime() - r.start.getTime() <= maxMs) return null
  return `This page covers at most ${Math.round(maxMs / DAY)} days.`
}

/**
 * The range, its start moved up so it covers at most `maxMs` and still ends where it did:
 * now-30d to now becomes now-7d to now.
 */
export function capRange(from: string, to: string, maxMs: number, now: Date): { from: string; to: string } {
  const r = resolveRange(from, to, now)
  if (!r || r.end.getTime() - r.start.getTime() <= maxMs) return { from, to }
  const offset = relativeOffset(to)
  return { from: offset == null ? toParam(new Date(r.end.getTime() - maxMs)) : relativeFrom(offset + maxMs), to }
}

/**
 * The range a page shows: the URL's when it names a valid one, else the page's
 * default (ending now). A URL with only `from` ends now, as on the server.
 */
export function effectiveRange(
  fromParam: string | null,
  toParam: string | null,
  defaultFrom: string,
  now: Date,
): { from: string; to: string; fromUrl: boolean } {
  const from = fromParam?.trim()
  const to = toParam?.trim() || NOW
  if (from && !paramsError(from, to, now)) return { from, to, fromUrl: true }
  const fallback = paramsError(defaultFrom, NOW, now) ? DEFAULT_FROM : defaultFrom
  return { from: fallback, to: NOW, fromUrl: false }
}

/**
 * An instant as a param: ISO 8601 in UTC, to the second ("2026-11-15T09:00:00Z"), whatever this browser's time zone,
 * so every range a link carries reads the same. Params with an offset ("+05:30") still read (parseTimeParam).
 */
export function toParam(d: Date): string {
  return d.toISOString().replace(/\.\d{3}Z$/, 'Z')
}

/** A range with its relative ends resolved against `now`, for a link that opens the same range later (Copy link). */
export function absoluteParams(from: string, to: string, now: Date): { from: string; to: string } {
  const abs = (v: string) => {
    const offset = relativeOffset(v)
    return offset == null ? v : toParam(new Date(now.getTime() - offset))
  }
  return { from: abs(from), to: abs(to) }
}

/** The preset a range is, compared by duration so 1d and 24h are the same. */
export function presetFor(from: string, to: string): Preset | null {
  if (relativeOffset(to) !== 0) return null
  const offset = relativeOffset(from)
  return PRESETS.find(p => p.ms === offset) ?? null
}

/** The range in a few characters, for a phone's top bar: "6h" while live, else "Range". */
export function shortRangeLabel(from: string, to: string): string {
  if (relativeOffset(to) !== 0) return 'Range'
  const offset = relativeOffset(from)
  return offset == null ? 'Range' : relativeFrom(offset).replace(/^now-/, '')
}

/** A duration back from now as a param: a preset's own spelling when it is one. */
export function relativeFrom(ms: number): string {
  const preset = PRESETS.find(p => p.ms === ms)
  if (preset) return preset.from
  const minutes = Math.max(1, Math.round(ms / MINUTE))
  if (minutes % (24 * 60) === 0) return `now-${minutes / (24 * 60)}d`
  if (minutes % 60 === 0) return `now-${minutes / 60}h`
  return `now-${minutes}m`
}

function plural(n: number, unit: string): string {
  return `${n} ${unit}${n === 1 ? '' : 's'}`
}

/** 3 hours, 2 days, 45 minutes: the largest unit that divides the duration. */
function describeDuration(ms: number): string {
  if (ms % DAY === 0) return plural(ms / DAY, 'day')
  if (ms % HOUR === 0) return plural(ms / HOUR, 'hour')
  return plural(Math.round(ms / MINUTE), 'minute')
}

function isMidnight(d: dayjs.Dayjs): boolean {
  return d.hour() === 0 && d.minute() === 0 && d.second() === 0 && d.millisecond() === 0
}

/**
 * Oct 20 – Oct 22 for whole local days (the end is exclusive, so Oct 22 runs to
 * midnight); Oct 20, 14:00 – 16:30 within a day; Oct 20, 14:00 – Oct 21, 09:00 across
 * days. A year shows only when it isn't this one.
 */
export function absoluteLabel(start: Date, end: Date, now: Date): string {
  const s = dayjs(start)
  const e = dayjs(end)
  const thisYear = dayjs(now).year()
  const day = (d: dayjs.Dayjs) => d.format(d.year() === thisYear ? 'MMM D' : 'MMM D, YYYY')

  if (isMidnight(s) && isMidnight(e) && e.isAfter(s)) {
    const last = e.subtract(1, 'day')
    if (last.isSame(s, 'day')) return day(s)
    if (s.year() !== last.year()) return `${s.format('MMM D, YYYY')} – ${last.format('MMM D, YYYY')}`
    return `${s.format('MMM D')} – ${day(last)}`
  }
  if (s.isSame(e, 'day')) return `${day(s)}, ${s.format('HH:mm')} – ${e.format('HH:mm')}`
  return `${day(s)}, ${s.format('HH:mm')} – ${day(e)}, ${e.format('HH:mm')}`
}

const BARE_DATE = /^\d{4}-\d{2}-\d{2}$/

/**
 * "Oct 19 – Oct 25 UTC" for a range given as bare dates, which the API reads as UTC
 * midnights (the Report's "Last week"): in local time it would start at 05:30 in India.
 */
function utcDaysLabel(from: string, to: string, now: Date): string {
  const start = Date.parse(`${from}T00:00:00Z`)
  const last = Date.parse(`${to}T00:00:00Z`) - DAY
  const year = (ms: number) => new Date(ms).getUTCFullYear()
  const day = (ms: number) => new Intl.DateTimeFormat('en-US', {
    month: 'short', day: 'numeric', timeZone: 'UTC', ...(year(ms) !== now.getUTCFullYear() ? { year: 'numeric' } : {}),
  }).format(new Date(ms))
  return last <= start ? `${day(start)} UTC` : `${day(start)} – ${day(last)} UTC`
}

/** What the control's button says: Last 1 hour, Last 3 hours, Oct 20 – Oct 22. */
export function rangeLabel(from: string, to: string, now: Date): string {
  if (BARE_DATE.test(from.trim()) && BARE_DATE.test(to.trim())) return utcDaysLabel(from.trim(), to.trim(), now)
  const fromOffset = relativeOffset(from)
  const toOffset = relativeOffset(to)
  if (fromOffset != null && toOffset === 0) {
    return presetFor(from, to)?.label ?? `Last ${describeDuration(fromOffset)}`
  }
  if (fromOffset != null && toOffset != null) {
    return `${describeDuration(fromOffset)} ago – ${describeDuration(toOffset)} ago`
  }
  const r = resolveRange(from, to, now)
  if (!r) return `${from} – ${to}`
  if (toOffset === 0) {
    const s = dayjs(r.start)
    const fmt = s.year() === dayjs(now).year() ? 'MMM D' : 'MMM D, YYYY'
    return `Since ${s.format(isMidnight(s) ? fmt : `${fmt}, HH:mm`)}`
  }
  return absoluteLabel(r.start, r.end, now)
}

// ─── What people type ───

const UNITS: Record<string, 'm' | 'h' | 'd' | 'w'> = {
  m: 'm', min: 'm', mins: 'm', minute: 'm', minutes: 'm',
  h: 'h', hr: 'h', hrs: 'h', hour: 'h', hours: 'h',
  d: 'd', day: 'd', days: 'd',
  w: 'w', wk: 'w', wks: 'w', week: 'w', weeks: 'w',
}
const TYPED_RELATIVE = /^(last\s+)?(\d+)?\s*([a-z]+)$/

const MONTHS = ['january', 'february', 'march', 'april', 'may', 'june', 'july', 'august', 'september', 'october', 'november', 'december']
const SEPARATOR = /\s*(?:–|—|-|\bto\b)\s*/
// Oct 20 · Oct 20, 2025 · Oct 20 14:00 · Oct 20, 2025, 14:00
const DATE = /^([a-z]+)\.?\s*(\d{1,2})(?:(?:,\s*|\s+)(\d{4}))?(?:(?:,\s*|\s+)(\d{1,2}):(\d{2}))?$/
const TIME = /^(\d{1,2}):(\d{2})$/
const DAY_ONLY = /^(\d{1,2})(?:(?:,\s*|\s+)(\d{4}))?$/

interface TypedDate {
  month?: number
  day?: number
  year?: number
  time?: [number, number]
}

function monthIndex(word: string): number | null {
  if (word.length < 3) return null
  const i = MONTHS.findIndex(m => m.startsWith(word) || (word === 'sept' && m === 'september'))
  return i < 0 ? null : i
}

function readTime(h: string | undefined, m: string | undefined): [number, number] | undefined | null {
  if (h == null || m == null) return undefined
  const hours = Number(h)
  const minutes = Number(m)
  return hours < 24 && minutes < 60 ? [hours, minutes] : null
}

function readDate(text: string): TypedDate | null {
  const m = DATE.exec(text)
  if (!m) return null
  const month = monthIndex(m[1]!)
  const time = readTime(m[4], m[5])
  if (month == null || time === null) return null
  return { month, day: Number(m[2]), year: m[3] ? Number(m[3]) : undefined, time }
}

function readEnd(text: string): TypedDate | null {
  const t = TIME.exec(text)
  if (t) {
    const time = readTime(t[1], t[2])
    return time ? { time } : null
  }
  const d = DAY_ONLY.exec(text)
  if (d) return { day: Number(d[1]), year: d[2] ? Number(d[2]) : undefined }
  return readDate(text)
}

/** A local date, or null when the day doesn't exist (Feb 30). */
function localDate(year: number, month: number, day: number, time?: [number, number]): Date | null {
  const d = new Date(year, month, day, time?.[0] ?? 0, time?.[1] ?? 0)
  return d.getFullYear() === year && d.getMonth() === month && d.getDate() === day ? d : null
}

const before = (m1: number, d1: number, m2: number, d2: number) => m1 < m2 || (m1 === m2 && d1 < d2)

function typedRelative(text: string): { from: string; to: string } | null {
  const direct = relativeOffset(text)
  if (direct != null) return direct > 0 ? { from: text, to: NOW } : null
  const m = TYPED_RELATIVE.exec(text)
  const unit = m && UNITS[m[3]!]
  if (!m || !unit || (!m[1] && !m[2])) return null
  const n = m[2] ? Number(m[2]) : 1
  if (n <= 0) return null
  return unit === 'w' ? { from: `now-${n * 7}d`, to: NOW } : { from: `now-${n}${unit}`, to: NOW }
}

/**
 * What someone typed, as params, or null when it isn't a range we read:
 *
 *   15m, 3h, 2d, 90d, 2w, last 3 hours  ──▶ now-<x> to now (live)
 *   Oct 20 - Oct 22, Oct 20–22, Oct 20  ──▶ whole local days, as ISO
 *   Oct 20, 14:00 – 16:30               ──▶ the labels read back
 *
 * Without a year a date is the latest one not in the future. A range that runs past
 * now ends now. Whether the API takes the result is paramsError's job.
 */
export function parseTypedRange(input: string, now: Date): { from: string; to: string } | null {
  const text = input.trim().toLowerCase().replace(/\s+/g, ' ')
  if (!text) return null
  const relative = typedRelative(text)
  if (relative) return relative

  const parts = text.split(SEPARATOR)
  if (parts.length > 2) return null
  const first = readDate(parts[0]!)
  const second = parts[1] != null ? readEnd(parts[1]) : null
  if (!first || (parts[1] != null && !second)) return null
  // A single date names a whole day, not an instant
  if (!second && first.time) return null

  const m1 = first.month!
  const d1 = first.day!
  const m2 = second?.month ?? m1
  const d2 = second?.day ?? d1
  let y1 = first.year
  let y2 = second?.year
  if (y1 == null && y2 != null) y1 = before(m2, d2, m1, d1) ? y2 - 1 : y2
  if (y1 == null) {
    y1 = now.getFullYear()
    const thatDay = localDate(y1, m1, d1)
    if (thatDay && thatDay.getTime() > now.getTime()) y1 -= 1
  }
  if (y2 == null) y2 = before(m2, d2, m1, d1) ? y1 + 1 : y1

  const start = localDate(y1, m1, d1, first.time)
  // An end with a time is that instant; an end day runs to the next midnight
  const endAt = localDate(y2, m2, d2, second?.time)
  if (!start || !endAt) return null
  let end = second?.time ? endAt : dayjs(endAt).add(1, 'day').toDate()

  if (end.getTime() > now.getTime() && start.getTime() < now.getTime()) end = now
  return { from: toParam(start), to: toParam(end) }
}
