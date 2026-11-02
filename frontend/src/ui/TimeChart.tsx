import { useEffect, useMemo, useState, type CSSProperties } from 'react'
import ReactEChartsCore from 'echarts-for-react/lib/core'
import dayjs from 'dayjs'
import type { TooltipComponentFormatterCallbackParams } from 'echarts'
import type { ComposeOption } from 'echarts/core'
import type { LineSeriesOption, ScatterSeriesOption } from 'echarts/charts'
import type {
  GridComponentOption,
  MarkAreaComponentOption,
  MarkLineComponentOption,
  TooltipComponentOption,
} from 'echarts/components'
import { useTheme } from '@/contexts/ThemeContext'
import { echarts } from '@/lib/echarts-setup'
import { cn } from '@/lib/utils'

export type TimeInput = number | string | Date
/** Green, amber and red mean SLO state (DS1): give a series one only when its line is that state. */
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
}

export interface TimeChartTarget {
  value: number
  /** Drawn inside the plot: "Target 97.89%". */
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
  /** The current time, to tell whether the last bucket is finished. Defaults to Date.now(). */
  now?: number
}

export interface TimeChartProps extends TimeChartData {
  /** The chart's accessible name: "Checkout availability, last 7 days". */
  label: string
  height?: number
  className?: string
}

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

const MINUTE = 60_000
const DAY = 86_400_000

const TONE: Record<ChartTone, keyof ChartPalette> = {
  accent: 'accent',
  ok: 'ok',
  warn: 'warn',
  bad: 'bad',
  'text-3': 'text3',
}

type Pt = [number, number]
type DataPt = [number, number | null]

function toMs(t: TimeInput): number {
  return t instanceof Date ? t.getTime() : typeof t === 'number' ? t : Date.parse(t)
}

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
 * Where no series has data: between points more than `maxStep` apart, and before the
 * first or after the last point when the range starts or ends without data.
 */
