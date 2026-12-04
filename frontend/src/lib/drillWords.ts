/**
 * The chart drill-down's words, in one place.
 *
 * The approved designs' words (14, 15 and 19 Nov), for the panel, for the limits the API finds and for the Traces
 * page Open in Traces lands on, and the answers approved for the words they left open, are used as they are.
 */
import dayjs from 'dayjs'
import { formatWhole } from './format'

const MINUTE = 60_000
const HOUR = 60 * MINUTE
const DAY = 24 * HOUR

/**
 * A no-break space (U+00A0). The drill's words put it between day and month, date and time, and a number and its
 * unit, so "12 Nov 20:00" and "4 h" never split at the end of a line. The spaces around an en dash stay breakable.
 */
export const NBSP = '\u00a0'
/**
 * A number and its unit as main's formatters write them, kept together where the panel puts them in its words:
 * formatMs's "1.2 s" and "<0.01 ms", thresholdText's "800 ms". Words without a number ("the threshold") stay as
 * they are, and main's formatters and pages are unchanged.
 */
export const withUnit = (text: string) => text.replace(/(\d) (?=[^\d\s])/g, `$1${NBSP}`)
/** A date in the drill's words, as dayjs formats it: "12 Nov", kept together. */
export const DATE_FORMAT = `D${NBSP}MMM`
/** A date and time in the drill's words, `clock` dayjs's format for the time: "12 Nov 14:30", kept together. */
export const datedFormat = (clock: string) => `${DATE_FORMAT}${NBSP}${clock}`

// --- The chart ---

/** Said after the chart's own name when it takes focus. */
export const CHART_KEYS = 'Arrow keys move between buckets, Shift and an arrow picks a range, Enter shows details'

/** A range's size in the live region: "12 Nov 14:15 – 15:00, 3 buckets, 897 errors". */
export const bucketCount = (n: number) => `${n} buckets`

/** After the description of a chart with a panel: "15 min buckets · click or drag for details". */
export const CLICK_FOR_DETAILS = 'click or drag for details'
/** The same on a touch screen, where a drag scrolls. */
export const TAP_FOR_DETAILS = 'tap for details'

// --- The panel ---

/** The panel's top line: "Errors · POST /payments availability". */
export const panelTitle = (chart: string, subject: string) => `${chart} · ${subject}`
/** The header's buttons, named for screen readers. */
export const EARLIER = 'Earlier'
export const LATER = 'Later'
export const CLOSE = 'Close'
/** The footer. */
export const OPEN_IN_TRACES = 'Open in Traces'
export const ZOOM_PAGE = 'Zoom page to this'
export const COPY_LINK = 'Copy link'
/** The toast after Copy link. */
export const LINK_COPIED = 'Link copied'
/**
 * What Copy link copies, as the app's own copy toast names it when the copy fails (clipboard.ts's
 * copyWithToast, "Couldn't copy the {what}"): "Couldn't copy the link".
 */
export const LINK_WHAT = 'link'

// --- A length: "14:15 – 15:00 · 45 min", "14:00 – 15:30 · 1 h 30 min", "14 Aug – 11 Nov · 90 days", "within 6 h" ---

// Each number is kept with its unit (NBSP), and "1 h 30 min" kept whole, as a date is with its time

/** "45 min", as the approved design has it. */
const minutes = (n: number) => `${n}${NBSP}min`
/** "3 h", as the charts name their steps ("1 h buckets"). */
const hours = (n: number) => `${n}${NBSP}h`
/** "1 h 30 min": whole hours, then the minutes past them. */
const hoursAndMinutes = (h: number, m: number) => `${hours(h)}${NBSP}${minutes(m)}`
/** "9 days", as a long range has it: "3 Nov 12:00 – 12 Nov 12:00 · 9 days". */
const days = (n: number) => `${n}${NBSP}days`

/**
 * A length, in one set of words wherever the panel gives one: a range's beside the panel's heading and on
 * the band while it's picked (days by their dates included), and the long window of an earlier alert.
 * Nothing rounded, at any length: minutes under an hour ("45 min"); whole hours ("2 h", "49 h"); hours and
 * minutes otherwise ("1 h 30 min", "30 h 15 min", "48 h 15 min"); whole days from 2 days ("2 days",
 * "90 days"). Null under a minute or off a whole minute: no chart that picks has steps that small, and no
 * burn-rate alert has a window that isn't whole hours. How long traces are kept has its own words (keptFor).
 */
