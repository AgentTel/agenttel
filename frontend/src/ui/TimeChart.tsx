import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type CSSProperties,
  type FocusEvent as ReactFocusEvent,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from 'react'
import ReactEChartsCore from 'echarts-for-react/lib/core'
import dayjs from 'dayjs'
// The full build's instance type, which echarts-for-react hands over
import type { EChartsType, TooltipComponentFormatterCallbackParams } from 'echarts'
import type { ComposeOption } from 'echarts/core'
import type { LineSeriesOption, ScatterSeriesOption } from 'echarts/charts'
import type {
  GridComponentOption,
  MarkAreaComponentOption,
  MarkLineComponentOption,
  TooltipComponentOption,
} from 'echarts/components'
import { useTheme } from '@/contexts/ThemeContext'
import { CHART_KEYS, bucketCount } from '@/lib/drillWords'
import { echarts } from '@/lib/echarts-setup'
import { FOCUS_VISIBLE } from '@/lib/focus'
import { cn } from '@/lib/utils'
import {
  IN_PROGRESS,
  NO_DATA,
  bucketAt,
  bucketUnder,
  bucketsIn,
  chartBuckets,
  formatBucket,
  rangeLabel,
  spanText,
  toMs,
  type ChartBucket,
} from './timeBuckets'

export type TimeInput = number | string | Date
/** Green, amber and red mean SLO state: give a series one only when its line is that state. */
export type ChartTone = 'accent' | 'ok' | 'warn' | 'bad' | 'text-3'
export type ChartPoint = [time: TimeInput, value: number | null]

export interface TimeChartSeries {
  name: string
  /** One point per bucket, at the bucket's start. A null or a missing bucket is a gap. */
  points: ChartPoint[]
  /** accent for the first series, text-3 for the rest. */
  tone?: ChartTone
  /** Drawn at the line's last point: "74.9%". */
  endLabel?: string
  /**
   * The tooltip's figure for one of its points, by the point's time, where the series knows more than the value it
   * draws: an SLI read from its bucket's counts (formatSli). The y axis keeps formatValue.
   */
  formatPoint?: (at: number, value: number) => string
}

export interface TimeChartTarget {
  value: number
  /** Drawn inside the plot at the line's end, or at its start where a series has an endLabel: "Target 97.89%". */
  label: string
  /** Under the line, where the series mostly runs above it. */
  labelBelow?: boolean
}

export interface TimeChartDeploy {
  at: TimeInput
  /** The version: "v2.3.1". */
  label: string
}

/** What the chart draws; the option builder needs only this and the palette. */
export interface TimeChartData {
  series: TimeChartSeries[]
  /** The x axis is the real range, even when the data starts later. */
  from: TimeInput
  to: TimeInput
  /** The data's step. Points further apart than 1.5 steps have a gap between them. */
  bucketMs: number
  target?: TimeChartTarget
  /** More labelled lines, for levels worth reading against. Unlike the target, they don't stretch the axis. */
  lines?: TimeChartTarget[]
  deploys?: TimeChartDeploy[]
  /** For the y axis and the tooltip. */
  formatValue?: (v: number) => string
  /** The y axis alone, when its round ticks read better than the tooltip's figures. */
  formatAxis?: (v: number) => string
  /** Each point is a reading as of its time, not a bucket from it: nothing is unfinished, and the tooltip names the time. */
  readings?: boolean
  yMin?: number
  yMax?: number
  /** Ticks every this much, when the axis's own pick would crowd its top: a 0 to 100% axis at 25%. */
  yInterval?: number
  /** The values are counts: no tick between whole numbers, which would read 0, 0, 1, 1, 1. */
  yWhole?: boolean
  /**
   * The highest the y axis goes, with yMin set: a share's 1, so its axis never reads above 100%. Below it the axis picks
   * its own top; where that pick would pass it, the axis ends at it, ticks every quarter of the way up (or yInterval).
   */
  yCap?: number
  /**
   * The chart's now: when its figures were read, where the page knows it (its read's as_of, from the API), so the one
   * clock decides which bucket is still filling up, for everything that says so: the dashed last segment, the tooltip's
   * and the live region's "in progress", and the hatch, which leaves that bucket and any after it out. The drill-down
   * reads its "in progress" against the same as_of, so they agree however far the browser's clock is from the server's,
   * and however much later the chart is drawn again. Defaults to Date.now().
   */
  now?: number
  /**
   * How long a closed bucket can still take late spans, in ms, from the API (its read's settle_seconds, the platform's
   * SETTLE): a bucket that closed less than this before `now` is settling, and with no data it isn't hatched, as the
   * bucket still filling up isn't. It reads as closed otherwise: drawn solid, never "in progress". 0 without it.
   */
  settleMs?: number
}

/** A bucket or a range of them, [from, to). */
export interface TimeChartSelection {
  from: TimeInput
  to: TimeInput
}

interface TimeChartBaseProps extends TimeChartData {
  /** The chart's accessible name: "Checkout availability, last 7 days". */
  label: string
  height?: number
  className?: string
  /**
   * The picked bucket or range, drawn as a band; keyboard focus comes back to it, and a Shift-click
   * grows it from its start. Null when the page shows none, so a Shift-click picks one bucket. Left
   * out, the chart draws no band and a Shift-click grows its last pick.
   */
  selection?: TimeChartSelection | null
  /**
   * A chart nobody picks on that takes focus from a script, never a Tab stop (tabIndex -1), with the ring the chart a
   * reader picks on has, which shows if the script's focus asks for it, or once a key is pressed with focus on it after a
   * click (the browser's own rule for :focus-visible): its card hands its focus to it as it comes in,
   * after Try again or its placeholder (ChartCard), so focus never falls to the page on the way. Its
   * name is its own, its label (or, with no data, the figure's that says so). A chart a reader picks on is a Tab stop
   * already, and takes no notice of it.
   */
  takesFocus?: boolean
}

/** A chart a reader picks on says what a pick holds, in the page's words; one without onSelect only explains. */
type TimeChartPicking =
  | {
      /**
       * Called with a bucket's start and end when it's clicked, or when Enter is pressed on it; and with
       * the first bucket's start and the last one's end for a range, picked by a drag, a Shift-click on a
       * second bucket, or Shift and the arrow keys. Buckets start at `from`, one every `bucketMs`, and the
       * last ends at `to`. A reading stands for the step up to it. A pointer picks the bucket whose band
       * holds it, which the tooltip there names. On a touch screen a tap shows the tooltip and a second tap
       * on the same bucket picks it.
       */
      onSelect: (from: Date, to: Date) => void
      /** What the live region says of a bucket or a range after its time: "402 errors", "No data". */
      describeSelection: (from: Date, to: Date) => string
      /**
       * Called with a range while it's being picked (a drag, or Shift and the arrow keys), its first bucket's start
       * and its last one's end as onSelect would have them, each time it changes; and with null once it's picked,
       * dropped or the chart has gone. The page draws it, as `selection`, on the other charts that share the time
       * axis: this chart draws its own, with its label.
       */
      onPending?: (range: TimeChartSelection | null) => void
    }
  | { onSelect?: undefined; describeSelection?: undefined; onPending?: undefined }

export type TimeChartProps = TimeChartBaseProps & TimeChartPicking

export type TimeChartOption = ComposeOption<
  | LineSeriesOption
  | ScatterSeriesOption
  | GridComponentOption
  | TooltipComponentOption
  | MarkLineComponentOption
  | MarkAreaComponentOption
>

// ---------------------------------------------------------------------------
// Palette: read from the design tokens, so the chart follows the theme
// ---------------------------------------------------------------------------

const TOKENS = {
  accent: '--accent',
  ok: '--ok',
  warn: '--warn',
  bad: '--bad',
  text: '--text',
  text3: '--text-3',
  line: '--line',
  surface: '--surface',
  hatch: '--hatch',
  nodata: '--nodata',
} as const

export type ChartPalette = Record<keyof typeof TOKENS, string>

/** ECharts draws on a canvas, which can't read CSS variables: resolve them first. */
export function readChartPalette(root: HTMLElement = document.documentElement): ChartPalette {
  const style = getComputedStyle(root)
  const palette = {} as ChartPalette
  for (const key of Object.keys(TOKENS) as (keyof ChartPalette)[]) {
    palette[key] = style.getPropertyValue(TOKENS[key]).trim()
  }
  return palette
}

function samePalette(a: ChartPalette, b: ChartPalette): boolean {
  return (Object.keys(TOKENS) as (keyof ChartPalette)[]).every(k => a[k] === b[k])
}

/** The token colours, re-read when the theme changes. */
export function useChartPalette(): ChartPalette {
  const { resolvedTheme } = useTheme()
  const [palette, setPalette] = useState(readChartPalette)

  useEffect(() => {
    const update = () =>
      setPalette(prev => {
        const next = readChartPalette()
        return samePalette(prev, next) ? prev : next
      })
    update()
    // ThemeProvider flips the .dark class in its own effect, which React runs after this
    // child's, so re-reading on resolvedTheme alone would see the old tokens: watch the class.
    const observer = new MutationObserver(update)
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'style'] })
    return () => observer.disconnect()
  }, [resolvedTheme])

  return palette
}

// ---------------------------------------------------------------------------
// Option builder (pure, so the drawing rules are unit-tested)
// ---------------------------------------------------------------------------

/** Points further apart than this many buckets have a gap between them. */
export const GAP_FACTOR = 1.5

const TONE: Record<ChartTone, keyof ChartPalette> = {
  accent: 'accent',
  ok: 'ok',
  warn: 'warn',
  bad: 'bad',
  'text-3': 'text3',
}

type Pt = [number, number]
type DataPt = [number, number | null]

/** A point with a value whose bucket overlaps [from, to]. */
function inRange(ms: number, v: number | null, from: number, to: number, bucketMs: number): v is number {
  return v != null && Number.isFinite(v) && Number.isFinite(ms) && ms <= to && ms + Math.max(bucketMs, 0) > from
}

/** The points in range, without nulls, oldest first. */
function cleanPoints(points: ChartPoint[], from: number, to: number, bucketMs: number): Pt[] {
  const out: Pt[] = []
  for (const [t, v] of points) {
    const ms = toMs(t)
    if (inRange(ms, v, from, to, bucketMs)) out.push([ms, v])
  }
  return out.sort((a, b) => a[0] - b[0])
}

function splitRuns(points: Pt[], maxStep: number): Pt[][] {
  const runs: Pt[][] = []
  let run: Pt[] = []
  for (const p of points) {
    const prev = run[run.length - 1]
    if (prev && p[0] - prev[0] > maxStep) {
      runs.push(run)
      run = []
    }
    run.push(p)
  }
  if (run.length) runs.push(run)
  return runs
}