export function gapRanges(times: number[], from: number, to: number, maxStep: number): [number, number][] {
  const anchors = [from, ...times.map(t => Math.min(Math.max(t, from), to)).sort((a, b) => a - b), to]
  const gaps: [number, number][] = []
  for (let i = 1; i < anchors.length; i++) {
    const a = anchors[i - 1] as number
    const b = anchors[i] as number
    if (b - a > maxStep) gaps.push([a, b])
  }
  return gaps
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

function defaultFormat(v: number): string {
  return Math.abs(v) >= 100 ? String(Math.round(v)) : String(Number(v.toFixed(2)))
}

/** Axis ticks: the date at midnight, the time otherwise. */
export function formatAxisTime(ms: number): string {
  const d = dayjs(ms)
  if (d.hour() === 0 && d.minute() === 0 && d.second() === 0) return d.format('D MMM')
  return d.second() ? d.format('HH:mm:ss') : d.format('HH:mm')
}

function formatBucket(t: number, bucketMs: number): string {
  if (bucketMs >= DAY) return dayjs(t).format('D MMM')
  const fmt = bucketMs < MINUTE ? 'HH:mm:ss' : 'HH:mm'
  return `${dayjs(t).format(`D MMM ${fmt}`)} – ${dayjs(t + bucketMs).format(fmt)}`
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

/**
 * The ECharts option for a time chart. Lines are never smoothed and never bridge a gap:
 * missing buckets break the line and are hatched, and a bucket that hasn't finished
 * yet is drawn dashed, because its value will still move.
 */
/** About one date label per this many pixels of chart. */
const PX_PER_TICK = 100
const GRID_BOTTOM = 4
/** The x axis's labels, under the plot. */
const X_AXIS_PX = 22
/** A line's label sits on it: another line nearer than this would draw over it. */
const LINE_LABEL_PX = 14

/**
 * How many x-axis ticks to ask for at this width. ECharts picks the interval from the
 * whole chart and then hides labels that collide, which spaces a narrow chart's dates
 * unevenly; asking for fewer keeps them evenly spaced.
 */
export function tickCount(widthPx: number | undefined): number | undefined {
  if (!widthPx) return undefined
  return Math.max(2, Math.min(8, Math.floor(widthPx / PX_PER_TICK)))
}

export function buildTimeChartOption(
  data: TimeChartData,
  palette: ChartPalette,
  layout: { widthPx?: number; heightPx?: number } = {},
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

    const common = { name: s.name, smooth: false, showSymbol: false, connectNulls: false, itemStyle: { color } }
    const endLabel = s.endLabel
      ? {
          show: true,
          formatter: () => s.endLabel as string,
          color: palette.text,
          fontSize: 11,
          fontWeight: 600,
          align: 'right' as const,
          verticalAlign: 'bottom' as const,
          offset: [0, -4] as [number, number],
        }
      : undefined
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
        symbolSize: 5,
        itemStyle: { color },
        data: isolated.map(p => (partial && p === lastPoint ? { value: p, symbol: 'emptyCircle' } : p)),
      })
    }
  })

  const { min: yMinBound, max: yMaxBound } = yBounds(allValues, data.target?.value, data.yMin, data.yMax)

  // Marks ride on the first series that draws something
  const anchor =
    series.find(s => s.type === 'line' && Array.isArray(s.data) && s.data.length > 0) ?? series[0]
  if (anchor) {
    const gaps = gapRanges([...new Set(allTimes)], from, to, maxStep)
    const range = to - from
    anchor.markArea = {
      silent: true,
      animation: false,
      itemStyle: { color: hatchPattern(palette) },
      label: { show: false },
      data: gaps.map(([a, b]) => [
        {
          name: 'No data',
          xAxis: a,
          // Name the gap only where there's room for the words
          label: { show: range > 0 && (b - a) / range >= 0.12, position: 'inside', color: palette.text3, fontSize: 11 },
        },
        { xAxis: b },
      ]),
    }

    const lines: NonNullable<MarkLineComponentOption['data']> = []
    const gridTop = deploys.length ? 22 : 12
    const plotPx = layout.heightPx == null ? null : layout.heightPx - gridTop - GRID_BOTTOM - X_AXIS_PX
    const labelled = clearLineLabels(
      (data.lines ?? []).map(l => l.value),
      plotPx != null && yMinBound != null && yMaxBound != null && yMaxBound > yMinBound ? plotPx / (yMaxBound - yMinBound) : null,
    )
    if (data.target) {
      lines.push({
        name: data.target.label,
        yAxis: data.target.value,
        lineStyle: { color: palette.text3, type: 'dashed', width: 1 },
        label: { formatter: '{b}', position: data.target.labelBelow ? 'insideEndBottom' : 'insideEndTop', color: palette.text3, fontSize: 11 },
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
    for (const d of deploys) {
      lines.push({
        name: d.label,
        xAxis: d.at,
        lineStyle: { color: palette.accent, type: 'solid', width: 1, opacity: 0.8 },
        label: { formatter: '{b}', position: 'end', color: palette.accent, fontSize: 10, distance: 3 },
      })
    }
    anchor.markLine = {
      silent: true,
      animation: false,
      symbol: ['none', 'none'],
      emphasis: { disabled: true },
      data: lines,
    }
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
      const color = typeof p.color === 'string' ? p.color : palette.text
      rows.push(
        `<div style="display:flex;align-items:center;gap:6px;font-size:12px;color:${palette.text}">` +
          `<span style="width:8px;height:2px;border-radius:1px;background:${color}"></span>` +
          `<span>${escapeHtml(p.seriesName ?? '')}</span>` +
          `<span style="margin-left:auto;padding-left:14px;font-weight:600;font-variant-numeric:tabular-nums">${escapeHtml(fmt(v))}</span>` +
          `</div>`,
      )
    }
    if (t == null) return ''
    const head = (text: string) => `<div style="margin-bottom:4px;font-size:11px;color:${palette.text3}">${text}</div>`
    if (!rows.length) return head(`${escapeHtml(dayjs(t).format('D MMM HH:mm'))} · No data`)
    const at = t
    const deployRows = deploys
      .filter(d => d.at >= at && d.at < at + Math.max(bucketMs, 1))
      .map(d => `<div style="margin-top:4px;font-size:11px;color:${palette.accent}">Deploy ${escapeHtml(d.label)}</div>`)
    const when = data.readings
      ? escapeHtml(dayjs(at).format('D MMM HH:mm'))
      : escapeHtml(formatBucket(at, bucketMs)) + (partialTimes.has(at) ? ' · in progress' : '')
    return head(when) + rows.join('') + deployRows.join('')
  }

  const axisText = { color: palette.text3, fontSize: 11 }

  return {
    animation: false,
    // Labels stay inside the chart (ECharts 6's replacement for containLabel)
    grid: {
      top: deploys.length ? 22 : 12,
      right: 16,
      bottom: GRID_BOTTOM,
      left: 4,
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
      interval: data.yInterval,
      minInterval: data.yWhole ? 1 : undefined,
      splitNumber: 4,
      axisLine: { show: false },
      axisTick: { show: false },
      axisLabel: { ...axisText, formatter: (v: number) => (data.formatAxis ?? fmt)(v) },
      splitLine: { lineStyle: { color: palette.line } },
    },
    tooltip: {
      trigger: 'axis',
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
// Component
// ---------------------------------------------------------------------------

const EMPTY_HATCH: CSSProperties = {
  background: 'repeating-linear-gradient(135deg, var(--hatch) 0 4px, var(--surface) 4px 8px)',
}

/**
 * One chart for every time series: a real time axis, gaps drawn as gaps, the unfinished
 * last bucket dashed, the target labelled inside the plot, deploys as markers.
 * Never smoothed, never a made-up line. Drawn at its container's width.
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
  now,
}: TimeChartProps) {
  const palette = useChartPalette()
  const [figure, setFigure] = useState<HTMLElement | null>(null)
  const widthPx = useWidth(figure)
  const empty = useMemo(() => !hasChartData({ series, from, to, bucketMs }), [series, from, to, bucketMs])
  const option = useMemo(
    () =>
      empty
        ? null
        : buildTimeChartOption(
            { series, from, to, bucketMs, target, lines, deploys, formatValue, formatAxis, readings, yMin, yMax, yInterval, yWhole, now },
            palette,
            { widthPx, heightPx: height },
          ),
    [empty, series, from, to, bucketMs, target, lines, deploys, formatValue, formatAxis, readings, yMin, yMax, yInterval, yWhole, now, palette, widthPx, height],
  )

  if (!option) {
    return (
      <figure role="img" aria-label={`${label}: no data in this range`} className={cn('min-w-0', className)}>
        <div className="flex items-center justify-center rounded-token-sm" style={{ ...EMPTY_HATCH, height }}>
          <span className="rounded-md bg-surface px-2 py-1 text-xs text-text-3">No data in this range</span>
        </div>
      </figure>
    )
  }

  return (
    <figure ref={setFigure} role="img" aria-label={label} className={cn('min-w-0', className)}>
      <ReactEChartsCore echarts={echarts} option={option} notMerge lazyUpdate style={{ width: '100%', height }} />
    </figure>
  )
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