export function lengthWords(ms: number): string | null {
  if (!Number.isFinite(ms) || ms < MINUTE || ms % MINUTE) return null
  if (ms < HOUR) return minutes(ms / MINUTE)
  if (ms >= 2 * DAY && ms % DAY === 0) return days(ms / DAY)
  const h = Math.floor(ms / HOUR)
  const m = (ms % HOUR) / MINUTE
  return m ? hoursAndMinutes(h, m) : hours(h)
}

/**
 * A range's length after its ends, as the panel's header, its live region and the band's label give it: "· 45 min",
 * the dot kept with the length (NBSP), so they move to a new line together. The space before the dot stays a plain
 * one, as do the spaces around the en dash.
 */
export const afterEnds = (length: string) => `·${NBSP}${length}`

/**
 * Days by their first and last, as By time names a bar of days and the panel's header a range of them, when they're
 * whole local days (wholeDays): what the two share is written once, "6 – 7 Nov", "31 Oct – 1 Nov", "14 Aug – 11 Nov",
 * and one day alone, "7 Nov". `date` is the format a day takes: the drill's, kept together, by default.
 */
export function daySpan(firstDay: number, lastDay: number, date = DATE_FORMAT): string {
  const first = dayjs(firstDay)
  const last = dayjs(lastDay)
  if (last.isSame(first, 'day')) return first.format(date)
  return `${first.format(last.isSame(first, 'month') ? 'D' : date)} – ${last.format(date)}`
}

// --- The panel's sections ---

/** What a selection is in the panel's words: one bucket, or a range of them. */
export type SelectionUnit = 'bucket' | 'range'

/**
 * How the panel names what the SLO counts against it: the chart's words, never the SLO's own noun. An
 * availability SLO's are errors; a latency SLO's are requests over its threshold ("Over 300 ms"), which the
 * panel gives kept with its unit (withUnit).
 */
export interface BadWords {
  /** The figures' first cell: "Errors", "Over 300 ms". */
  cell: string
  /** A number of them, in full: "30 errors", "1 error", "12 over 300 ms". */
  count: (n: number) => string
  /** The list's heading: "The errors", "The slow requests". */
  list: string
  /** In a sentence: "errors", "slow requests". */
  noun: string
  /** The list with nothing in it: "No errors in this bucket.", "No requests over 300 ms in this bucket." */
  none: (unit: SelectionUnit) => string
}

export function badWords(latency: boolean, threshold: string): BadWords {
  return latency
    ? {
        cell: `Over ${threshold}`,
        count: n => `${formatWhole(n)} over ${threshold}`,
        list: 'The slow requests',
        noun: 'slow requests',
        none: unit => `No requests over ${threshold} in this ${unit}.`,
      }
    : {
        cell: 'Errors',
        count: n => `${formatWhole(n)} ${one(n) ? 'error' : 'errors'}`,
        list: 'The errors',
        noun: 'errors',
        none: unit => `No errors in this ${unit}.`,
      }
}

/** Whether a count reads as one: "1 error", not "1 errors". */
const one = (n: number) => Math.round(n) === 1

/**
 * The figures: "402 · of 1,812 requests", "of 1 request", "of 806 requests so far" on a bucket still filling up. The
 * space before "so" stays a plain one.
 */
export const ofRequests = (n: number, soFar: boolean) =>
  `of ${formatWhole(n)} ${one(n) ? 'request' : 'requests'}${soFar ? ` ${SO_FAR}` : ''}`
/** "so far", its two words kept together (NBSP), so it moves to the next line whole in a narrow cell (UX, R6 answers). */
export const SO_FAR = `so${NBSP}far`
export const SLI_CELL = 'SLI'
/** A latency SLO's SLI cell: "Under 300 ms". */
export const underCell = (threshold: string) => `Under ${threshold}`
export const versus = (target: string) => `vs ${target}`
export const BURN_CELL = 'Burn'
export const inThis = (unit: SelectionUnit) => `in this ${unit}`
/** A bucket or range with no requests: the figures' place says so. */
export const noRequestsIn = (unit: SelectionUnit) => `No requests in this ${unit}.`

/** "By" kept with what follows it, so By time's heading never breaks: "By 15 minutes", "By minute". */
const BY = `By${NBSP}`

/**
 * By time's heading for each bar width the API gives: 1, 5 and 15 minutes, an hour, 6 hours and a day. "By" is kept
 * with what follows (BY) and each number with its unit (NBSP), as a length is, so each heading stays whole.
 */
