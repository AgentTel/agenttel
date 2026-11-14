import { useEffect, useRef, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { ResponseError, type SloInfo, type SloSeries } from '@/api/client'
import { REQUEST_PAGE, MAX_REQUESTS, drillApi, type SloDrillGroupBy } from '@/api/drill'
import { chartPin, pickedBars, pinKey, sameCount, selectionUnit } from '@/lib/drill'
import { sloKind } from '@/components/slo/sloText'
import { DRILL_READ, useDrillActivity, useDrillChanges, type PageDeploys } from './useDrillContext'

/** After the selection moves, the reads of stored traces wait this long, so stepping through buckets doesn't queue them. */
export const RAW_READ_WAIT_MS = 300

/** An SLO saved on a whole service: its errors come from many operations. */
export function serviceWide(slo: Pick<SloInfo, 'operation_name' | 'service_name'>): boolean {
  return !slo.operation_name || slo.operation_name === slo.service_name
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
 * breakdown from the chart's rollups, the stored requests behind the bar, what the agents did and what
 * changed. Every read sends the chart's pin, so the panel counts what the picked bars counted.
 *
 * The chart is frozen while the panel is open. A closed bucket whose figures differ from its bar (spans
 * that came late), or an SLO edited after the chart was read, reads the chart again once, and the panel
 * follows it. The reads of stored traces wait a moment after the selection moves.
 */
export function useSloDrill({ slo, series, from, to, pageDeploys, refetchChart }: SloDrillInput) {
  const latency = sloKind(slo) === 'latency'
  const pin = chartPin(series, from, to)
  const key = pinKey(pin)
  const unit = selectionUnit(from, to, series.step_seconds * 1000)

  // ── The figures, By time, By operation and By duration: one read of the chart's rollups
  const breakdown = useQuery({
    queryKey: ['slo-drill', 'breakdown', slo.id, key],
    queryFn: () => drillApi.getSloBreakdown(slo.id, pin),
    ...DRILL_READ,
  })
  const groupBy = breakdown.data?.group_by ?? expectedGroup(slo)

  // ── The stored requests and By status, a moment after the selection last moved
  const settled = useSettled(key, RAW_READ_WAIT_MS)
  const [more, setMore] = useState({ key, limit: REQUEST_PAGE })
  const limit = more.key === key ? more.limit : REQUEST_PAGE
  const group = groupBy === 'status' ? ('status' as const) : undefined
  const requests = useQuery({
    queryKey: ['slo-drill', 'bad-requests', slo.id, key, limit, group ?? null],
    queryFn: () => drillApi.getSloBadRequests(slo.id, pin, { limit, group }),
    enabled: settled,
    // A longer list keeps the shorter one in view while it loads; another selection's never shows
    placeholderData: (previous, query) => (query?.queryKey[3] === key ? previous : undefined),
    ...DRILL_READ,
  })
  const showMore = () => setMore({ key, limit: Math.min(limit + REQUEST_PAGE, MAX_REQUESTS) })

  // ── What the agents did and what changed: the chart's service and this SLO, around the selection
  const subject = { service: slo.service_name, sloId: slo.id, from, to, readAt: series.as_of }
  const activity = useDrillActivity(subject)
  const changes = useDrillChanges(subject, pageDeploys)

  // ── The one reading of the chart again: late spans in a closed bucket, or an SLO edited since the chart was read
  const readAgain = useRef(false)
  useEffect(() => {
    if (readAgain.current) return
    const b = breakdown.data
    const stale = breakdown.error instanceof ResponseError && breakdown.error.status === 422 && /out of date/i.test(breakdown.error.message)
    let moved = false
    if (b && !b.in_progress) {
      const bars = pickedBars(series.buckets, from, to)
      const edited = !sameTime(b.slo_updated_at, series.slo_updated_at)
      moved = edited || !sameCount(b.figures.bad, bars.bad) || !sameCount(b.figures.total, bars.total)
    }
    if (moved || stale) {
      readAgain.current = true
      refetchChart()
    }
  }, [breakdown.data, breakdown.error, series, from, to, refetchChart])

  return {
    pin,
    from,
    to,
    unit,
    latency,
    groupBy,
    breakdown,
    requests: { query: requests, limit, settled, showMore },
    activity,
    changes,
  }
}

export type SloDrill = ReturnType<typeof useSloDrill>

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