/**
 * Where no series has data: between points more than `maxStep` apart, and before the first or after the last point
 * when the range starts or ends without data. A point stands for its bucket, from its time to `bucketMs` after it, so a
 * gap starts where the bucket before it ends, not at that bucket's point: a hatched bucket is hatched across its full
 * width, and no bucket with data is, a lone one between two gaps neither (gaps are gaps).
 *
 * The rule: every bucket with no data that closed more than `settle` (the platform's SETTLE, 5 minutes) before `now`
 * (the chart's now, its figures' as_of) is hatched; newer ones never are. The boundary is
 * platform/drill.py's: a bucket is settling while `now` - its end < `settle`, so one that closed exactly `settle` before
 * has settled, and is hatched. Newer is the bucket still filling up, a closed one still settling (late spans can still
 * land in it), and any after them, which hadn't begun as of then (a browser's clock ahead of the server's draws a range
 * past its as_of). Ingestion lag
 * would otherwise put a hatch on the right edge of every fine chart, and that reads as an outage.
 * Each bucket's end is its full one, on the buckets' own grid, the one their points are on, wherever the range starts,
 * as the platform's is, though the range cut it short. With no bucket size, a point is an instant, and no bucket is
 * filling up or settling.
 */
export function gapRanges(
  times: number[],
  from: number,
  to: number,
  maxStep: number,
  bucketMs = 0,
  now = Infinity,
  settle = 0,
): [number, number][] {
  const sorted = [...times].sort((a, b) => a - b)
  const step = Math.max(bucketMs, 0)
  // Each edge: where data stops or starts. The range's start and end are both; a point starts its bucket and ends it
  const anchors: { at: number; end: number }[] = [
    { at: from, end: from },
    ...sorted.map(t => ({ at: Math.min(Math.max(t, from), to), end: Math.min(Math.max(t + step, from), to) })),
    { at: to, end: to },
  ]
  const gaps: [number, number][] = []
  for (let i = 1; i < anchors.length; i++) {
    const a = anchors[i - 1] as { at: number; end: number }
    const b = anchors[i] as { at: number; end: number }
    // With a bucket size, the range's own start and end are bucket edges, not points: any time between one and the
    // nearest bucket with data is a bucket, or the part of one in the range, with none, and hatched, however short. A
    // start taken for a point needed the first point more than `maxStep` after it, so a lone missing first bucket
    // (and a missing last one cut short at the range's end) went unhatched
    const atAnEnd = step > 0 && (i === 1 || i === anchors.length - 1)
    // Between points, as far apart as they were before: only where they're wider apart than that does the hatch go,
    // from the end of the bucket before to the start of the one after
    if ((atAnEnd || b.at - a.at > maxStep) && b.at > a.end) gaps.push([a.end, b.at])
  }
  // Hatched only up to the first bucket that hadn't closed `settle` before now: the one settling, or still filling up,
  // and everything after it, taken out of any gap. On the buckets' own grid, which every point is on (it starts its
  // bucket), not on the range's start: the service page's range starts where the top bar's does, between its buckets'
  // edges. With no point, the range's start. A bucket closed exactly `settle` before now has settled
  if (!(step > 0)) return gaps
  const grid = sorted[0] ?? from
  const settled = now - Math.max(settle, 0)
  const newer = grid + Math.floor((settled - grid) / step) * step
  return gaps.flatMap(([a, b]): [number, number][] => (a >= newer ? [] : [[a, Math.min(b, newer)]]))
}

/** Whether any series has a value inside [from, to]: without one the chart shows its empty state. */
export function hasChartData({ series, from, to, bucketMs }: Pick<TimeChartData, 'series' | 'from' | 'to' | 'bucketMs'>) {
  const f = toMs(from)
  const t = toMs(to)
  return series.some(s => s.points.some(([time, v]) => inRange(toMs(time), v, f, t, bucketMs)))
}

function niceStep(raw: number): number {
  const exp = Math.pow(10, Math.floor(Math.log10(raw)))
  const f = raw / exp
  return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * exp
}

const tidy = (n: number) => Number(n.toPrecision(12))

/**
 * The y axis fits the data, but a target outside it would be drawn off the plot,
 * so the axis stretches to show it, on a round number.
 */
export function yBounds(
  values: number[],
  target: number | undefined,
  yMin: number | undefined,
  yMax: number | undefined,
): { min?: number; max?: number } {
  let min = yMin
  let max = yMax
  if (target == null || !values.length) return { min, max }
  // A loop, not Math.min(...values): 90 days at one minute is more arguments than a call takes
  let lo = yMin ?? Infinity
  let hi = yMax ?? -Infinity
  for (const v of values) {
    if (v < lo) lo = v
    if (v > hi) hi = v
  }
  const span = Math.max(hi, target) - Math.min(lo, target) || Math.abs(target) || 1
  const step = niceStep(span / 10)
  if (min == null && target < lo) min = tidy(Math.floor((target - span * 0.08) / step) * step)
  if (max == null && target > hi) max = tidy(Math.ceil((target + span * 0.08) / step) * step)
  return { min, max }
}

// The y axis's ticks: how many it splits into, and how many places ECharts rounds its top to
const Y_SPLIT = 4

/**
 * The top the y axis picks for itself, from `lo` (its set bottom) to `hi` (the highest value), as ECharts picks it for a
 * value axis with a set min (IntervalScale.calcNiceExtent): a tick interval of a nice quarter of the span, and the top on
 * the first tick at or above `hi`. All values the same stretches the span to half their size, or to 1 at 0.
 */
export function yAutoTop(lo: number, hi: number, minInterval?: number): number {
  let top = hi
  if (top === lo) top = lo !== 0 ? lo + Math.abs(lo) / 2 : 1
  if (!(top > lo)) return top
  let interval = echarts.number.nice((top - lo) / Y_SPLIT, true)
  if (minInterval != null && interval < minInterval) interval = minInterval
  const places = echarts.number.getPrecision(interval) + 2
  return echarts.number.round(Math.ceil(top / interval) * interval, places)
}

/**
 * The y axis's ends with a cap: a set top over the cap comes down to it, and where the axis would pick a top over it,
 * the cap is the top, with ticks every quarter from the bottom unless `yInterval` says otherwise. Without a cap, or a
 * set bottom to measure the axis's own pick from, the ends as they were.
 */
export function capYAxis(
  bounds: { min?: number; max?: number },
  values: number[],
  cap: number | undefined,
  yInterval: number | undefined,
  minInterval: number | undefined,
): { min?: number; max?: number; interval?: number } {
  const { min, max } = bounds
  if (cap == null) return { min, max, interval: yInterval }
  if (max != null) return { min, max: Math.min(max, cap), interval: yInterval }
  if (min == null) return { min, max, interval: yInterval }
  let hi = -Infinity
  for (const v of values) if (v > hi) hi = v
  if (!Number.isFinite(hi)) hi = min
  if (yAutoTop(min, Math.max(hi, min), minInterval) <= cap) return { min, max, interval: yInterval }
  return { min, max: cap, interval: yInterval ?? tidy((cap - min) / Y_SPLIT) }
}

/**
 * Which lines keep a label: the highest always, then each that clears the one above it.
 * Without a scale to measure by, all of them.
 */
export function clearLineLabels(values: number[], pxPerUnit: number | null): Set<number> {
  if (pxPerUnit == null) return new Set(values)
  const kept = new Set<number>()
  let above = Infinity
  for (const v of [...values].sort((a, b) => b - a)) {
    if ((above - v) * pxPerUnit < LINE_LABEL_PX) continue
    kept.add(v)
    above = v
  }
  return kept
}

/**
 * Which deploys keep a label, by their index: the latest always, then each, going back, whose label clears the last
 * one kept. A label is centred on its line, `widthPx` wide; `pxPerMs` is the x axis's scale. Without a scale to
 * measure by, all of them. Every deploy keeps its line either way.
 */
export function clearDeployLabels(deploys: { at: number; widthPx: number }[], pxPerMs: number | null): Set<number> {
  if (pxPerMs == null) return new Set(deploys.map((_, i) => i))
  const kept = new Set<number>()
  let right: { at: number; widthPx: number } | null = null
  const latestFirst = deploys.map((d, i) => ({ ...d, i })).sort((a, b) => b.at - a.at || b.i - a.i)
  for (const d of latestFirst) {
    if (right && (right.at - d.at) * pxPerMs < (right.widthPx + d.widthPx) / 2 + DEPLOY_LABEL_GAP_PX) continue
    kept.add(d.i)
    right = d
  }
  return kept
}

let textMeasure: OffscreenCanvasRenderingContext2D | null | undefined

/**
 * A label's width in pixels, in ECharts' default font at this size and weight. Without a canvas to measure on (jsdom),
 * about 0.6 of the font size a character.
 */
export function labelWidthPx(text: string, fontPx: number, fontWeight?: number): number {
  if (textMeasure === undefined) {
    textMeasure = typeof OffscreenCanvas === 'undefined' ? null : new OffscreenCanvas(1, 1).getContext('2d')
  }
  if (!textMeasure) return text.length * fontPx * 0.6
  textMeasure.font = `${fontWeight ? `${fontWeight} ` : ''}${fontPx}px sans-serif`
  return textMeasure.measureText(text).width
}

function defaultFormat(v: number): string {
  return Math.abs(v) >= 100 ? String(Math.round(v)) : String(Number(v.toFixed(2)))
}

/** Axis ticks: the date at midnight, the time otherwise. */
export function formatAxisTime(ms: number): string {
  const d = dayjs(ms)
  if (d.hour() === 0 && d.minute() === 0 && d.second() === 0) return d.format('D MMM')
  return d.second() ? d.format('HH:mm:ss') : d.format('HH:mm')
}

/** A time to the minute, in the browser's local time: "12 Nov 14:20". */
function atMinute(t: number): string {
  return dayjs(t).format('D MMM HH:mm')
}

/** The time of a series' point, as the option holds it: [t, v] or { value: [t, v] }. */
function pointTime(p: unknown): number {
  const value = Array.isArray(p) ? p : (p as { value?: unknown } | null)?.value
  return Array.isArray(value) && typeof value[0] === 'number' ? value[0] : NaN
}

/** The times in a sorted list nearest `t`: one, or two at a tie. */
function nearestTimes(sorted: number[], t: number): number[] {
  let lo = 0
  let hi = sorted.length
  while (lo < hi) {
    const mid = (lo + hi) >> 1
    if ((sorted[mid] as number) < t) lo = mid + 1
    else hi = mid
  }
  const before = sorted[lo - 1]
  const after = sorted[lo]
  if (before == null) return after == null ? [] : [after]
  if (after == null) return [before]
  const d = t - before - (after - t)
  return d < 0 ? [before] : d > 0 ? [after] : [before, after]
}