const BY_TIME: Readonly<Record<number, string>> = {
  60: `${BY}minute`,
  300: `${BY}5${NBSP}minutes`,
  900: `${BY}15${NBSP}minutes`,
  3600: `${BY}hour`,
  21_600: `${BY}6${NBSP}hours`,
  86_400: `${BY}day`,
}

/**
 * The selection a step finer: "By minute · most at 14:37: 30 errors". The API's bars are only ever those
 * widths or a whole number of days ("By 2 days", "By {n} days"), kept whole the same way. Null for any other
 * width: the heading then shows no "By …" words rather than words nobody approved.
 */
export function byTimeHeading(barSeconds: number): string | null {
  const s = barSeconds
  const named = BY_TIME[s]
  if (named) return named
  if (Number.isInteger(s) && s >= 2 * 86_400 && s % 86_400 === 0) return `${BY}${s / 86_400}${NBSP}days`
  return null
}
/**
 * The busiest bar by its start: one of a step under a day, "most at 14:37: 30 errors", the time with its date over a
 * range spanning days, "most at 12 Nov 14:30: …"; and one of a day or more that isn't whole local days, as the series'
 * days are UTC's, "most at 6 Nov 05:30: 2,213 errors".
 */
export const mostAt = (time: string, count: string) => `most at ${time}: ${count}`
/**
 * The busiest bar of a day or more that is whole local days, by its days: "most on 2 Nov: 1,146 errors",
 * "most on 6 – 7 Nov: 2,213 errors".
 */
export const mostOn = (days: string, count: string) => `most on ${days}: ${count}`

/** What the agents did, over the selection and the hour after it, each row its own time. */
export const AGENTS_HEADING = 'What the agents did'
export const agentsSpan = (from: string, to: string, unit: SelectionUnit) => `${from} to ${to} · this ${unit} and the hour after`
/** The same while the hour after hasn't ended: "15:45 to now · this bucket and after". */
export const agentsSpanToNow = (from: string, unit: SelectionUnit) => `${from} to now · this ${unit} and after`
/**
 * Whose rows the list holds, as its empty line names them. On an SLO's chart the list holds the rows that name this
 * SLO or none, leaving out those about the service's other SLOs, so the line names the SLO: "this SLO". On a
 * service's chart it holds every row of the service, and the line names the service ("checkout").
 */
export const THIS_SLO = 'this SLO'
/** "Nothing recorded for this SLO from 09:00 to 11:00.", or for the service on its chart: "… for checkout from …". */
export const nothingRecorded = (of: string, from: string, to: string) => `Nothing recorded for ${of} from ${from} to ${to}.`
/**
 * The same while the hour after hasn't ended, its end "now" as the span line has it: "Nothing recorded for this SLO
 * from 15:45 to now.", or for the service on its chart: "… for checkout from 15:45 to now."
 */
export const nothingRecordedToNow = (of: string, from: string) => `Nothing recorded for ${of} from ${from} to now.`
/**
 * Under the burn-rate alert raised before the selection, still in its long window, that window's length
 * (lengthWords): "… within 1 h.", "… within 24 h.", "… within 3 days."
 */
export const raisedBefore = (unit: SelectionUnit, window: string) => `Raised before this ${unit}. It isn't raised again within ${window}.`
/** The audit log doesn't reach back to the selection's start: "… so this starts at 2 Jul 09:00." */
export const olderActivityFrom = (when: string) => `Older activity isn't kept, so this starts at ${when}.`
/** … nor to any of it. */
export const olderActivityNone = (unit: SelectionUnit) => `Older activity isn't kept, so there's none for this ${unit}.`

/** What changed, over the hour before and the selection. */
export const CHANGES_HEADING = 'What changed'
export const changesSpan = (from: string, to: string, unit: SelectionUnit) => `${from} to ${to} · the hour before and this ${unit}`
/** The same while the selection's last bucket is still filling up: "16:00 to now · the hour before and this bucket". */
export const changesSpanToNow = (from: string, unit: SelectionUnit) => `${from} to now · the hour before and this ${unit}`
/** "Deployed v2.3.1" (bold), then " to checkout · 18 min before this bucket". */
export const deployed = (version: string) => `Deployed ${version}`
export const deployedWhere = (service: string, minutesBefore: number | null, unit: SelectionUnit) =>
  ` to ${service} · ${minutesBefore == null ? `in this ${unit}` : `${minutesBefore}${NBSP}min before this ${unit}`}`
