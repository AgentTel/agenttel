import { useCallback, useEffect, useRef, useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { ResponseError, type SloInfo, type SloSeries } from '@/api/client'
import { REQUEST_PAGE, MAX_REQUESTS, drillApi, type DrillRequestPage, type SloBreakdown, type SloDrillGroupBy } from '@/api/drill'
import { chartPin, laterStartLists, pickedBars, pinKey, sameCount, selectionUnit, seriesGridStart, zoomGivesShorter } from '@/lib/drill'
import { sloKind } from '@/components/slo/sloText'
import { DRILL_READ, useDrillActivity, useDrillChanges, type PageDeploys } from './useDrillContext'

/** After the selection moves, the reads of stored traces wait this long, so stepping through buckets doesn't queue them. */
export const RAW_READ_WAIT_MS = 300

/**
 * An SLO saved on a whole service: its errors come from many operations. As the server keys it, one with no
 * operation; an operation named as its service is still one operation.
 */
function serviceWide(slo: Pick<SloInfo, 'operation_name'>): boolean {
  return !slo.operation_name
}

/** What the SLO's breakdown groups by before the breakdown says so: status on an operation, else operation; duration for latency. */
export function expectedGroup(slo: SloInfo): SloDrillGroupBy {
  if (sloKind(slo) === 'latency') return 'duration'
  return serviceWide(slo) ? 'operation' : 'status'
}

export interface SloDrillInput {
  slo: SloInfo
  /** The chart, frozen while the panel is open. */
  series: SloSeries
  /** The picked buckets [from, to), `to` the last one's own end. */
  from: number
  to: number
  pageDeploys: PageDeploys
  /** Reads the chart again: once a panel, when a closed bucket's figures moved or the SLO was edited. */
  refetchChart: () => unknown
}

/**
 * The reads behind an SLO chart's drill-down panel on whole buckets [from, to): the figures and their
 * breakdown from the chart's rollups (on a bucket still filling up, its cell holding the chart's as_of from the
 * stored traces), the stored requests behind the bar, what the agents did and what changed. Every read sends the
 * chart's pin, so the panel counts what the picked bars counted.
 *
 * The chart is frozen while the panel is open. A closed bucket whose figures differ from its bar (spans
 * that came late) or from the request list's own count of them (`matched`), or an SLO edited after the chart
 * was read (on any bucket, the one still filling up included), reads the chart again once, and the panel
 * follows it. On a bucket still filling up, a list that counts more than the figures (spans stored between the
 * two reads) reads the figures again instead, at the same pin, once a list read, and the list waits as it loads
 * until they're in. The reads of stored traces wait a moment after the selection moves, a bucket still filling
 * up's figures with them.
 */
export function useSloDrill({ slo, series, from, to, pageDeploys, refetchChart }: SloDrillInput) {
  const latency = sloKind(slo) === 'latency'
  const pin = chartPin(series, from, to)
  const key = pinKey(pin)
  const unit = selectionUnit(from, to, series.step_seconds * 1000)
  const settled = useSettled(key, RAW_READ_WAIT_MS)
  const queryClient = useQueryClient()

  // ── The figures, By time, By operation and By duration: one read of the chart's rollups, and on a bucket still
  // filling up, of the stored traces for its cell holding as_of too, so that one waits as the list does
  const live = to > Date.parse(series.as_of)
  const breakdownKey = ['slo-drill', 'breakdown', slo.id, key] as const
  const breakdown = useQuery({
    queryKey: breakdownKey,
    queryFn: () => drillApi.getSloBreakdown(slo.id, pin),
    enabled: settled || !live,
    ...DRILL_READ,
  })
  const groupBy = breakdown.data?.group_by ?? expectedGroup(slo)

  // ── The stored requests and By status, a moment after the selection last moved
  const [more, setMore] = useState({ key, limit: REQUEST_PAGE })
  const limit = more.key === key ? more.limit : REQUEST_PAGE
  const group = groupBy === 'status' ? ('status' as const) : undefined
  const requestsKey = (length: number) => ['slo-drill', 'bad-requests', slo.id, key, length, group ?? null] as const
  const requests = useQuery({
    queryKey: requestsKey(limit),
    queryFn: () => drillApi.getSloBadRequests(slo.id, pin, { limit, group }),
    enabled: settled,
    // A longer list keeps the shorter one in view while it loads; another selection's never shows
    placeholderData: (previous, query) => (query?.queryKey[3] === key ? previous : undefined),
    ...DRILL_READ,
  })
  const showMore = () => setMore({ key, limit: Math.min(limit + REQUEST_PAGE, MAX_REQUESTS) })

  // ── On a bucket still filling up, the list is read a moment after the figures, and can count spans stored in
  // between: more than its "of N". Each list read that does reads the figures again (below), and until they're in the
  // list waits as it loads, so "Showing X of N" never shows more rows than N, even for a moment. `figuresAgain` says how
  // each such list read's figures came out, read again: in (counting fewer still, they're left as they are), or failed,
  // and then, on the person's own Try again, on their way. Failed, the rows show with no "of N" beside them
  const [figuresAgain, setFiguresAgain] = useState<ReadonlyMap<BadRequests, 'in' | 'failed' | 'reading'>>(() => new Map())
  const listRead = requests.isPlaceholderData ? undefined : requests.data
  const held = listRead != null && !breakdown.isError && listAhead(breakdown.data, listRead.page) && !figuresAgain.has(listRead)
  // While it waits, the list as it was before this read: Show more's shorter one, as Show more loads, or none (a first read)
  const before = held && limit > REQUEST_PAGE ? queryClient.getQueryData<BadRequests>(requestsKey(limit - REQUEST_PAGE)) : undefined
  const list = held ? { data: before, loadingMore: before != null } : { data: requests.data, loadingMore: requests.isPlaceholderData }

  // What's shown counts more than the figures, whose read again failed or is on its way after Try again: no "of N" to show
  const again = list.data && listAhead(breakdown.data, list.data.page) ? figuresAgain.get(list.data) : undefined
  const listFigures = again === 'failed' || again === 'reading' ? again : null
  // Whether the figures say if there's anything to list. Figures the list counts more than, and which couldn't be read
  // again, don't. Nor do any while a longer list failed or is read with no shorter one to show: it was asked for from
  // rows that showed
  const longerOut = limit > REQUEST_PAGE && (requests.isError || list.data == null)
  const figuresSay = listFigures == null && !longerOut

  // ── What the agents did and what changed: the chart's service and this SLO, around the selection
  const subject = { service: slo.service_name, sloId: slo.id, from, to }
  const activity = useDrillActivity(subject)
  const changes = useDrillChanges(subject, pageDeploys)

  // ── Reading the chart again. Late spans in a closed bucket, or an SLO edited since the chart was read: once a
  // panel. A pin the server refuses as out of date (a panel left open past the hour): once for each chart read,
  // however often that happens, since nothing pinned to it can be read until the chart is. On a bucket still filling
  // up, a list counting more than the figures reads the figures again instead, never the chart: once a list read
  const readAgain = useRef(false)
  const staleFor = useRef<string | null>(null)
  const figuresFor = useRef(new Set<BadRequests>())
  const readStaleChart = useCallback(() => {
    if (staleFor.current === series.as_of) return
    staleFor.current = series.as_of
    refetchChart()
  }, [series.as_of, refetchChart])
  // Which of those reads' figures are in place, for each pin. Try again can be pressed with another read on its way, and
  // the two can answer in either order: while the panel is open, an older read's figures never replace a newer one's
  const turn = useRef(0)
  const inPlace = useRef(new Map<string, number>())
  // The figures read again for a list that counts more: at the same pin, put in place where the panel shows them, with no
  // placeholder. Once they're in or the read has failed, the list shows; if they still count fewer, that's where it stops
  const readFigures = useCallback(
    (read: BadRequests) => {
      const pinned = chartPin(series, from, to)
      const key = pinKey(pinned)
      const mine = ++turn.current
      const done = (how: 'in' | 'failed') => setFiguresAgain(was => new Map(was).set(read, how))
      void drillApi.getSloBreakdown(slo.id, pinned).then(
        figures => {
          if (mine > (inPlace.current.get(key) ?? 0)) {
            inPlace.current.set(key, mine)
            queryClient.setQueryData<SloBreakdown>(['slo-drill', 'breakdown', slo.id, key], figures)
          }
          done('in')
        },
        error => {
          done('failed')
          if (outOfDate(error, series.as_of)) readStaleChart()
        },
      )
    },
    [series, from, to, slo.id, queryClient, readStaleChart],
  )
  useEffect(() => {
    if (outOfDate(breakdown.error, series.as_of) || outOfDate(requests.error, series.as_of)) {
      readStaleChart()
      return
    }
    if (held && listRead != null && !figuresFor.current.has(listRead)) {
      figuresFor.current.add(listRead)
      readFigures(listRead)
    }
    if (readAgain.current) return
    const b = breakdown.data
    if (!b) return
    const edited = !sameTime(b.slo_updated_at, series.slo_updated_at)
    // A bucket still filling up counts to the chart's as_of, but can still count more than its bar, from spans that ended
    // before as_of and were stored after the chart was read: only an edit reads the chart again for it
    const bars = b.in_progress ? null : pickedBars(series.buckets, from, to)
    const moved = bars != null && (!sameCount(b.figures.bad, bars.bad) || !sameCount(b.figures.total, bars.total))
    // The list reads its count of the same requests again on its own (matched, which By status adds up to): a span
    // landing in a closed bucket between that read and the figures' makes them differ, as late spans do the bar
    const page = requests.data?.page
    const listMoved = !b.in_progress && page != null && !sameCount(page.matched, b.figures.bad)
    if (edited || moved || listMoved) {
      readAgain.current = true
      refetchChart()
    }
  }, [breakdown.data, breakdown.error, requests.data, requests.error, series, from, to, refetchChart, held, listRead, readFigures, readStaleChart])

  const retryFigures = () => {
    const read = list.data
    if (!read) return
    setFiguresAgain(was => new Map(was).set(read, 'reading'))
    readFigures(read)
  }

  return {
    pin,
    from,
    to,
    unit,
    latency,
    /** The SLO is on a whole service: its requests come from many operations, and each row names its own. */
    serviceWide: serviceWide(slo),
    /** On one bucket: Zoom page to this gives the page shorter buckets than it, so a line that can't fit the bucket says so. */
    zoomsFiner: unit === 'bucket' && zoomGivesShorter(from, series.step_seconds * 1000, Date.parse(series.as_of)),
    /** What the agents did stopped at its 100 rows, and a later start on the chart lists the first one it left out. */
    laterLists: laterStartLists({
      unit,
      from,
      to,
      grid: { from: Date.parse(seriesGridStart(series)), to: Date.parse(series.to), stepMs: series.step_seconds * 1000 },
      read: activity.readTimes,
      leftOut: activity.leftOut,
    }),
    groupBy,
    breakdown,
    /**
     * The list: `query`, its read, and `list`, what it shows: on a bucket still filling up, while a read that counts more
     * than the figures waits for them, the list before it (loading more) or none (loading), else the read's own.
     * `figures`: the list shown counts more than the figures, and their read again failed, or is on its way after
     * Try again (`retryFigures`): the list has no "of N" to show. Null otherwise.
     * `figuresSay`: the figures say whether there's anything to list. False with such figures, and while a longer list
     * failed or is read with none to show.
     */
    requests: { query: requests, list, limit, settled, showMore, figures: listFigures, figuresSay, retryFigures },
    activity,
    changes,
  }
}

export type SloDrill = ReturnType<typeof useSloDrill>

/** One read of the request list: its page, and whether a longer list has more. */
type BadRequests = Awaited<ReturnType<typeof drillApi.getSloBadRequests>>

/**
 * A bucket still filling up whose list counts more requests than its figures do (`matched` above `figures.bad`, by
 * more than rounding): spans stored between the figures' read and the list's, both pinned to the same as_of. Figures
 * that count more than the list are left as they are.
 */
function listAhead(b: SloBreakdown | undefined, page: DrillRequestPage): boolean {
  return b != null && b.in_progress && page.matched > b.figures.bad && !sameCount(page.matched, b.figures.bad)
}

/** The server refuses a pin its chart planned longer ago than this. */
const PIN_FRESH_MS = 3_600_000

/**
 * A read refused because the chart it pins is out of date. The server says so in its refusal's words alone,
 * with no code to match: its words are matched, and a pin older than the hour the server allows counts too, so
 * that other words for it still read the chart again. A read refused as too costly answers in the envelope, not
 * as a refusal, and never counts.
 */
function outOfDate(error: unknown, asOf: string): boolean {
  if (!(error instanceof ResponseError) || error.status !== 422 || typeof error.body?.detail !== 'string') return false
  return /out of date/i.test(error.message) || Date.now() - Date.parse(asOf) >= PIN_FRESH_MS
}

/** Whether two times are the same instant, or both missing. */
function sameTime(a: string | null, b: string | null): boolean {
  if (a == null && b == null) return true
  if (a == null || b == null) return false
  return Date.parse(a) === Date.parse(b)
}

/**
 * True once `key` has held still for `ms`, and at once for the first one: a selection that moves waits a
 * moment before the reads that cost the most go out.
 */
function useSettled(key: string, ms: number): boolean {
  const [settled, setSettled] = useState(key)
  useEffect(() => {
    if (settled === key) return
    const id = window.setTimeout(() => setSettled(key), ms)
    return () => window.clearTimeout(id)
  }, [key, settled, ms])
  return settled === key
}
