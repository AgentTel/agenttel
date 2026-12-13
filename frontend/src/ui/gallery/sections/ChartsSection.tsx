import { useState } from 'react'
import dayjs from 'dayjs'
import type { StatusSegment } from '@/api/client'
import { StatusBar } from '../../StatusBar'
import { TimeChart, type ChartPoint, type TimeChartSeries } from '../../TimeChart'
import { Demo } from '../Demo'

/** A fixed "now", so the gallery's screenshots don't move. */
const NOW = Date.UTC(2026, 9, 29, 12, 23)
const MIN = 60_000
const HOUR = 60 * MIN
const DAY = 24 * HOUR
/** The start of the current hour: the hourly bucket that hasn't finished yet. */
const THIS_HOUR = Math.floor(NOW / HOUR) * HOUR

/** Deterministic noise in [0, 1): the same data on every load, unlike Math.random. */
function noise(n: number): number {
  const x = Math.sin(n * 12.9898 + 78.233) * 43758.5453
  return x - Math.floor(x)
}

const round = (v: number, digits: number) => Number(v.toFixed(digits))

// --- Status bar: 30 days, history starting 26 days ago --------------------------------

const SLI_BASE = { healthy: 0.9988, at_risk: 0.9958, breached: 0.9812 } as const

function statusHistory(): StatusSegment[] {
  const out: StatusSegment[] = []
  // Six-hour segments; nothing before 26 days ago, so the first days are hatched
  for (let h = 26 * 24; h > 0; h -= 6) {
    const daysAgo = h / 24
    const status =
      daysAgo > 15.5 ? 'healthy' : daysAgo > 12.25 ? 'at_risk' : daysAgo > 11.5 ? 'breached' : daysAgo > 9 ? 'at_risk' : 'healthy'
    out.push({
      start: new Date(THIS_HOUR - h * HOUR).toISOString(),
      end: new Date(THIS_HOUR - (h - 6) * HOUR).toISOString(),
      status,
      avg_sli: round(SLI_BASE[status] + noise(h) * 0.0009, 4),
    })
  }
  return out
}

const HISTORY = statusHistory()

// --- Availability: 7 days hourly, a two-day gap, a deploy and its dip ------------------

const WEEK_FROM = NOW - 7 * DAY
const GAP_FROM = THIS_HOUR - 5 * DAY
const GAP_TO = THIS_HOUR - 3 * DAY
const DEPLOY_AT = THIS_HOUR - 2 * DAY + 9 * HOUR + 20 * MIN

function availabilityPoints(): ChartPoint[] {
  const out: ChartPoint[] = []
  for (let t = Math.floor(WEEK_FROM / HOUR) * HOUR; t <= THIS_HOUR; t += HOUR) {
    if (t >= GAP_FROM && t < GAP_TO) continue
    const k = t / HOUR
    let v = 99.62 + 0.22 * Math.sin(k / 9) + 0.14 * noise(k)
    const since = t - DEPLOY_AT
    if (since > 0) v -= 1.1 * Math.exp(-since / (3 * HOUR))
    out.push([t, Math.min(99.99, round(v, 2))])
  }
  return out
}

const AVAILABILITY: TimeChartSeries[] = [{ name: 'Availability', points: availabilityPoints() }]
// Three near the end, too close for all their labels: the latest keeps its own, and their lines cross the target's
const AVAILABILITY_DEPLOYS = [
  { at: DEPLOY_AT, label: 'v2.3.1' },
  { at: THIS_HOUR - 9 * HOUR, label: 'v2.3.2' },
  { at: THIS_HOUR - 7 * HOUR, label: 'v2.4.0' },
  { at: THIS_HOUR - 4 * HOUR, label: 'v2.4.1' },
]
const AVAILABILITY_TARGET = { value: 97.89, label: 'Target 97.89%' }
const formatPercent = (v: number) => `${v.toFixed(2)}%`

// --- Latency: 24 h at five minutes, p50 and p99, a short gap --------------------------

const FIVE_MIN = 5 * MIN
const LAT_FROM = NOW - DAY

function latencySeries(): TimeChartSeries[] {
  const p99: ChartPoint[] = []
  const p50: ChartPoint[] = []
  const last = Math.floor(NOW / FIVE_MIN) * FIVE_MIN
  for (let t = Math.floor(LAT_FROM / FIVE_MIN) * FIVE_MIN; t <= last; t += FIVE_MIN) {
    const k = t / FIVE_MIN
    // Forty minutes without data, nine hours ago
    if (t >= THIS_HOUR - 9 * HOUR && t < THIS_HOUR - 9 * HOUR + 40 * MIN) continue
    const spike = Math.max(0, 1 - Math.abs(t - (THIS_HOUR - 4 * HOUR)) / (45 * MIN))
    p99.push([t, round(205 + 30 * Math.sin(k / 20) + 25 * noise(k) + 130 * spike, 1)])
    p50.push([t, round(92 + 8 * Math.sin(k / 20) + 10 * noise(k + 0.5) + 25 * spike, 1)])
  }
  return [
    { name: 'p99', points: p99, tone: 'accent' },
    { name: 'p50', points: p50, tone: 'text-3' },
  ]
}

const LATENCY = latencySeries()
const LATENCY_TARGET = { value: 300, label: 'Target 300 ms' }
const formatMs = (v: number) => `${Math.round(v)} ms`

const NO_POINTS: TimeChartSeries[] = [{ name: 'p99', points: [] }]

function formatZoom(d: Date): string {
  return dayjs(d).format('D MMM HH:mm')
}

export function ChartsSection() {
  const [zoom, setZoom] = useState<[Date, Date] | null>(null)

  return (
    <>
      <Demo label="Status bar · 30 days, history starting late">
        <StatusBar
          label="Checkout availability, last 30 days"
          segments={HISTORY}
          from={NOW - 30 * DAY}
          to={NOW}
          now={NOW}
          onZoom={(from, to) => setZoom([from, to])}
        />
        <p className="mt-3 text-xs text-text-2" aria-live="polite">
          {zoom ? `Zoomed to ${formatZoom(zoom[0])} – ${formatZoom(zoom[1])}` : 'Click a cell, or press Enter on it, to zoom to its slice.'}
        </p>
      </Demo>
      <Demo label="Time chart · availability, 7 days hourly">
        <TimeChart
          label="Checkout availability, last 7 days"
          series={AVAILABILITY}
          from={WEEK_FROM}
          to={NOW}
          now={NOW}
          bucketMs={HOUR}
          target={AVAILABILITY_TARGET}
          deploys={AVAILABILITY_DEPLOYS}
          formatValue={formatPercent}
          yMax={100}
        />
      </Demo>
      <Demo label="Time chart · latency, 24 h at five minutes">
        <TimeChart
          label="Checkout latency p50 and p99, last 24 hours"
          series={LATENCY}
          from={LAT_FROM}
          to={NOW}
          now={NOW}
          bucketMs={FIVE_MIN}
          target={LATENCY_TARGET}
          formatValue={formatMs}
          yMin={0}
          height={160}
        />
      </Demo>
      <Demo label="Time chart · no data in the range">
        <TimeChart
          label="Search latency p99, last 24 hours"
          series={NO_POINTS}
          from={LAT_FROM}
          to={NOW}
          now={NOW}
          bucketMs={FIVE_MIN}
          height={120}
        />
      </Demo>
    </>
  )
}