/**
 * A reason or a note to read after its label, "{label}: {reason}": its ends trimmed as shown (UX, R8 answers 7c), so
 * "  payment-gateway outage  " reads "payment-gateway outage"; null when it's empty after trimming, so the row reads its
 * label alone, never "{label}:" with nothing after it (UX, R7 answers 4). The API keeps what it stored. Every "{label}:
 * {reason}" in the drill-down reads its words through this: the agents line's rows (Activity's inputWords), a
 * correction's reason and a person's note alike, and What changed's corrections (correctionUntil).
 */
export const wordsAfterLabel = (words: string): string | null => words.trim() || null
/**
 * "Correction" (bold), then " until 15:00: payment-gateway outage. Left out of the budget and burn-rate alerts.", the
 * reason's ends trimmed; with a reason empty after trimming, the label alone: " until 15:00. Left out of the budget and
 * burn-rate alerts." Its "burn-rate" has a non-breaking hyphen (NBHY), so a line never ends at "burn-" and goes on
 * with "rate": it moves to the next line whole, as "so far" does with NBSP (UX, retake10 rulings 6). Only this row's:
 * the words elsewhere keep a plain hyphen.
 */
export const CORRECTION = 'Correction'
/** U+2011, the non-breaking hyphen: a hyphenated word kept whole on one line. */
export const NBHY = '\u2011'
export const correctionUntil = (to: string, reason: string) => {
  const words = wordsAfterLabel(reason)
  return ` until ${to}${words == null ? '' : `: ${words}`}. Left out of the budget and burn${NBHY}rate alerts.`
}
/** Above any correction rows, which aren't deploys: "No deploys from 13:30 to 14:45." */
export const noDeploys = (from: string, to: string) => `No deploys from ${from} to ${to}.`
/** The same while the last bucket is still filling up, its end "now" as the span line above it has it. */
export const noDeploysToNow = (from: string) => `No deploys from ${from} to now.`

/** The breakdowns: an operation's SLO by status, a service-wide one by operation, a latency SLO by duration. */
export const BY_STATUS = 'By status'
export const BY_OPERATION = 'By operation'
export const BY_DURATION = 'By duration'
/** Under the heading: "All 402 errors", "All 61 over 300 ms"; `n` of 1 is that one alone, "1 error", "1 over 300 ms". */
export const allOf = (n: number, count: string) => (one(n) ? count : `All ${count}`)
/** The operations past the named ones, folded into one row: "12 other operations", "1 other operation". */
export const otherOperations = (n: number) => (n === 1 ? '1 other operation' : `${n} other operations`)
/** The rest of By status, when part of the selection's traces have expired (cut_by kept). */
export const TRACES_EXPIRED_ROW = 'Traces expired'
/** … or when some requests have no kept trace. */
export const NO_TRACE_KEPT_ROW = 'No trace kept'
/** By status's row for requests without a status code. */
export const NO_STATUS_CODE = 'No status code'
/** By status can't be counted in time for a range. */
export const tooManyToSort = (noun: string) => `Too many ${noun} to sort by status for this range. Pick a shorter one.`
/**
 * By status can't be counted in time for one bucket, which can't be picked shorter; where Zoom page to this gives the
 * page shorter buckets (`zoom`), the line says so, and otherwise it ends after its first sentence.
 */
export const tooManyToSortBucket = (noun: string, zoom: boolean) =>
  `Too many ${noun} to sort by status for this bucket.${zoom ? ' Zoom the page to it for shorter buckets.' : ''}`

/** A latency SLO's bands, by their round edges, each kept with its unit (withUnit): "300 ms to 1 s", "Over 3 s". */
export const bandBetween = (from: string, to: string) => `${from} to ${to}`
export const bandOver = (from: string) => `Over ${from}`

/** The list: "Showing 20 of 402 · newest first · each opens its trace". */
export const showing = (shown: string, of: string, order: 'newest' | 'slowest') =>
  `Showing ${shown} of ${of} · ${order} first · each opens its trace`
export const showMore = (n: number) => `Show ${n} more`
/** Traces older than the install keeps: the counts above still hold. */
export const tracesExpired = (kept: string, noun: string) =>
  `Traces are kept for ${kept}, so these ${noun} can't be listed. The counts above still hold.`