function escapeHtml(s: string): string {
  return s.replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`)
}

/** A light hatch for "no data", as an SVG tile so it needs no canvas to build. */
function hatchPattern(p: ChartPalette) {
  const svg =
    `<svg xmlns='http://www.w3.org/2000/svg' width='6' height='6'>` +
    `<rect width='6' height='6' fill='${p.hatch}'/>` +
    `<path d='M-1 1l2-2M0 6l6-6M5 7l2-2' stroke='${p.nodata}' stroke-width='1'/></svg>`
  return { image: `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`, repeat: 'repeat' as const }
}

type SeriesOption = LineSeriesOption | ScatterSeriesOption
/** A line's figure at its last point, as ECharts takes it. */
type EndLabel = NonNullable<LineSeriesOption['endLabel']>

/**
 * The ECharts option for a time chart. Lines are never smoothed and never bridge a gap:
 * missing buckets break the line and are hatched, and a bucket that hasn't finished
 * yet is drawn dashed, because its value will still move.
 */
/** About one date label per this many pixels of chart. */
const PX_PER_TICK = 100
const GRID_BOTTOM = 4
/** Left of the y axis's labels. */
const GRID_LEFT = 4
/** The x axis's labels, under the plot. */
const X_AXIS_PX = 22
/** A line's label sits on it: another line nearer than this would draw over it. */
const LINE_LABEL_PX = 14
/** Right of the plot. */
const GRID_RIGHT = 16
/** The y axis's labels and their margin, left of the plot, until it's drawn: about what "99.95%" takes. */
const Y_AXIS_PX = 48
/** A deploy's version, above its line. */
const DEPLOY_LABEL_FONT_PX = 10
/** The least room between two deploys' labels. */
const DEPLOY_LABEL_GAP_PX = 6
/** The target's label, in its font, and how far it sits from its line and from the end of the plot it's at. */
const TARGET_LABEL_FONT_PX = 11
const TARGET_LABEL_DISTANCE_PX = 5
const TARGET_LABEL_PADDING_PX = 1
/** A line of a label's words at 10 or 11 px, with a little to spare. */
const LABEL_LINE_PX = 13
/** How far above its line the target's label reaches: its distance, its padding and its words' line. */
const TARGET_LABEL_RISE_PX = TARGET_LABEL_DISTANCE_PX + 2 * TARGET_LABEL_PADDING_PX + LABEL_LINE_PX
/**
 * A line's figure at its last point ("21.0%"): right-aligned this far past the point, its words' bottom this far above
 * it, or their top this far under it.
 */
const END_LABEL_FONT_PX = 11
const END_LABEL_FONT_WEIGHT = 600
const END_LABEL_DISTANCE_PX = 8
const END_LABEL_RISE_PX = 4
/** The least room between the target's label and a line's figure, or a gap's "No data". */
const END_LABEL_GAP_PX = 2
/** A gap's "No data", in its font, and how far from the plot's top or bottom it sits there. */
const NO_DATA_FONT_PX = 11
const NO_DATA_DISTANCE_PX = 5
/**
 * The target's words are stroked this wide in the plot's background colour before they're filled: half of it, 2.5 px,
 * shows round the letters as a halo, so a series crossing the label is hidden only under them. A line's end figure that
 * the target's line crosses has the same.
 */
const TARGET_WORDS_HALO_STROKE_PX = 5
/**
 * Bottom to top: the hatch (ECharts' markArea, 1); the target's line, the deploys' lines and the other lines, with the
 * target label's box; the series; the target label's words. All on one zlevel, so z alone orders them.
 */
const MARK_LINES_Z = 2
const SERIES_Z = 3
const TARGET_WORDS_Z = 4
/**
 * A deploy's line is a pixel wide, drawn on the pixel grid: a pointer anywhere on it can be up to this far from the
 * deploy's time.
 */
const DEPLOY_LINE_HOVER_PX = 1

/**
 * How many x-axis ticks to ask for at this width. ECharts picks the interval from the
 * whole chart and then hides labels that collide, which spaces a narrow chart's dates
 * unevenly; asking for fewer keeps them evenly spaced.
 */
export function tickCount(widthPx: number | undefined): number | undefined {
  if (!widthPx) return undefined
  return Math.max(2, Math.min(8, Math.floor(widthPx / PX_PER_TICK)))
}

/** How the chart is laid out and driven, beside what it draws. */
export interface TimeChartLayout {
  widthPx?: number
  heightPx?: number
  /**
   * The chart puts the tooltip where it goes, not ECharts, which follows the pointer to the nearest point:
   * a chart a reader picks on shows the bucket under the pointer, the one its band covers there. ECharts
   * still snaps the tooltip to the nearest point, so each bucket with none, a gap, gets a point with no
   * value at its own: the tooltip there reads "12 Nov 14:30 · No data", not another bucket's figures.
   */
  tipByBucket?: boolean
  /** Room left of the y axis's labels, so the plot starts where another chart's does (AlignedTimeCharts). */
  padLeftPx?: number
  /**
   * How much narrower than the chart its plot was last drawn, less padLeftPx: the y axis's labels and the margins. Until
   * it's drawn, an estimate.
   */
  plotInsetPx?: number
  /** How far below the plot's top the target's line was last drawn; unknown until it's drawn. */
  targetDepthPx?: number
}

/** A label's room in the plot: across from the plot's left end, down from the target's line. */
interface LabelBox {
  left: number
  right: number
  top: number
  bottom: number
}

/** Two labels' boxes meet, or come nearer than the gaps across and down. */
function boxesMeet(a: LabelBox, b: LabelBox, gapX: number, gapY: number): boolean {
  return a.left < b.right + gapX && b.left < a.right + gapX && a.top < b.bottom + gapY && b.top < a.bottom + gapY
}

/** A straight piece of a line, from one point to the next, runs through the box: some of it inside, not just on its edge. */
function runsThrough(box: LabelBox, [x1, y1]: Pt, [x2, y2]: Pt): boolean {
  // How far along the piece it is inside each of the box's four edges, from 0 at its start to 1 at its end
  let enter = 0
  let leave = 1
  const dx = x2 - x1
  const dy = y2 - y1
  for (const [step, room] of [
    [-dx, x1 - box.left],
    [dx, box.right - x1],
    [-dy, y1 - box.top],
    [dy, box.bottom - y1],
  ] as const) {
    if (step === 0) {
      if (room <= 0) return false
    } else if (step < 0) enter = Math.max(enter, room / step)
    else leave = Math.min(leave, room / step)
  }
  return enter < leave
}

export function buildTimeChartOption(
  data: TimeChartData,
  palette: ChartPalette,
  layout: TimeChartLayout = {},
): TimeChartOption {
  const from = toMs(data.from)
  const to = toMs(data.to)
  const now = data.now ?? Date.now()
  const bucketMs = data.bucketMs
  const maxStep = bucketMs > 0 ? bucketMs * GAP_FACTOR : Infinity
  const fmt = data.formatValue ?? defaultFormat
  const deploys = (data.deploys ?? [])
    .map(d => ({ at: toMs(d.at), label: d.label }))
    .filter(d => d.at >= from && d.at <= to)

  const series: SeriesOption[] = []
  const allTimes: number[] = []
  const allValues: number[] = []
  const partialTimes = new Set<number>()
  // Each line's figure at its last point, where it's drawn: the line's time and value there, its width, and its label,
  // placed once the plot's scale is known
  const endFigures: { at: number; value: number; widthPx: number; under: boolean; label: EndLabel }[] = []

  data.series.forEach((s, i) => {
    const id = `s${i}`
    const color = palette[TONE[s.tone ?? (i === 0 ? 'accent' : 'text-3')]]
    const points = cleanPoints(s.points, from, to, bucketMs)
    for (const [t, v] of points) {
      allTimes.push(t)
      allValues.push(v)
    }

    const runs = splitRuns(points, maxStep)
    const lastRun = runs[runs.length - 1]
    const lastPoint = lastRun?.[lastRun.length - 1]
    const partial = !data.readings && lastPoint != null && bucketMs > 0 && lastPoint[0] + bucketMs > now
    if (partial) partialTimes.add(lastPoint[0])

    // The unfinished bucket gets its own dashed segment from the point before it
    let dashed: Pt[] | null = null
    const lineRuns = runs.filter(r => r.length > 1)
    if (partial && lastRun && lastRun.length > 1) {
      dashed = lastRun.slice(-2)
      lineRuns[lineRuns.length - 1] = lastRun.slice(0, -1)
    }

    const line: DataPt[] = []
    lineRuns.forEach((run, k) => {
      const prevRun = lineRuns[k - 1]
      const prevEnd = prevRun?.[prevRun.length - 1]
      const start = run[0]
      // A null between runs is what breaks the line (connectNulls is off)
      if (prevEnd && start) line.push([(prevEnd[0] + start[0]) / 2, null])
      line.push(...run)
    })

    const common = { name: s.name, smooth: false, showSymbol: false, connectNulls: false, itemStyle: { color }, z: SERIES_Z }
    // At the solid line's last point: an unfinished bucket's dashed segment, or a point on its own, has none
    const lastLine = lineRuns[lineRuns.length - 1]
    const lineEnd = lastLine?.[lastLine.length - 1]
    const endLabel: EndLabel | undefined = s.endLabel
      ? {
          show: true,
          formatter: () => s.endLabel as string,
          color: palette.text,
          fontSize: END_LABEL_FONT_PX,
          fontWeight: END_LABEL_FONT_WEIGHT,
          align: 'right',
          verticalAlign: 'bottom',
          distance: END_LABEL_DISTANCE_PX,
          offset: [0, -END_LABEL_RISE_PX],
        }
      : undefined
    if (s.endLabel && endLabel && lineEnd) {
      endFigures.push({
        at: lineEnd[0],
        value: lineEnd[1],
        widthPx: labelWidthPx(s.endLabel, END_LABEL_FONT_PX, END_LABEL_FONT_WEIGHT),
        under: false,
        label: endLabel,
      })
    }
    series.push({ ...common, id, type: 'line', data: line, lineStyle: { color, width: 1.5 }, endLabel })
    if (dashed) {
      // Same name, so the tooltip shows the series once
      series.push({ ...common, id: `${id}:partial`, type: 'line', data: dashed, lineStyle: { color, width: 1.5, type: 'dashed' } })
    }

    // A point with gaps on both sides has no line to sit on: draw it as a dot
    const isolated = runs.filter(r => r.length === 1).map(r => r[0] as Pt)
    if (isolated.length) {
      series.push({
        id: `${id}:points`,
        name: s.name,
        type: 'scatter',
        z: SERIES_Z,
        symbolSize: 5,
        itemStyle: { color },
        data: isolated.map(p => (partial && p === lastPoint ? { value: p, symbol: 'emptyCircle' } : p)),
      })
    }
  })

  const yMinInterval = data.yWhole ? 1 : undefined
  const { min: yMinBound, max: yMaxBound, interval: yIntervalSet } = capYAxis(
    yBounds(allValues, data.target?.value, data.yMin, data.yMax),
    allValues,
    data.yCap,
    data.yInterval,
    yMinInterval,
  )

  // The plot's height and the y axis's scale, by its set ends: unknown where either end is left to the axis
  const gridTop = deploys.length ? 22 : 12
  const plotPx = layout.heightPx == null ? null : layout.heightPx - gridTop - GRID_BOTTOM - X_AXIS_PX
  const pxPerUnit = plotPx != null && yMinBound != null && yMaxBound != null && yMaxBound > yMinBound ? plotPx / (yMaxBound - yMinBound) : null

  // A line's end figure goes on the side of the line's end away from the target's line: under the end where the
  // target's line, above the end, would run through its words, otherwise above it. Where there's no room under the end
  // inside the plot, it stays above, stroked round with the target's words' halo, so the target's line breaks around it
  // instead of running through it
  if (data.target && plotPx != null && pxPerUnit != null && yMaxBound != null) {
    for (const f of endFigures) {
      const lineAbovePx = (data.target.value - f.value) * pxPerUnit
      if (lineAbovePx <= END_LABEL_RISE_PX || lineAbovePx >= END_LABEL_RISE_PX + LABEL_LINE_PX) continue
      const roomUnderPx = plotPx - (yMaxBound - f.value) * pxPerUnit
      if (roomUnderPx >= END_LABEL_RISE_PX + LABEL_LINE_PX) {
        f.under = true
        Object.assign(f.label, { verticalAlign: 'top', offset: [0, END_LABEL_RISE_PX] })
      } else {
        Object.assign(f.label, { textBorderColor: palette.surface, textBorderWidth: TARGET_WORDS_HALO_STROKE_PX })
      }
    }
  }

  // The x axis's scale across the plot as it was drawn: until it's drawn, its room beside the plot estimated
  const insetPx = layout.plotInsetPx ?? GRID_LEFT + GRID_RIGHT + Y_AXIS_PX
  const plotWidthPx = layout.widthPx ? layout.widthPx - (layout.padLeftPx ?? 0) - insetPx : 0
  const pxPerMs = plotWidthPx > 0 && to > from ? plotWidthPx / (to - from) : null

  // Marks ride on the first series that draws something
  const anchor =
    series.find(s => s.type === 'line' && Array.isArray(s.data) && s.data.length > 0) ?? series[0]
  if (anchor) {
    // Hatched where no data came in buckets settled as the figures were read, by the chart's now: never one still
    // filling up or settling, nor any after them
    const settle = data.settleMs != null && Number.isFinite(data.settleMs) ? data.settleMs : 0
    const gaps = gapRanges([...new Set(allTimes)], from, to, maxStep, data.readings ? 0 : bucketMs, now, settle)
    const range = to - from
    // Name a gap only where there's room for the words
    const named = (a: number, b: number) => range > 0 && (b - a) / range >= 0.12
    // Where a series is labelled at its end, the target's label goes to the line's start, so the two never meet
    const targetAtStart = data.target != null && data.series.some(s => s.endLabel)
    // Where a bound is left to the axis, the plot runs over the data and the line: their edge stands in for it
    let plotMin = yMinBound
    let plotMax = yMaxBound
    if (targetAtStart && data.target && (plotMin == null || plotMax == null)) {
      let lo = data.target.value
      let hi = data.target.value
      for (const v of allValues) {
        if (v < lo) lo = v
        if (v > hi) hi = v
      }
      plotMin ??= lo
      plotMax ??= hi
    }
    // On a chart whose target label sits at the line's start, a gap's "No data" goes in the half of the plot away
    // from the line: the top when the line is under the plot's middle, otherwise the bottom
    const noDataAt =
      targetAtStart && data.target && plotMin != null && plotMax != null && plotMax > plotMin
        ? (data.target.value - plotMin) / (plotMax - plotMin) >= 0.5 ? 'insideBottom' : 'insideTop'
        : 'inside'
    anchor.markArea = {
      silent: true,
      animation: false,
      itemStyle: { color: hatchPattern(palette) },
      label: { show: false },
      data: gaps.map(([a, b]) => [
        {
          name: NO_DATA,
          xAxis: a,
          label: { show: named(a, b), position: noDataAt, color: palette.text3, fontSize: NO_DATA_FONT_PX },
        },
        { xAxis: b },
      ]),
    }

    const lines: NonNullable<MarkLineComponentOption['data']> = []
    const labelled = clearLineLabels((data.lines ?? []).map(l => l.value), pxPerUnit)
    // Every deploy keeps its line; its version shows where it clears the ones next to it, measured across the plot
    const measuredDeploys = deploys.map(d => ({ at: d.at, widthPx: labelWidthPx(d.label, DEPLOY_LABEL_FONT_PX) }))
    const versioned = clearDeployLabels(measuredDeploys, pxPerMs)
    // The target's label sits above its line at the plot's right end, or at its start where a series has an end label,
    // or under it where the page puts it there. It takes the first place, of that one, the other side of its line, then
    // either side moved along its line, that has no other words in it and no plotted line running through its words.
    // The other words are a deploy's version over the plot's top, as it reaches out of the plot above its line near the
    // top, a line's figure at its last point and a gap's "No data". A place moved along its line is away from its end,
    // clear of the figures there, for where a figure would meet it on both sides, as one that stays above its end across
    // the line does. Where no place is clear of the plotted lines, it takes the first that is clear of other words, the
    // halo round its words hiding the line under them
    let targetBelow = !!data.target?.labelBelow
    let targetInsetPx = TARGET_LABEL_DISTANCE_PX
    if (data.target) {
      const target = data.target
      const widthPx = labelWidthPx(target.label, TARGET_LABEL_FONT_PX) + 2 * TARGET_LABEL_PADDING_PX
      const boxAt = (below: boolean, insetPx: number): LabelBox => ({
        left: targetAtStart ? insetPx : plotWidthPx - insetPx - widthPx,
        right: targetAtStart ? insetPx + widthPx : plotWidthPx - insetPx,
        top: below ? TARGET_LABEL_DISTANCE_PX : -TARGET_LABEL_RISE_PX,
        bottom: below ? TARGET_LABEL_RISE_PX : -TARGET_LABEL_DISTANCE_PX,
      })
      // The deploys' versions shown, all over the plot's top
      const versions: LabelBox[] = []
      if (pxPerMs != null && layout.targetDepthPx != null) {
        const top = -layout.targetDepthPx
        measuredDeploys.forEach((d, i) => {
          const x = (d.at - from) * pxPerMs
          if (versioned.has(i)) versions.push({ left: x - d.widthPx / 2, right: x + d.widthPx / 2, top: -Infinity, bottom: top })
        })
      }
      // The lines' figures, measured by the y axis's set ends, above or under their ends; across the whole plot until
      // its width is known
      const figures: LabelBox[] =
        pxPerUnit == null
          ? []
          : endFigures.map(f => {
              const right = pxPerMs == null ? null : (f.at - from) * pxPerMs + END_LABEL_DISTANCE_PX
              const end = (target.value - f.value) * pxPerUnit
              const top = f.under ? end + END_LABEL_RISE_PX : end - END_LABEL_RISE_PX - LABEL_LINE_PX
              return { left: right == null ? -Infinity : right - f.widthPx, right: right ?? Infinity, top, bottom: top + LABEL_LINE_PX }
            })
      // The gaps' "No data", named in the plot's middle, or by its top or bottom, by the target's line on the plot as it
      // was drawn or as the y axis's set ends put it; none until the plot's size is known
      const depthPx = layout.targetDepthPx ?? (pxPerUnit != null && yMaxBound != null ? (yMaxBound - target.value) * pxPerUnit : null)
      const noData: LabelBox[] = []
      if (pxPerMs != null && plotPx != null && depthPx != null) {
        const widthPx = labelWidthPx(NO_DATA, NO_DATA_FONT_PX)
        const top =
          noDataAt === 'insideTop'
            ? NO_DATA_DISTANCE_PX - depthPx
            : noDataAt === 'insideBottom'
              ? plotPx - NO_DATA_DISTANCE_PX - LABEL_LINE_PX - depthPx
              : (plotPx - LABEL_LINE_PX) / 2 - depthPx
        for (const [a, b] of gaps) {
          if (!named(a, b)) continue
          const x = ((a + b) / 2 - from) * pxPerMs
          noData.push({ left: x - widthPx / 2, right: x + widthPx / 2, top, bottom: top + LABEL_LINE_PX })
        }
      }
      const clear = (box: LabelBox) =>
        !versions.some(v => boxesMeet(box, v, DEPLOY_LABEL_GAP_PX, 0)) &&
        !figures.some(f => boxesMeet(box, f, END_LABEL_GAP_PX, END_LABEL_GAP_PX)) &&
        !noData.some(n => boxesMeet(box, n, END_LABEL_GAP_PX, END_LABEL_GAP_PX))
      // The series' lines, solid and dashed, as pieces from one point to the next, by the plot's scale both ways: none
      // until it's known
      const plotted: [Pt, Pt][] = []
      if (pxPerMs != null && pxPerUnit != null) {
        for (const s of series) {
          if (s.type !== 'line' || !Array.isArray(s.data)) continue
          let prev: Pt | null = null
          for (const point of s.data as DataPt[]) {
            const here: Pt | null = point[1] == null ? null : [(point[0] - from) * pxPerMs, (target.value - point[1]) * pxPerUnit]
            if (prev && here) plotted.push([prev, here])
            prev = here
          }
        }
      }
      // A plotted line runs through the label's words: its box less its padding above and below
      const lineThrough = (box: LabelBox) => {
        const words = { ...box, top: box.top + TARGET_LABEL_PADDING_PX, bottom: box.bottom - TARGET_LABEL_PADDING_PX }
        return plotted.some(([a, b]) => runsThrough(words, a, b))
      }
      // How far from its end of the plot the label sits, on this side of its line, to clear every figure there
      const pastFigures = (below: boolean): number | null => {
        let insetPx = TARGET_LABEL_DISTANCE_PX
        for (let k = 0; k <= figures.length; k++) {
          const box = boxAt(below, insetPx)
          const met = figures.filter(f => boxesMeet(box, f, END_LABEL_GAP_PX, END_LABEL_GAP_PX))
          if (!met.length) return insetPx > TARGET_LABEL_DISTANCE_PX && box.left >= 0 && box.right <= plotWidthPx ? insetPx : null
          insetPx = targetAtStart
            ? Math.max(...met.map(f => f.right)) + END_LABEL_GAP_PX
            : plotWidthPx - Math.min(...met.map(f => f.left)) + END_LABEL_GAP_PX
          if (!Number.isFinite(insetPx)) return null
        }
        return null
      }
      const side = !!target.labelBelow
      const places: [below: boolean, insetPx: number | null][] = [
        [side, TARGET_LABEL_DISTANCE_PX],
        [!side, TARGET_LABEL_DISTANCE_PX],
        [side, pastFigures(side)],
        [!side, pastFigures(!side)],
      ]
      const open = places.filter((p): p is [boolean, number] => p[1] != null && clear(boxAt(p[0], p[1])))
      const place = open.find(p => !lineThrough(boxAt(p[0], p[1]))) ?? open[0]
      if (place) [targetBelow, targetInsetPx] = place
    }
    // Its box, in the plot's background colour, is drawn here with the lines, under the series; its words over the
    // series, on their own below
    const targetLabel = {
      formatter: '{b}',
      position: `inside${targetAtStart ? 'Start' : 'End'}${targetBelow ? 'Bottom' : 'Top'}` as const,
      fontSize: TARGET_LABEL_FONT_PX,
      distance: [targetInsetPx, TARGET_LABEL_DISTANCE_PX],
      padding: [TARGET_LABEL_PADDING_PX, 2],
    }
    if (data.target) {
      lines.push({
        name: data.target.label,
        yAxis: data.target.value,
        lineStyle: { color: palette.text3, type: 'dashed', width: 1 },
        // The box alone: its words would be under the series
        label: { ...targetLabel, color: 'transparent', backgroundColor: palette.surface },
      })
    }
    for (const l of data.lines ?? []) {
      lines.push({
        name: l.label,
        yAxis: l.value,
        lineStyle: { color: palette.text3, type: 'dashed', width: 1 },
        label: { show: labelled.has(l.value), formatter: '{b}', position: 'insideEndTop', color: palette.text3, fontSize: 11 },
      })
    }
    deploys.forEach((d, i) => {
      lines.push({
        name: d.label,
        xAxis: d.at,
        lineStyle: { color: palette.accent, type: 'solid', width: 1, opacity: 0.8 },
        label: { show: versioned.has(i), formatter: '{b}', position: 'end', color: palette.accent, fontSize: DEPLOY_LABEL_FONT_PX, distance: 3 },
      })
    })
    anchor.markLine = {
      // Under the series, over the hatch. Its own labels draw over its lines
      z: MARK_LINES_Z,
      silent: true,
      animation: false,
      symbol: ['none', 'none'],
      emphasis: { disabled: true },
      data: lines,
    }

    // The target label's words, over the series, on its line drawn again unseen, so they sit on their box: stroked
    // round in the plot's background colour, so a series crossing the label is hidden only under the letters
    if (data.target) {
      series.push({
        id: 'target',
        type: 'line',
        data: [],
        silent: true,
        markLine: {
          z: TARGET_WORDS_Z,
          silent: true,
          animation: false,
          symbol: ['none', 'none'],
          emphasis: { disabled: true },
          data: [
            {
              name: data.target.label,
              yAxis: data.target.value,
              lineStyle: { opacity: 0 },
              // Seen, though the line isn't: a mark's label takes its line's opacity otherwise
              label: {
                ...targetLabel,
                color: palette.text3,
                opacity: 1,
                textBorderColor: palette.surface,
                textBorderWidth: TARGET_WORDS_HALO_STROKE_PX,
              },
            },
          ],
        },
      })
    }
  }

  // The tooltip the chart puts on a bucket snaps to the nearest point any series has, which over a gap is
  // another bucket's. A point with no value at each bucket that has none, drawn nowhere, keeps it on its own
  const buckets = layout.tipByBucket ? chartBuckets(data) : []
  if (layout.tipByBucket) {
    const held = new Set(allTimes.map(t => bucketUnder(buckets, t)))
    const empty = buckets.filter((_, i) => !held.has(i))
    if (empty.length) series.push({ id: 'gaps', type: 'line', data: empty.map((b): DataPt => [b.at, null]), showSymbol: false, silent: true })
  }

  // The tooltip lists a deploy under the point nearest its time: with a point at every bucket, within half a bucket
  // before or after the point the pointer snaps to, so hovering a deploy's line always names it, whichever side of its
  // bucket's middle it is. The pointer snaps to the nearest point any series has, one with no value included, however
  // far that is: past the last point, before the first or across a gap, the deploy is under the point nearest it there.
  // On a chart whose tooltip is on the bucket under the pointer, the pointer snaps to that bucket's point from anywhere
  // in the bucket, so it lists the deploys in the bucket. Either way give or take the pixel a deploy's line is drawn on
  const slackMs = pxPerMs ? DEPLOY_LINE_HOVER_PX / pxPerMs : 0
  const snapTimes = [...new Set(series.flatMap(s => (Array.isArray(s.data) ? s.data : []).map(pointTime)))]
    .filter(Number.isFinite)
    .sort((a, b) => a - b)
  const deploysUnder = (at: number): { at: number; label: string }[] => {
    if (buckets.length) {
      const near = buckets.reduce((a, b) => (Math.abs(b.at - at) < Math.abs(a.at - at) ? b : a))
      return deploys.filter(d => d.at >= near.from - slackMs && d.at < near.to + slackMs)
    }
    // The points the pointer can snap to from anywhere on the deploy's line, and every point between them
    return deploys.filter(d => {
      const first = nearestTimes(snapTimes, d.at - slackMs)[0]
      const after = nearestTimes(snapTimes, d.at + slackMs)
      const last = after[after.length - 1]
      return first != null && last != null && at >= first && at <= last
    })
  }

  const tooltipFormatter = (raw: TooltipComponentFormatterCallbackParams): string => {
    const list = Array.isArray(raw) ? raw : [raw]
    const seen = new Set<string>()
    let t: number | null = null
    const rows: string[] = []
    for (const p of list) {
      const value = p.value as DataPt | undefined
      const time = (p as { axisValue?: unknown }).axisValue
      if (t == null) t = typeof time === 'number' ? time : (value?.[0] ?? null)
      const v = value?.[1]
      if (v == null || !Number.isFinite(v)) continue
      const key = String(p.seriesId ?? p.seriesName).split(':')[0] as string
      if (seen.has(key)) continue
      seen.add(key)
      t = value?.[0] ?? t
      // The series' own words for the point, where it has them: its index is its id's ("s0")
      const own = /^s\d+$/.test(key) ? data.series[Number(key.slice(1))]?.formatPoint : undefined
      const figure = own && value != null ? own(value[0], v) : fmt(v)
      const color = typeof p.color === 'string' ? p.color : palette.text
      rows.push(
        `<div style="display:flex;align-items:center;gap:6px;font-size:12px;color:${palette.text}">` +
          `<span style="width:8px;height:2px;border-radius:1px;background:${color}"></span>` +
          `<span>${escapeHtml(p.seriesName ?? '')}</span>` +
          `<span style="margin-left:auto;padding-left:14px;font-weight:600;font-variant-numeric:tabular-nums">${escapeHtml(figure)}</span>` +
          `</div>`,
      )
    }
    if (t == null) return ''
    const head = (text: string) => `<div style="margin-bottom:4px;font-size:11px;color:${palette.text3}">${text}</div>`
    const at = t
    const deployRows = deploysUnder(at).map(
      d => `<div style="margin-top:4px;font-size:11px;color:${palette.accent}">Deploy ${escapeHtml(d.label)} · ${escapeHtml(atMinute(d.at))}</div>`,
    )
    if (!rows.length) return head(`${escapeHtml(atMinute(at))} · ${NO_DATA}`) + deployRows.join('')
    const when = data.readings
      ? escapeHtml(atMinute(at))
      : escapeHtml(formatBucket(at, bucketMs)) + (partialTimes.has(at) ? ` · ${IN_PROGRESS}` : '')
    return head(when) + rows.join('') + deployRows.join('')
  }

  const axisText = { color: palette.text3, fontSize: 11 }

  return {
    animation: false,
    // Labels stay inside the chart (ECharts 6's replacement for containLabel)
    grid: {
      top: deploys.length ? 22 : 12,
      right: GRID_RIGHT,
      bottom: GRID_BOTTOM,
      left: GRID_LEFT + (layout.padLeftPx ?? 0),
      outerBoundsMode: 'same',
      outerBoundsContain: 'axisLabel',
    },
    xAxis: {
      type: 'time',
      splitNumber: tickCount(layout.widthPx),
      min: from,
      max: to,
      axisLine: { lineStyle: { color: palette.line } },
      axisTick: { lineStyle: { color: palette.line } },
      axisLabel: { ...axisText, hideOverlap: true, formatter: formatAxisTime },
      splitLine: { show: false },
    },
    yAxis: {
      type: 'value',
      scale: true,
      min: yMinBound,
      max: yMaxBound,
      interval: yIntervalSet,
      minInterval: yMinInterval,
      splitNumber: Y_SPLIT,
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: { ...axisText, formatter: (v: number) => (data.formatAxis ?? fmt)(v) },
      splitLine: { lineStyle: { color: palette.line } },
    },
    tooltip: {
      trigger: 'axis',
      // Shown and hidden only by showTip and hideTip, the axis pointer with it. Left out otherwise: ECharts
      // keeps a key that's there, even undefined, over its default
      ...(layout.tipByBucket ? { triggerOn: 'none' as const } : {}),
      confine: true,
      backgroundColor: palette.surface,
      borderColor: palette.line,
      borderWidth: 1,
      padding: [6, 10],
      textStyle: { color: palette.text, fontSize: 12 },
      extraCssText: 'border-radius:8px;box-shadow:var(--shadow-pop);',
      axisPointer: { type: 'line', lineStyle: { color: palette.text3, width: 1 }, label: { show: false } },
      formatter: tooltipFormatter,
    },
    series,
  }
}

// ---------------------------------------------------------------------------
// Picking a bucket or a range
// ---------------------------------------------------------------------------

/** The plot's edges, in pixels from the chart's top left. */
export interface PlotBox {
  left: number
  right: number
  top: number
  bottom: number
}

type PlotChart = Pick<EChartsType, 'convertToPixel' | 'containPixel' | 'getHeight'>

/**
 * Where ECharts drew the plot. The x axis runs from `from` to `to`, so its ends are where those
 * times are; the top and bottom are found with containPixel, to a tenth of a pixel. Null until
 * the chart is drawn.
 */
export function measurePlot(chart: PlotChart, from: number, to: number): PlotBox | null {
  try {
    const left = chart.convertToPixel({ xAxisIndex: 0 }, from)
    const right = chart.convertToPixel({ xAxisIndex: 0 }, to)
    const height = chart.getHeight()
    if (!Number.isFinite(left) || !Number.isFinite(right) || !(right > left) || !(height > 0)) return null
    const x = (left + right) / 2
    const inside = (y: number) => chart.containPixel({ gridIndex: 0 }, [x, y])
    const middle = height / 2
    if (!inside(middle)) return null
    return { left, right, top: edge(inside, middle, 0), bottom: edge(inside, middle, height) }
  } catch {
    // Not laid out yet
    return null
  }
}

/** The last y from `from` toward `toward` that is still in the plot, to a tenth of a pixel. */
function edge(inside: (y: number) => boolean, from: number, toward: number): number {
  if (inside(toward)) return toward
  let a = from
  let b = toward
  while (Math.abs(b - a) > 1 / 128) {
    const mid = (a + b) / 2
    if (inside(mid)) a = mid
    else b = mid
  }
  return Math.round(a * 10) / 10
}

function samePlot(a: PlotBox | null, b: PlotBox | null): boolean {
  return a === b || (!!a && !!b && a.left === b.left && a.right === b.right && a.top === b.top && a.bottom === b.bottom)
}

/** Where time `t` is across the plot, the axis running from `from` to `to`. */
function xOnPlot(box: PlotBox, t: number, from: number, to: number): number {
  return box.left + ((t - from) / (to - from)) * (box.right - box.left)
}

/** A chart's size as ECharts last laid it out: the plot moves only with it, or with a new option. */
interface DrawnSize {
  width: number
  height: number
}

/** A touch that moves further than this is a scroll, not a tap. */
const TAP_SLOP_PX = 10
/** Words the live region already holds are cleared for this long before they're set again, so they're read again. */
const REREAD_MS = 100
/** The label above a range sits this far into the plot, as the design has it. */
const LABEL_INSET_PX = 6
/**
 * A band is drawn at least this wide, centred on its buckets, so a narrow one still shows: an hour on a 7-day
 * chart, or the live bucket, as long as it has run. The drawing only: a pointer picks by the buckets' own spans.
 */
const MIN_BAND_PX = 6

/**
 * Whether the element has the focus a keyboard gives: a click focuses the chart too, without it. Focus given back as by
 * a key (takesFocus's ring) counts, in a browser that marks it by its attribute too.
 */
function keyboardFocus(el: HTMLElement): boolean {
  try {
    return el.matches(FOCUS_VISIBLE)
  } catch {
    return true
  }
}

/** A range being picked, by its buckets' points: where it started, and where it is now. */
interface Pending {
  a: number
  b: number
}

interface Gesture {
  stop: () => void
  /** Stops it and drops what it was picking (Esc). */
  cancel: () => void
}

interface PickingInput {
  label: string
  figure: HTMLElement | null
  /** What the chart draws: the plot can move each time it changes. */
  option: TimeChartOption | null
  /** The buckets a reader picks, and a band covers: none on a chart that has neither. */
  buckets: readonly ChartBucket[]
  from: number
  to: number
  bucketMs: number
  readings?: boolean
  now?: number
  /** TimeChartProps has both or neither. */
  onSelect?: (from: Date, to: Date) => void
  selection?: TimeChartSelection | null
  describeSelection?: (from: Date, to: Date) => string
  onPending?: (range: TimeChartSelection | null) => void
}

/**
 * Clicking, dragging, tapping and the keys, over a chart drawn by ECharts. The pointer's time comes
 * from the plot's edges, which ECharts lays out; the band is drawn in HTML around its canvas.
 */
function usePicking({
  label,
  figure,
  option,
  buckets,
  from,
  to,
  bucketMs,
  readings,
  now,
  onSelect,
  selection,
  describeSelection,
  onPending,
}: PickingInput) {
  const picking = !!onSelect
  const banded = picking || selection != null
  const [chart, setChart] = useState<EChartsType | null>(null)
  const [plot, setPlot] = useState<PlotBox | null>(null)
  // Buckets by their points, which stay put when a refetch adds a bucket at the end
  const [cursor, setCursor] = useState<number | null>(null)
  const [anchor, setAnchor] = useState<number | null>(null)
  const [pending, setPending] = useState<Pending | null>(null)
  const [live, setLive] = useState('')
  const said = useRef('')
  const reread = useRef<number | undefined>(undefined)
  const gesture = useRef<Gesture | null>(null)
  const lastTap = useRef<number | null>(null)
  const labelRef = useRef<HTMLDivElement>(null)
  const [labelWidth, setLabelWidth] = useState(0)
  // The plot as last measured, and the chart's size then
  const measured = useRef<{ plot: PlotBox; size: DrawnSize } | null>(null)
  // The bucket whose tooltip the keys show, by its point: none once the chart loses focus or a pointer takes over
  const tipAt = useRef<number | null>(null)
  // Whether the pointer showed the tooltip, so leaving the plot puts it away
  const pointerTip = useRef(false)
  const selFrom = selection ? toMs(selection.from) : null
  const selTo = selection ? toMs(selection.to) : null
  const selected = useMemo(
    () => (selFrom == null || selTo == null ? null : bucketsIn(buckets, selFrom, selTo)),
    [buckets, selFrom, selTo],
  )

  // The page can move what's picked (a panel's Earlier and Later): the keys go on from there, and
  // focus comes back on it after the page drops it
  const pickedKey = selected
    ? `${(buckets[selected[0]] as ChartBucket).at}:${(buckets[selected[1]] as ChartBucket).at}`
    : null
  const [seenPick, setSeenPick] = useState(pickedKey)
  if (pickedKey !== seenPick) {
    setSeenPick(pickedKey)
    if (selected) {
      const inside = (at: number | null) => {
        const i = at == null ? -1 : bucketAt(buckets, at)
        return i >= selected[0] && i <= selected[1]
      }
      if (!inside(cursor) || !inside(anchor)) {
        setAnchor((buckets[selected[0]] as ChartBucket).at)
        setCursor((buckets[selected[1]] as ChartBucket).at)
      }
    }
  }

  /**
   * Measures the plot. When it has moved while the keys show a bucket's tooltip (the page widened as a panel
   * closed, with focus back on the chart), the tooltip goes back on that bucket, where it now is.
   */
  const measure = useCallback(() => {
    if (!chart || chart.isDisposed()) return
    const next = measurePlot(chart, from, to)
    // Not laid out yet: the draw that lays it out measures again
    if (!next) return
    const before = measured.current?.plot ?? null
    measured.current = { plot: next, size: { width: chart.getWidth(), height: chart.getHeight() } }
    if (samePlot(before, next)) return
    setPlot(next)
    const at = tipAt.current
    if (before && at != null && figure != null && figure === document.activeElement) {
      chart.dispatchAction({ type: 'showTip', x: xOnPlot(next, at, from, to), y: (next.top + next.bottom) / 2 })
    }
  }, [chart, from, to, figure])

  // The plot moves with the option (the data, the axis labels) and with the chart's size. echarts-for-react
  // draws a new option as it hands it over, before this runs
  useLayoutEffect(() => {
    if (banded) measure()
  }, [banded, measure, option])

  // A new size is drawn after: measure on the draw that follows it. Other draws, such as a hover's, leave the plot be
  useEffect(() => {
    if (!chart || !banded) return
    const onDrawn = () => {
      const size = measured.current?.size
      if (chart.isDisposed()) return
      if (!size || size.width !== chart.getWidth() || size.height !== chart.getHeight()) measure()
    }
    chart.on('finished', onDrawn)
    return () => {
      chart.off('finished', onDrawn)
    }
  }, [chart, banded, measure])

  // A drag still going when the chart goes away stops listening. The gesture is read when the
  // chart unmounts, not now: it's whichever one is going then.
  useEffect(() => {
    const going = gesture
    const words = reread
    return () => {
      going.current?.stop()
      window.clearTimeout(words.current)
    }
  }, [])

  /** Sets the live region's words; the words it already holds are cleared first, or they wouldn't be read again. */
  const say = (text: string) => {
    window.clearTimeout(reread.current)
    if (text !== said.current) {
      said.current = text
      setLive(text)
      return
    }
    said.current = ''
    setLive('')
    reread.current = window.setTimeout(() => {
      said.current = text
      setLive(text)
    }, REREAD_MS)
  }

  const index = (at: number) => bucketAt(buckets, at)
  const bucket = (i: number) => buckets[i] as ChartBucket

  const ensurePlot = (): PlotBox | null => {
    if (plot) return plot
    measure()
    return measured.current?.plot ?? null
  }
  const xOf = (box: PlotBox, t: number) => xOnPlot(box, t, from, to)

  /** The time under the pointer, held to the axis; null outside the plot when `inside` is asked. */
  const timeUnder = (clientX: number, clientY: number, box: PlotBox, inside: boolean): number | null => {
    if (!figure) return null
    const rect = figure.getBoundingClientRect()
    const x = clientX - rect.left
    const y = clientY - rect.top
    if (inside && (x < box.left || x > box.right || y < box.top || y > box.bottom)) return null
    const share = Math.min(1, Math.max(0, (x - box.left) / (box.right - box.left)))
    return from + share * (to - from)
  }

  /** Picks buckets a to b, in either order: a is where the range started, b where it ended. */
  const commit = (a: number, b: number) => {
    setPending(null)
    setAnchor(bucket(a).at)
    setCursor(bucket(b).at)
    onSelect?.(new Date(bucket(Math.min(a, b)).from), new Date(bucket(Math.max(a, b)).to))
  }

  /** Where a Shift-click grows a range from: where the picked one started, or the last pick. */
  const shiftBase = (): number | null => {
    const a = anchor == null ? null : index(anchor)
    if (selection === undefined) return a
    if (!selected) return null
    return a != null && a >= selected[0] && a <= selected[1] ? a : selected[0]
  }

  /** What the live region says: "12 Nov 14:15 – 15:00, 3 buckets, 897 errors", the figures in the page's words. */
  const describe = (a: number, b: number): string => {
    const first = bucket(Math.min(a, b))
    const last = bucket(Math.max(a, b))
    const n = Math.abs(b - a) + 1
    const unfinished = !readings && last.end > (now ?? Date.now())
    const when = spanText(first, last, bucketMs, readings) + (unfinished ? ` · ${IN_PROGRESS}` : '')
    const figures = describeSelection?.(new Date(first.from), new Date(last.to))
    return [when, n > 1 ? bucketCount(n) : '', figures].filter(Boolean).join(', ')
  }

  /** The tooltip on bucket i, at its point and at height y. */
  const tipOn = (i: number, box: PlotBox, y: number) => {
    if (chart && !chart.isDisposed()) chart.dispatchAction({ type: 'showTip', x: xOf(box, bucket(i).at), y })
  }

  /** The keys' tooltip, halfway up the plot: it goes back on its bucket when the plot moves. */
  const showTip = (i: number) => {
    const box = ensurePlot()
    if (!chart || chart.isDisposed() || !box) return
    tipAt.current = bucket(i).at
    pointerTip.current = false
    tipOn(i, box, (box.top + box.bottom) / 2)
  }

  /** The tooltip at the pointer: on the bucket whose band holds it, which a click there picks. */
  const pointTip = (t: number, box: PlotBox, clientY: number) => {
    if (!figure) return
    tipAt.current = null
    pointerTip.current = true
    tipOn(bucketUnder(buckets, t), box, clientY - figure.getBoundingClientRect().top)
  }

  /** Puts away a tooltip the pointer showed. */
  const dropPointerTip = () => {
    if (!pointerTip.current) return
    pointerTip.current = false
    if (chart && !chart.isDisposed()) chart.dispatchAction({ type: 'hideTip' })
  }

  // A mouse over the plot has the tooltip, as with ECharts' own, but on the bucket under it rather than the
  // nearest point; off the plot it has none. A touch has its tooltip from a tap, below.
  const onPointerMove = (e: ReactPointerEvent<HTMLElement>) => {
    if (e.pointerType === 'touch' || !buckets.length) return
    const box = ensurePlot()
    const t = box ? timeUnder(e.clientX, e.clientY, box, true) : null
    if (box && t != null) pointTip(t, box, e.clientY)
    else dropPointerTip()
  }

  const onPointerLeave = (e: ReactPointerEvent<HTMLElement>) => {
    if (e.pointerType !== 'touch') dropPointerTip()
  }

  const onPointerDown = (e: ReactPointerEvent<HTMLElement>) => {
    if (!onSelect || !buckets.length || (e.pointerType === 'mouse' && e.button !== 0)) return
    // The pointer has the tooltip now
    tipAt.current = null
    const box = ensurePlot()
    const t0 = box ? timeUnder(e.clientX, e.clientY, box, true) : null
    if (!box || t0 == null) return
    gesture.current?.cancel()
    const id = e.pointerId
    // The bucket whose band holds the pointer, as for the drag's other end
    const down = bucketUnder(buckets, t0)

    if (e.pointerType !== 'mouse') {
      // Tap only: a drag scrolls the page. The first tap on a bucket shows its tooltip; the second picks it.
      const x0 = e.clientX
      const y0 = e.clientY
      const up = (ev: PointerEvent) => {
        if (ev.pointerId !== id) return
        stop()
        if (Math.hypot(ev.clientX - x0, ev.clientY - y0) > TAP_SLOP_PX) return
        const at = bucket(down).at
        if (lastTap.current === at) {
          lastTap.current = null
          commit(down, down)
        } else {
          lastTap.current = at
          pointTip(t0, box, y0)
        }
      }
      const stop = () => {
        window.removeEventListener('pointerup', up)
        window.removeEventListener('pointercancel', stop)
        gesture.current = null
      }
      window.addEventListener('pointerup', up)
      window.addEventListener('pointercancel', stop)
      gesture.current = { stop, cancel: stop }
      return
    }

    // A press shorter than one bucket is a click; a Shift-click grows the range from its start
    const base = e.shiftKey ? shiftBase() : null
    const pick = (t: number): [number, number] =>
      Math.abs(t - t0) < bucketMs ? [base ?? down, down] : [down, bucketUnder(buckets, t)]
    const show = ([a, b]: [number, number]) => {
      const next = { a: bucket(a).at, b: bucket(b).at }
      setPending(prev => (prev && prev.a === next.a && prev.b === next.b ? prev : next))
    }
    const timeOf = (ev: PointerEvent) => timeUnder(ev.clientX, ev.clientY, box, false) ?? t0
    const move = (ev: PointerEvent) => {
      if (ev.pointerId === id) show(pick(timeOf(ev)))
    }
    const up = (ev: PointerEvent) => {
      if (ev.pointerId !== id) return
      const [a, b] = pick(timeOf(ev))
      stop()
      commit(a, b)
    }
    const cancel = () => {
      stop()
      setPending(null)
    }
    // Dragging past the chart would select the page's text
    const noSelect = (ev: Event) => ev.preventDefault()
    const stop = () => {
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', up)
      window.removeEventListener('pointercancel', cancel)
      document.removeEventListener('selectstart', noSelect)
      gesture.current = null
    }
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', up)
    window.addEventListener('pointercancel', cancel)
    document.addEventListener('selectstart', noSelect)
    gesture.current = { stop, cancel }
    show(pick(t0))
  }

  const onKeyDown = (e: ReactKeyboardEvent<HTMLElement>) => {
    if (!onSelect || !buckets.length) return
    if (e.key === 'Escape') {
      // Esc drops a range being picked; otherwise it's the page's
      if (!gesture.current && !pending) return
      e.preventDefault()
      e.stopPropagation()
      gesture.current?.cancel()
      setPending(null)
      return
    }
    const last = buckets.length - 1
    const cur = cursor == null ? (selected?.[1] ?? last) : index(cursor)
    if (e.key === 'Enter') {
      e.preventDefault()
      // Only the press picks, not its repeats: Enter held down on a panel's Close, or on Zoom page to this, repeats
      // onto the chart once focus is back on it, and a close never ends with a drill-down opening.
      // Held on the chart, they'd pick the cursor's bucket alone in place of the range the press picked
      if (e.repeat) return
      if (pending) commit(index(pending.a), index(pending.b))
      else commit(cur, cur)
      return
    }
    let next: number
    if (e.key === 'ArrowRight') next = Math.min(cur + 1, last)
    else if (e.key === 'ArrowLeft') next = Math.max(cur - 1, 0)
    else if (e.key === 'Home') next = 0
    else if (e.key === 'End') next = last
    else return
    e.preventDefault()
    // Shift grows or shrinks the range from the bucket it started on; a move without it starts again
    const start = e.shiftKey ? (anchor == null ? cur : index(anchor)) : next
    setCursor(bucket(next).at)
    setAnchor(bucket(start).at)
    setPending(e.shiftKey ? { a: bucket(start).at, b: bucket(next).at } : null)
    showTip(next)
    say(describe(start, next))
  }

  const onFocus = (e: ReactFocusEvent<HTMLElement>) => {
    if (!buckets.length || !keyboardFocus(e.currentTarget)) return
    // On the bucket it was on, or on the picked one when that has moved on: the newest otherwise
    let cur = cursor == null ? null : index(cursor)
    let start = anchor == null ? cur : index(anchor)
    const inSelected = (i: number | null) => i != null && !!selected && i >= selected[0] && i <= selected[1]
    if (selected && !(inSelected(cur) && inSelected(start))) [start, cur] = selected
    if (cur == null) cur = start = buckets.length - 1
    setCursor(bucket(cur).at)
    setAnchor(bucket(start ?? cur).at)
    showTip(cur)
    // Focus back from a panel on the bucket it left from has the same words: they're read again
    say(describe(cur, cur))
  }

  const onBlur = () => {
    if (gesture.current) return
    lastTap.current = null
    tipAt.current = null
    pointerTip.current = false
    setPending(null)
    if (chart && !chart.isDisposed()) chart.dispatchAction({ type: 'hideTip' })
  }

  // A range being picked, for the page to draw on the other charts that share the axis: from its first bucket's start
  // to its last one's end, as a pick reports them; null with none, or with no buckets left to hold it (its readings gone)
  const held = pending && buckets.length > 0 ? pending : null
  const pendingFrom = held ? bucket(Math.min(index(held.a), index(held.b))).from : null
  const pendingTo = held ? bucket(Math.max(index(held.a), index(held.b))).to : null
  const tellPending = useRef(onPending)
  useEffect(() => {
    tellPending.current = onPending
  })
  useEffect(() => {
    tellPending.current?.(pendingFrom == null || pendingTo == null ? null : { from: new Date(pendingFrom), to: new Date(pendingTo) })
  }, [pendingFrom, pendingTo])
  // A chart that goes with a range being picked leaves none. The callback is read as it goes, not now
  useEffect(() => {
    const tell = tellPending
    return () => tell.current?.(null)
  }, [])

  // The band: what's being picked, or else what's picked
  const range = pending ? ([index(pending.a), index(pending.b)] as const) : selected
  let band: { left: number; width: number; top: number; bottom: number } | null = null
  let labelText: string | null = null
  if (range && plot && range[0] >= 0) {
    const first = bucket(Math.min(range[0], range[1]))
    const last = bucket(Math.max(range[0], range[1]))
    const clamp = (x: number) => Math.min(plot.right, Math.max(plot.left, x))
    const x0 = clamp(xOf(plot, first.from))
    const x1 = clamp(xOf(plot, last.to))
    // A narrow one centred and kept in the plot, so the live bucket's, which ends at its right edge, ends there
    const width = Math.min(Math.max(MIN_BAND_PX, x1 - x0), plot.right - plot.left)
    const left = x1 - x0 >= width ? x0 : Math.min(Math.max((x0 + x1 - width) / 2, plot.left), plot.right - width)
    band = { left, width, top: plot.top, bottom: plot.bottom }
    if (pending && first !== last) labelText = rangeLabel(first, last, bucketMs, readings, to - from)
  }

  // The label is centred on the band and kept inside the plot, so it needs its own width
  useLayoutEffect(() => {
    setLabelWidth(labelRef.current?.offsetWidth ?? 0)
  }, [labelText])
  const labelLeft =
    band && plot ? Math.max(plot.left, Math.min(band.left + band.width / 2 - labelWidth / 2, plot.right - labelWidth)) : 0

  const figureProps = picking
    ? {
        role: 'application',
        'aria-label': timeChartName(label, true),
        tabIndex: 0,
        onPointerDown,
        onPointerMove,
        onPointerLeave,
        onKeyDown,
        onFocus,
        onBlur,
      }
    : { role: 'img', 'aria-label': label }

  return {
    picking,
    banded,
    chart,
    setChart,
    figureProps,
    band,
    label: labelText && plot ? { text: labelText, left: labelLeft, top: plot.top + LABEL_INSET_PX } : null,
    labelRef,
    live,
  }
}

// ---------------------------------------------------------------------------
// Charts one above another, their plots lined up
// ---------------------------------------------------------------------------

interface AxisGroup {
  /** Where the plots start, in px from each chart's left: the furthest right any chart's own labels put one. */
  plotLeft: number
  /** A chart says where its plot starts with nothing added before its labels; null once it draws none. */
  report: (id: string, plotLeft: number | null) => void
}

const AxisGroupContext = createContext<AxisGroup | null>(null)
/** Plots this close start at the same x. */
const SAME_PX = 0.01
/** A plot's room, or a line's place down it, this close to what was measured before is the same, give or take a redraw's rounding. */
const SAME_INSET_PX = 0.5

/**
 * Time charts stacked on a page, so a band on each lines up: every chart inside gives its y axis the room
 * the widest labels take, so its plot starts at the same x as the others'.
 *
 *     each on its own            in AlignedTimeCharts
 *     100.00% |~~~~~~~~          100.00% |~~~~~~~~
 *     12x |~~~~~~~~~~~~              12x |~~~~~~~~
 *     600 |~~~~~~~~~~~~              600 |~~~~~~~~
 */
export function AlignedTimeCharts({ children }: { children: ReactNode }) {
  const [lefts, setLefts] = useState<Record<string, number>>({})
  const report = useCallback((id: string, plotLeft: number | null) => {
    setLefts(prev => {
      if (plotLeft == null) {
        if (!(id in prev)) return prev
        const next = { ...prev }
        delete next[id]
        return next
      }
      return prev[id] === plotLeft ? prev : { ...prev, [id]: plotLeft }
    })
  }, [])
  const plotLeft = Math.max(0, ...Object.values(lefts))
  const value = useMemo(() => ({ plotLeft, report }), [plotLeft, report])
  return <AxisGroupContext.Provider value={value}>{children}</AxisGroupContext.Provider>
}

/**
 * The room a chart in AlignedTimeCharts adds left of its y axis's labels, so its plot starts where the
 * others' do; 0 outside one. `drawn` takes where the plot starts after each draw (null for a chart that
 * draws none): less the room added, that's where its own labels put it, which the group compares.
 */
function useAlignedPlot(): { padLeftPx: number; drawn: (plotLeft: number | null) => void } {
  const group = useContext(AxisGroupContext)
  const id = useId()
  const [own, setOwn] = useState<number | null>(null)
  const padLeftPx = group && own != null ? Math.max(0, group.plotLeft - own) : 0
  const report = group?.report
  const drawn = useCallback(
    (plotLeft: number | null) => {
      if (!report) return
      const next = plotLeft == null ? null : plotLeft - padLeftPx
      // Where it was, give or take a redraw's rounding: nothing moves
      if (next != null && own != null && Math.abs(next - own) < SAME_PX) return
      setOwn(next)
      report(id, next)
    },
    [report, id, padLeftPx, own],
  )
  useEffect(() => () => report?.(id, null), [report, id])
  return { padLeftPx, drawn }
}

/** Two measures of a plot's room or a line's place in it are the same: both unknown, or within a redraw's rounding. */
function sameSpot(a: number | undefined, b: number | undefined): boolean {
  return a == null || b == null ? a === b : Math.abs(a - b) < SAME_INSET_PX
}

/** How far below the plot's top the line at `value` on the y axis is drawn; undefined until it's laid out. */
function lineDepth(chart: Pick<EChartsType, 'convertToPixel'>, value: number, plot: PlotBox): number | undefined {
  try {
    const y = chart.convertToPixel({ yAxisIndex: 0 }, value)
    return Number.isFinite(y) ? y - plot.top : undefined
  } catch {
    return undefined
  }
}

/** Where the plot starts, from the left of the chart: where the x axis's start is. Null until it's laid out. */
function plotLeftOf(chart: Pick<EChartsType, 'convertToPixel'>, from: number): number | null {
  try {
    const left = chart.convertToPixel({ xAxisIndex: 0 }, from)
    return Number.isFinite(left) ? left : null
  } catch {
    return null
  }
}

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

const EMPTY_HATCH: CSSProperties = {
  background: 'repeating-linear-gradient(135deg, var(--hatch) 0 4px, var(--surface) 4px 8px)',
}

/**
 * One chart for every time series: a real time axis, gaps drawn as gaps, the unfinished
 * last bucket dashed, the target labelled inside the plot, deploys as markers.
 * Never smoothed, never a made-up line. Drawn at its container's width.
 * With onSelect, a reader picks a bucket or a range of them; `selection` is drawn as a band.
 */
export function TimeChart({
  label,
  height = 220,
  className,
  series,
  from,
  to,
  bucketMs,
  target,
  lines,
  deploys,
  formatValue,
  formatAxis,
  readings,
  yMin,
  yMax,
  yInterval,
  yWhole,
  yCap,
  now,
  settleMs,
  onSelect,
  selection,
  describeSelection,
  onPending,
  takesFocus = false,
}: TimeChartProps) {
  const palette = useChartPalette()
  const [figure, setFigure] = useState<HTMLElement | null>(null)
  const widthPx = useWidth(figure)
  const empty = useMemo(() => !hasChartData({ series, from, to, bucketMs }), [series, from, to, bucketMs])
  const start = toMs(from)
  const end = toMs(to)
  // The buckets a reader picks, and a band covers
  const banded = !!onSelect || selection != null
  const buckets = useMemo(
    () => (banded ? chartBuckets({ series, from: start, to: end, bucketMs, readings }) : []),
    [banded, series, start, end, bucketMs, readings],
  )
  // A chart a reader picks on has the tooltip on the bucket a click would pick
  const tipByBucket = !!onSelect && buckets.length > 0
  const { padLeftPx, drawn } = useAlignedPlot()
  // The room beside the plot as last drawn, so deploys' labels are measured across the plot itself
  const [plotInsetPx, setPlotInsetPx] = useState<number | undefined>(undefined)
  // And how far down it the target's line was drawn, for where its label goes beside the deploys'
  const [targetDepthPx, setTargetDepthPx] = useState<number | undefined>(undefined)
  const option = useMemo(
    () =>
      empty
        ? null
        : buildTimeChartOption(
            { series, from, to, bucketMs, target, lines, deploys, formatValue, formatAxis, readings, yMin, yMax, yInterval, yWhole, yCap, now, settleMs },
            palette,
            { widthPx, heightPx: height, tipByBucket, padLeftPx, plotInsetPx, targetDepthPx },
          ),
    [empty, series, from, to, bucketMs, target, lines, deploys, formatValue, formatAxis, readings, yMin, yMax, yInterval, yWhole, yCap, now, settleMs, palette, widthPx, height, tipByBucket, padLeftPx, plotInsetPx, targetDepthPx],
  )
  const pick = usePicking({
    label,
    figure,
    option,
    buckets,
    from: start,
    to: end,
    bucketMs,
    readings,
    now,
    onSelect,
    selection,
    describeSelection,
    onPending,
  })
  // echarts-for-react follows the chart's width, but skips the first change it sees and creates the chart
  // at a fixed size: a chart drawn just before its card changes width would keep its old one. 'auto'
  // sizes it to its box again, as echarts-for-react's own resize does.
  const { chart } = pick
  useEffect(() => {
    if (chart && !chart.isDisposed()) chart.resize({ width: 'auto', height: 'auto' })
  }, [chart, widthPx])

  // Where its plot starts, for charts lined up with others: after echarts-for-react has drawn the option,
  // which it does as it's handed over
  useLayoutEffect(() => {
    if (!option) drawn(null)
    else if (chart && !chart.isDisposed()) {
      const left = plotLeftOf(chart, start)
      if (left != null) drawn(left)
    }
  }, [drawn, chart, option, start])

  // Where the plot and the target's line were drawn, for a chart with deploys: the labels it keeps, and where the
  // target's goes, are picked again if they aren't where they were measured for. Neither moves the plot or the line,
  // so the next draw finds them where they were
  const hasDeploys = !!deploys?.length
  const targetValue = target?.value
  useLayoutEffect(() => {
    if (!option || !hasDeploys || !chart || chart.isDisposed()) return
    const plot = measurePlot(chart, start, end)
    if (!plot) return
    // Set only what moved: an update asked for here, even one that changes nothing, makes React draw again at once,
    // and while the theme's new colours wait their turn each such draw builds the option anew, so it never ends
    const inset = chart.getWidth() - (plot.right - plot.left) - padLeftPx
    if (!sameSpot(plotInsetPx, inset)) setPlotInsetPx(inset)
    const depth = targetValue == null ? undefined : lineDepth(chart, targetValue, plot)
    if (!sameSpot(targetDepthPx, depth)) setTargetDepthPx(depth)
  }, [option, hasDeploys, chart, start, end, padLeftPx, targetValue, plotInsetPx, targetDepthPx])

  if (!option) {
    // A whole range with no data stays a figure, nothing on it to pick. On a chart a reader picks on, it's where focus
    // goes back to as a panel on it closes (Esc, the X): it takes focus from a script, outside the Tab order, its ring
    // the one the chart has. So it does on a chart that takes focus from a script, its
    // card's hand-off
    const focusable = !!onSelect || takesFocus
    return (
      <figure
        role="img"
        aria-label={`${label}: no data in this range`}
        tabIndex={focusable ? -1 : undefined}
        data-empty-range={onSelect ? '' : undefined}
        className={cn(
          'min-w-0',
          focusable && 'rounded-token-sm focus:outline-none focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent',
          className,
        )}
      >
        <div className="flex items-center justify-center rounded-token-sm" style={{ ...EMPTY_HATCH, height }}>
          <span className="rounded-md bg-surface px-2 py-1 text-xs text-text-3">No data in this range</span>
        </div>
      </figure>
    )
  }

  const { band } = pick
  // A chart nobody picks on, taking focus from a script: outside the Tab order. Where a chart has focus and no ring,
  // forced colours draw focus:outline-none's transparent outline, so focus shows there; nothing else does
  const scriptFocus = !pick.picking && takesFocus
  return (
    <figure
      ref={setFigure}
      {...pick.figureProps}
      {...(scriptFocus ? { tabIndex: -1 } : {})}
      className={cn(
        'min-w-0',
        pick.banded && 'relative',
        (pick.picking || scriptFocus) &&
          'rounded-token-sm focus:outline-none focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent',
        // A chart that picks says so under the pointer. ECharts sets its own cursor on the element it draws in,
        // inline, as the pointer moves: this rule wins over that
        pick.picking && 'cursor-pointer [&_div]:!cursor-pointer',
        className,
      )}
    >
      {band && (
        // Under the chart, whose canvas is clear: the grid, the line and the hatch draw over it
        <div
          aria-hidden="true"
          data-band="fill"
          className="pointer-events-none absolute bg-accent-soft"
          style={{ left: band.left, width: band.width, top: band.top, height: band.bottom - band.top }}
        />
      )}
      {/*
        Not lazyUpdate: ECharts says it has finished only after a draw with no update pending, and
        echarts-for-react waits for that before it hands the chart over (onChartReady) and follows
        the chart's width
      */}
      <ReactEChartsCore
        echarts={echarts}
        option={option}
        notMerge
        style={{ width: '100%', height }}
        onChartReady={pick.setChart}
      />
      {band && (
        // A strip on the time axis, so the band still reads where its fill is faint
        <div
          aria-hidden="true"
          data-band="strip"
          className="pointer-events-none absolute bg-accent"
          style={{ left: band.left, width: band.width, top: band.bottom - 1.5, height: 3 }}
        />
      )}
      {pick.label && (
        <div
          ref={pick.labelRef}
          aria-hidden="true"
          data-band="label"
          className="pointer-events-none absolute whitespace-nowrap rounded-[5px] border border-line-strong bg-surface px-2 text-[11px] font-semibold leading-[18px] text-text"
          style={{ left: pick.label.left, top: pick.label.top }}
        >
          {pick.label.text}
        </div>
      )}
      {pick.picking && (
        <p aria-live="polite" className="sr-only">
          {pick.live}
        </p>
      )}
    </figure>
  )
}

/**
 * A chart's accessible name, as a chart with data has it: its label, and on a chart a reader picks on the keys it takes.
 * A card's placeholder carries the name of the chart on its way (ChartCard's label).
 */
export function timeChartName(label: string, picking: boolean): string {
  return picking ? `${label}. ${CHART_KEYS}` : label
}

/** The element's width, to the nearest 20 px; 0 until measured (and without ResizeObserver). */
function useWidth(el: HTMLElement | null): number {
  const [width, setWidth] = useState(0)
  useEffect(() => {
    if (!el || typeof ResizeObserver === 'undefined') return
    const round = (w: number) => Math.round(w / 20) * 20
    setWidth(round(el.getBoundingClientRect().width))
    const observer = new ResizeObserver(entries => setWidth(round(entries[0]?.contentRect.width ?? 0)))
    observer.observe(el)
    return () => observer.disconnect()
  }, [el])
  return width
}