/**
 * How long traces are kept, or how far back one list reaches, in its own words rather than a length's ("1 day",
 * never "24 h"): "7 days", "1 day".
 */
export const keptFor = (days: number) => (days === 1 ? `1${NBSP}day` : `${days}${NBSP}days`)
/**
 * Part of the selection is older than the traces kept: "… so this list starts at 5 Nov 16:08. The counts above cover
 * the whole bucket.", or "range", the noun swapped for what's picked.
 */
export const tracesPartlyExpired = (kept: string, from: string, unit: SelectionUnit) =>
  `Traces are kept for ${kept}, so this list starts at ${from}. The counts above cover the whole ${unit}.`
/**
 * Part of the selection is further back than one list reaches from its end (cut_by reach), traces kept or not: only
 * ever a range, since no bucket is as long as that reach.
 */
export const listReach = (days: number, from: string) =>
  `A list covers at most the last ${keptFor(days)} of a range, so this one starts at ${from}. The counts above cover the whole range.`
/** By status's grey row for the requests before where the list starts, when its reach is what cut it: "Before 5 Nov 16:08". */
export const notListedRow = (from: string) => `Before ${from}`
/** Sampled traces: each stands for more than one request. */
export const onlySomeKept = (n: string) => `Only some traces are kept here, so the list holds fewer than ${n}. The counts above are complete.`
/**
 * A few requests have no trace kept: "4 of these errors have no kept trace, so they can't be listed.", and
 * for one "1 of these errors has no kept trace, so it can't be listed."
 */
export const noKeptTrace = (n: number, count: string, noun: string) =>
  n === 1
    ? `${count} of these ${noun} has no kept trace, so it can't be listed.`
    : `${count} of these ${noun} have no kept trace, so they can't be listed.`
/** The list is refused as too costly for a range. */
export const tooManyToList = (noun: string) => `Too many ${noun} to list for this range. Pick a shorter one.`
/**
 * The list is refused as too costly for one bucket; where Zoom page to this gives the page shorter buckets (`zoom`),
 * the line says so, and otherwise it ends after its first sentence.
 */
export const tooManyToListBucket = (noun: string, zoom: boolean) =>
  `Too many ${noun} to list for this bucket.${zoom ? ' Zoom the page to it for shorter buckets.' : ''}`
/**
 * Show more has reached its last step on a range: "The list stops at 100. …". The list is the range's newest (or
 * slowest) first, so a shorter range shows others.
 */
export const listStops = (n: number) => `The list stops at ${n}. A shorter range shows others.`
/**
 * Show more has reached its last step on one bucket; where Zoom page to this gives the page shorter buckets (`zoom`),
 * the line says so, and otherwise it ends after its first sentence.
 */
export const listStopsBucket = (n: number, zoom: boolean) =>
  `The list stops at ${n}.${zoom ? ' Zoom the page to this bucket for shorter ones.' : ''}`
/**
 * What the agents did has more rows in its span than the 100 it reads, oldest first from its start, so a shorter span
 * with the same start shows the same rows: only a later start shows what came after. Where one lists the first row
 * left out (`later`, laterStartLists), the line says so, and otherwise it ends after its first sentence.
 */
export const activityStops = (n: number, unit: SelectionUnit, later: boolean) =>
  `The list stops at ${n}.${
    later ? (unit === 'bucket' ? ' The next bucket shows what came after.' : ' A range that starts later shows what came after.') : ''
  }`

/** A section that failed, in its own place: "Couldn't load this." and a Try again button. */
export const NOT_LOADED = "Couldn't load this."
export const TRY_AGAIN = 'Try again'

// --- Status codes ---

/** The name both schemes give a call that went well: "200 OK", "gRPC 0 OK". */
const OK = 'OK'

/** HTTP's reason phrases (RFC 9110): "502 Bad Gateway". */
const HTTP_REASONS: Record<number, string> = {
  200: OK,
  201: 'Created',
  202: 'Accepted',
  204: 'No Content',
  301: 'Moved Permanently',
  302: 'Found',
  304: 'Not Modified',
  307: 'Temporary Redirect',
  308: 'Permanent Redirect',
  400: 'Bad Request',
  401: 'Unauthorized',
  402: 'Payment Required',
  403: 'Forbidden',
  404: 'Not Found',
  405: 'Method Not Allowed',
  406: 'Not Acceptable',
  407: 'Proxy Authentication Required',
  408: 'Request Timeout',
  409: 'Conflict',
  410: 'Gone',
  411: 'Length Required',
  412: 'Precondition Failed',
  413: 'Content Too Large',
  414: 'URI Too Long',
  415: 'Unsupported Media Type',
  416: 'Range Not Satisfiable',
  417: 'Expectation Failed',
  421: 'Misdirected Request',
  422: 'Unprocessable Content',
  423: 'Locked',
  424: 'Failed Dependency',
  425: 'Too Early',
  426: 'Upgrade Required',
  428: 'Precondition Required',
  429: 'Too Many Requests',
  431: 'Request Header Fields Too Large',
  451: 'Unavailable For Legal Reasons',
  500: 'Internal Server Error',
  501: 'Not Implemented',
  502: 'Bad Gateway',
  503: 'Service Unavailable',
  504: 'Gateway Timeout',
  505: 'HTTP Version Not Supported',
  506: 'Variant Also Negotiates',
  507: 'Insufficient Storage',
  508: 'Loop Detected',
  510: 'Not Extended',
  511: 'Network Authentication Required',
}

/** gRPC's status names, in sentence case: "gRPC 14 Unavailable". */
const GRPC_NAMES: Record<number, string> = {
  0: OK,
  1: 'Cancelled',
  2: 'Unknown',
  3: 'Invalid argument',
  4: 'Deadline exceeded',
  5: 'Not found',
  6: 'Already exists',
  7: 'Permission denied',
  8: 'Resource exhausted',
  9: 'Failed precondition',
  10: 'Aborted',
  11: 'Out of range',
  12: 'Unimplemented',
  13: 'Internal',
  14: 'Unavailable',
  15: 'Data loss',
  16: 'Unauthenticated',
}

/** A status's name after its code, as By status gives it: "Bad Gateway", "Unavailable". Undefined with none. */
function statusName(scheme: 'http' | 'grpc', code: number): string | undefined {
  return scheme === 'grpc' ? GRPC_NAMES[code] : HTTP_REASONS[code]
}

/** By status's label for a status: "502 Bad Gateway", "gRPC 14 Unavailable", "No status code". */
export function statusLabel(scheme: 'http' | 'grpc' | null, code: number | null): string {
  if (scheme == null || code == null) return NO_STATUS_CODE
  const name = statusName(scheme, code)
  if (scheme === 'grpc') return name ? `gRPC ${code} ${name}` : grpcUnnamed(code)
  return name ? `${code} ${name}` : httpUnnamed(code)
}

/**
 * Whether By status calls a status OK, its label reading "200 OK" or "gRPC 0 OK": read from the same names, so a
 * request row and its By status row can't disagree. False with no status code.
 */
export function statusOk(scheme: 'http' | 'grpc' | null, code: number | null): boolean {
  return scheme != null && code != null && statusName(scheme, code) === OK
}
/** A status code with no name to give it, by its number alone: "418", "gRPC 17". */
export const httpUnnamed = (code: number) => String(code)
export const grpcUnnamed = (code: number) => `gRPC ${code}`

/**
 * A request row's status, in the row's narrow place: the code By status counts it under, as the API gives it, by
 * its number alone as By status gives a code with no name, "502" for HTTP and "gRPC 14" for gRPC. Null with no
 * status code.
 */
export function rowStatus(scheme: 'http' | 'grpc' | null, code: number | null): string | null {
  if (scheme == null || code == null) return null
  return scheme === 'grpc' ? grpcUnnamed(code) : httpUnnamed(code)
}

// --- The Traces page, as Open in Traces lands on it ---

/** The label over the operation filter Open in Traces brings. */
export const TRACES_OPERATION = 'Operation'
/** The filter Open in Traces brings for an SLO that counts the requests its service served (entry=served). */
export const TRACES_SERVED_ONLY = 'Served requests only'
/** The button that takes the operation filter off, named for screen readers and on hover. */
export const TRACES_CLEAR_OPERATION = 'Clear the operation filter'
/** The button that takes the served requests filter off, named for screen readers and on hover. */
export const TRACES_CLEAR_SERVED_ONLY = 'Clear the served requests filter'
/**
 * Where the empty lines say nothing came from while the operation filter is on, in place of "from checkout":
 * "No error spans from POST /payments on checkout in this range: …", "Nothing over 300 ms from …".
 */
export const tracesFromOperation = (operation: string, service: string) => `from ${operation} on ${service}`
