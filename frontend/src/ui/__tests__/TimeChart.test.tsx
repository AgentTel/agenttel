import { afterAll, afterEach, beforeAll, describe, it, expect, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { CSSProperties } from 'react'
import dayjs from 'dayjs'
import * as echartsFull from 'echarts'
import { ThemeProvider, useTheme } from '@/contexts/ThemeContext'
import { lengthWords } from '@/lib/drillWords'
import { takesFocus } from '@/lib/focus'
import {
  AlignedTimeCharts,
  TimeChart,
  buildTimeChartOption,
  capYAxis,
  clearDeployLabels,
  clearLineLabels,
  gapRanges,
  hasChartData,
  labelWidthPx,
  measurePlot,
  yAutoTop,
  yBounds,
  type ChartPalette,
  type ChartPoint,
  type TimeChartData,
  type TimeChartProps,
  tickCount,
} from '../TimeChart'
import { bucketAt, bucketUnder, bucketsIn, chartBuckets, clockEnds, formatBucket, rangeLabel, selectionLength, selectionText, spanText } from '../timeBuckets'

// The chart itself draws on a canvas jsdom doesn't have: capture the option instead, and hand the
// component a stand-in for the ECharts instance whose plot is 40 to 520 px across, 12 to 160 px down
const charts = vi.hoisted(() => {
  const state = {
    options: [] as unknown[],
    actions: [] as { type: string; x?: number; y?: number }[],
    finished: [] as (() => void)[],
    resizes: 0,
    // What the chart was drawn with, beside its option
    props: {} as Record<string, unknown>,
    plot: { left: 40, right: 520, top: 12, bottom: 160 },
    /** Where a chart's plot is from its own option, for charts that differ; state.plot without it. */
    plotOf: null as null | ((option: any) => { left: number; right: number; top: number; bottom: number }),
    /** Where a value is drawn down the plot; without it, the y axis isn't laid out. */
    yOf: null as null | ((value: number) => number),
    width: 560,
    // How often the plot was looked for
    contains: 0,
    fake(height: number, own: () => unknown = () => state.options[state.options.length - 1]) {
      const axis = () => (own() as { xAxis: { min: number; max: number } }).xAxis
      const plot = () => (state.plotOf ? state.plotOf(own()) : state.plot)
      return {
        isDisposed: () => false,
        getWidth: () => state.width,
        getHeight: () => height,
        convertToPixel: (finder: object, v: number) =>
          'yAxisIndex' in finder
            ? (state.yOf?.(v) ?? NaN)
            : plot().left + ((v - axis().min) / (axis().max - axis().min)) * (plot().right - plot().left),
        containPixel: (_: unknown, [x, y]: number[]) => {
          state.contains++
          return x! >= plot().left && x! <= plot().right && y! >= plot().top && y! <= plot().bottom
        },
        dispatchAction: (action: { type: string }) => state.actions.push(action),
        resize: () => state.resizes++,
        on: (_: string, cb: () => void) => state.finished.push(cb),
        off: (_: string, cb: () => void) => (state.finished = state.finished.filter(f => f !== cb)),
      }
    },
  }
  return state
})
vi.mock('echarts-for-react/lib/core', async () => {
  const { useEffect, useRef } = await import('react')
  function EChartsStandIn(props: { option: unknown; style: CSSProperties; onChartReady?: (chart: unknown) => void }) {
    const { option, style, onChartReady } = props
    charts.options.push(option)
    charts.props = props
    // Each stand-in answers from the option it was last handed
    const latest = useRef(option)
    latest.current = option
    useEffect(() => onChartReady?.(charts.fake(Number(style.height), () => latest.current)), [onChartReady, style.height])
    return <div data-testid="echarts" style={style} />
  }
  return { default: EChartsStandIn }
})

const H = 3_600_000
const T0 = Date.UTC(2026, 9, 22, 0)
const at = (hours: number) => T0 + hours * H
const points = (hours: number[], value = 99.5): ChartPoint[] => hours.map(h => [at(h), value])
const range = (a: number, b: number) => Array.from({ length: b - a + 1 }, (_, i) => a + i)

const PALETTE: ChartPalette = {
  accent: '#2f5bea',
  ok: '#1f9d55',
  warn: '#c27c0e',
  bad: '#d23c3c',
  text: '#14171c',
  text3: '#626a77',
  line: '#e3e6eb',
  surface: '#ffffff',
  hatch: '#eef0f3',
  nodata: '#c9ced6',
}

// The option is a loose tree in the tests: read it the way ECharts does
function build(data: Partial<TimeChartData> & Pick<TimeChartData, 'series'>): any {
  return buildTimeChartOption({ from: at(0), to: at(24), bucketMs: H, now: at(1000), ...data }, PALETTE)
}
const byId = (option: any, id: string) => option.series.find((s: any) => s.id === id)
const nulls = (data: [number, number | null][]) => data.filter(p => p[1] == null)
const last = (list: any[]) => list[list.length - 1]
const areas = (option: any) => option.series[0].markArea.data.map((pair: any[]) => [pair[0].xAxis, pair[1].xAxis])

describe('buildTimeChartOption', () => {
  it('draws on a real time axis over the whole range', () => {
    const option = build({ series: [{ name: 'Availability', points: points(range(5, 23)) }] })
    expect(option.xAxis).toMatchObject({ type: 'time', min: at(0), max: at(24) })
    expect(option.yAxis).toMatchObject({ type: 'value' })
    expect(option.animation).toBe(false)
  })

  it('never smooths, never shows every symbol, never bridges nulls', () => {
    const option = build({ series: [{ name: 'Availability', points: points(range(0, 23)) }] })
    expect(option.series[0]).toMatchObject({ type: 'line', smooth: false, showSymbol: false, connectNulls: false })
  })

  it('reads times as numbers, ISO strings or dates', () => {
    const option = build({
      series: [{ name: 'p99', points: [[new Date(at(1)), 1], [new Date(at(2)).toISOString(), 2], [at(3), 3]] }],
    })
    expect(option.series[0].data).toEqual([[at(1), 1], [at(2), 2], [at(3), 3]])
  })

  it('breaks the line where points are more than 1.5 buckets apart', () => {
    const option = build({ series: [{ name: 'p99', points: points([0, 1, 2, 6, 7, 8]) }] })
    const data = option.series[0].data
    expect(nulls(data)).toHaveLength(1)
    const gap = data.findIndex((p: [number, number | null]) => p[1] == null)
    expect(data[gap - 1][0]).toBe(at(2))
    expect(data[gap + 1][0]).toBe(at(6))
    expect(data[gap][0]).toBeGreaterThan(at(2))
    expect(data[gap][0]).toBeLessThan(at(6))
  })

  it('keeps a slightly late point on the line', () => {
    const option = build({ series: [{ name: 'p99', points: [...points([0, 1]), [at(2.4), 99]] }] })
    expect(nulls(option.series[0].data)).toHaveLength(0)
  })

  it('treats a null value as a missing bucket', () => {
    const option = build({ series: [{ name: 'p99', points: [...points([0, 1]), [at(2), null], ...points([3, 4])] }] })
    expect(nulls(option.series[0].data)).toHaveLength(1)
    const values = option.series[0].data.filter((p: [number, number | null]) => p[1] != null)
    expect(values.map((p: [number, number]) => p[0])).toEqual([at(0), at(1), at(3), at(4)])
  })

  it('hatches gaps, including a range that starts and ends without data', () => {
    const option = build({
      from: at(-5),
      to: at(12),
      series: [{ name: 'p99', points: points([0, 1, 2, 3, 6, 7, 8]) }],
    })
    // Each gap from where the bucket before it ends, its point plus a bucket, to the next point
    expect(areas(option)).toEqual([
      [at(-5), at(0)],
      [at(4), at(6)],
      [at(9), at(12)],
    ])
    expect(option.series[0].markArea.silent).toBe(true)
    expect(option.series[0].markArea.itemStyle.color).toMatchObject({ repeat: 'repeat' })
    expect(option.series[0].markArea.itemStyle.color.image).toMatch(/^data:image\/svg\+xml/)
  })

  // Gaps are gaps: a bucket with data is never hatched. The hatch once ran unbroken from 15:45 to 16:45 over 16:15,
  // which had data: each gap was drawn from the point before it, so over that point's own bucket
  it('never hatches a lone bucket with data between two gaps, nor the bucket before a gap', () => {
    const option = build({ series: [{ name: 'p99', points: points([...range(0, 3), 6, ...range(9, 23)]) }] })
    expect(areas(option)).toEqual([
      [at(4), at(6)],
      [at(7), at(9)],
    ])
    // The lone point is a dot, between the two gaps, in neither
    expect(byId(option, 's0:points').data).toEqual([[at(6), 99.5]])
  })

  it('quarter hours with data at 15:45, 16:15 and 16:45 hatch 16:00 and 16:30 alone', () => {
    const Q = 15 * 60_000
    const t = (h: number, m: number) => Date.UTC(2026, 10, 16, h, m)
    const option = buildTimeChartOption(
      {
        from: t(15, 0),
        to: t(17, 30),
        bucketMs: Q,
        now: t(18, 0),
        series: [{ name: 'Errors', points: [t(15, 0), t(15, 15), t(15, 30), t(15, 45), t(16, 15), t(16, 45), t(17, 0), t(17, 15)].map(x => [x, 1] as ChartPoint) }],
      },
      PALETTE,
    )
    expect(areas(option)).toEqual([
      [t(16, 0), t(16, 15)],
      [t(16, 30), t(16, 45)],
    ])
  })

  it('at the range’s edges: a gap runs to the first point and from the last bucket’s end', () => {
    // Two buckets missing at each end: from the start to the first point, and from the end of the last bucket to the end
    expect(areas(build({ series: [{ name: 'p99', points: points(range(2, 21)) }] }))).toEqual([
      [at(0), at(2)],
      [at(22), at(24)],
    ])
    // One missing at each end: that bucket alone at each, across its full width (every bucket with no data is
    // hatched); at the start it went unhatched, at the end the hatch ran over the last bucket with data too
    expect(areas(build({ series: [{ name: 'p99', points: points(range(1, 22)) }] }))).toEqual([
      [at(0), at(1)],
      [at(23), at(24)],
    ])
    // The last bucket still filling up runs past the range's end: no gap after it
    expect(areas(build({ series: [{ name: 'p99', points: points(range(0, 23)) }], to: at(23.5), now: at(23.5) }))).toEqual([])
  })

  // Every bucket with no data is hatched across its full width, and no bucket with data is. The range's
  // start was taken for a point, so a hatch there needed the first point more than 1.5 buckets after it, where between
  // two points one bucket missing is enough: a lone missing first bucket went unhatched, as did a missing last bucket
  // cut short at the range's end
  it('one bucket with data between two missing ones: both hatched across their full width, the one with data not, at the start, in the middle and at the end', () => {
    // Buckets 0 and 2 missing, 1 with data
    expect(areas(build({ series: [{ name: 'p99', points: points([1, ...range(3, 23)]) }] }))).toEqual([
      [at(0), at(1)],
      [at(2), at(3)],
    ])
    // 11 and 13, around 12
    expect(areas(build({ series: [{ name: 'p99', points: points([...range(0, 10), 12, ...range(14, 23)]) }] }))).toEqual([
      [at(11), at(12)],
      [at(13), at(14)],
    ])
    // 21 and 23, around 22
    expect(areas(build({ series: [{ name: 'p99', points: points([...range(0, 20), 22]) }] }))).toEqual([
      [at(21), at(22)],
      [at(23), at(24)],
    ])
    // The bucket with data is a dot, between the two hatches, in neither
    expect(byId(build({ series: [{ name: 'p99', points: points([1, ...range(3, 23)]) }] }), 's0:points').data).toEqual([[at(1), 99.5]])
  })

  it.each([1, 2, 5])('a run of %i missing buckets at the range’s start and at its end: hatched from the start to the first bucket with data, and from the last one’s end to the end', run => {
    expect(areas(build({ series: [{ name: 'p99', points: points(range(run, 23 - run)) }] }))).toEqual([
      [at(0), at(run)],
      [at(24 - run), at(24)],
    ])
  })

  it.each([
    ['still filling up: each closed missing one hatched, the lone one not, and the one filling up not', 7, false],
    ['closed since, the range cut where it was: each missing one hatched, the lone one not, the last one too', 20, true],
  ] as const)('quarter hours, a lone one with data first in the range, the last one cut at the range’s end with no data, %s', (_, nowAt, closed) => {
    const Q = 15 * 60_000
    const t = (h: number, m: number) => Date.UTC(2026, 10, 16, h, m)
    const option = buildTimeChartOption(
      {
        from: t(15, 0),
        to: t(16, 7),
        bucketMs: Q,
        now: t(16, nowAt),
        series: [{ name: 'Errors', points: [t(15, 15), t(15, 45)].map(x => [x, 1] as ChartPoint) }],
      },
      PALETTE,
    )
    // 15:00, 15:30, and 16:00 to the range's end once it has closed
    expect(areas(option)).toEqual([
      [t(15, 0), t(15, 15)],
      [t(15, 30), t(15, 45)],
      ...(closed ? [[t(16, 0), t(16, 7)]] : []),
    ])
  })

  // The bucket still filling up is never hatched: ingestion lag would put a hatch on the right edge of
  // every fine chart, and that reads as an outage. It draws no value either: no point, no line, no dot, nothing dashed.
  // Once it closes with no data it's hatched like any other. The rule: every closed bucket with no data is hatched, and
  // the bucket still filling never is. It was hatched before
  it('the last bucket cut at the range’s end, still filling up, with no data yet: not hatched, and no value drawn in it', () => {
    const option = build({ series: [{ name: 'p99', points: points(range(0, 22)) }], to: at(23.4), now: at(23.4) })
    expect(areas(option)).toEqual([])
    // Nothing drawn in it: the line ends at 22's point, solid; no dot, no dashed part
    const values = (id: string) => (byId(option, id)?.data ?? []).map((p: any) => (Array.isArray(p) ? p : p.value)).filter((p: any) => p[1] != null)
    expect(values('s0').at(-1)).toEqual([at(22), 99.5])
    for (const id of ['s0', 's0:points', 's0:partial']) expect(values(id).filter((p: any) => p[0] >= at(23))).toEqual([])
    expect(byId(option, 's0:partial')).toBeUndefined()
  })

  it.each([
    ['as it closes, now at its end', 24],
    ['an hour after it closed', 25],
  ])('the same bucket closed with no data, %s: hatched across what there is of it, like any other', (_, nowAt) => {
    expect(areas(build({ series: [{ name: 'p99', points: points(range(0, 22)) }], to: at(23.4), now: at(nowAt) }))).toEqual([[at(23), at(23.4)]])
    // The whole of it, the range to its end
    expect(areas(build({ series: [{ name: 'p99', points: points(range(0, 22)) }], to: at(24), now: at(nowAt) }))).toEqual([[at(23), at(24)]])
  })

  it('the bucket still filling up, with data: drawn as before, dashed from the one before, never hatched', () => {
    const option = build({ series: [{ name: 'p99', points: [...points(range(0, 22)), [at(23), 120]] }], to: at(23.4), now: at(23.4) })
    expect(areas(option)).toEqual([])
    expect(byId(option, 's0:partial').data).toEqual([
      [at(22), 99.5],
      [at(23), 120],
    ])
    expect(byId(option, 's0:partial').lineStyle.type).toBe('dashed')
    // Alone after a gap, an open circle, the gap before it hatched up to its start
    const lone = build({ series: [{ name: 'p99', points: [...points(range(0, 20)), [at(23), 120]] }], to: at(23.4), now: at(23.4) })
    expect(areas(lone)).toEqual([[at(21), at(23)]])
    expect(byId(lone, 's0:points').data).toEqual([{ value: [at(23), 120], symbol: 'emptyCircle' }])
  })

  it('a run of missing buckets up to the one still filling up: hatched to its start, and no further', () => {
    expect(areas(build({ series: [{ name: 'p99', points: points(range(0, 19)) }], to: at(23.4), now: at(23.4) }))).toEqual([[at(20), at(23)]])
    // Closed, the hatch runs on to the range's end
    expect(areas(build({ series: [{ name: 'p99', points: points(range(0, 19)) }], to: at(23.4), now: at(26) }))).toEqual([[at(20), at(23.4)]])
  })

  it('gapRanges with a bucket size and now: the bucket now is in left out, data or none, and any after it; closed ones as before', () => {
    // Bucket 3 filling up (now 3.4), its part of the range missing: not hatched; 1 and 2 missing and closed: hatched
    expect(gapRanges([at(0)], at(0), at(3.4), 1.5 * H, H, at(3.4))).toEqual([[at(1), at(3)]])
    // Now at its end it has closed: hatched with the rest
    expect(gapRanges([at(0)], at(0), at(3.4), 1.5 * H, H, at(4))).toEqual([[at(1), at(3.4)]])
    // Now (the figures' as_of) in bucket 1, the range drawn to 3.4 by a browser's clock ahead of it: buckets 1 to 3
    // haven't closed as of then, nor begun, and none is hatched
    expect(gapRanges([at(0)], at(0), at(3.4), 1.5 * H, H, at(1.5))).toEqual([])
    // Now before the range: nothing in it has begun as of then. It was all hatched before, as closed with no data
    expect(gapRanges([at(0)], at(0), at(3.4), 1.5 * H, H, at(-1))).toEqual([])
  })

  // The bucket still filling up is on the buckets' own grid, the one their points are on, not the range's start: the
  // service page's range starts where the top bar's does, between its minutes' edges, and its buckets are the API's
  describe('a range that starts between its buckets’ edges, as the service page’s does', () => {
    const M = 60_000
    const t = (h: number, m: number, s = 0) => Date.UTC(2026, 10, 16, h, m, s)
    /** Minutes from 10:00 to `last`, with data, on a range from 10:00:30 to `to`. */
    const service = (last: number, to: number, now: number) =>
      buildTimeChartOption(
        {
          from: t(10, 0, 30),
          to,
          bucketMs: M,
          now,
          series: [{ name: 'Errors', points: Array.from({ length: last + 1 }, (_, i) => [t(10, i), 0.01] as ChartPoint) }],
        },
        PALETTE,
      )

    it('the minute still filling up, with no point yet, is not hatched at the right edge', () => {
      // Data to 10:59; now 11:00:35, the range to 11:00:30: the minute from 11:00 is filling up
      expect(areas(service(59, t(11, 0, 30), t(11, 0, 35)))).toEqual([])
    })

    it('a closed minute with no data is hatched to the edge of the one filling up, never into it, whatever the range’s length', () => {
      // 10:59 closed with no data: hatched to 11:00, not to 11:00:30 (the range's start a whole number of minutes on)
      expect(areas(service(58, t(11, 0, 30), t(11, 0, 35)))).toEqual([[t(10, 59), t(11, 0)]])
      // The range not a whole number of minutes long: still to 11:00, and nothing of the minute filling up
      expect(areas(service(58, t(11, 0, 50), t(11, 0, 55)))).toEqual([[t(10, 59), t(11, 0)]])
    })

    it('once that minute has closed with no data, it is hatched like any other', () => {
      expect(areas(service(59, t(11, 0, 30), t(11, 1, 5)))).toEqual([[t(11, 0), t(11, 0, 30)]])
    })

    it('gapRanges takes the grid from the points, or with none, from the range’s start', () => {
      expect(gapRanges([t(10, 0), t(10, 1)], t(10, 0, 30), t(10, 3, 30), 1.5 * M, M, t(10, 3, 40))).toEqual([[t(10, 2), t(10, 3)]])
      expect(gapRanges([], t(10, 0, 30), t(10, 3, 30), 1.5 * M, M, t(10, 3))).toEqual([[t(10, 0, 30), t(10, 2, 30)]])
    })
  })

  // The page passes its figures' as_of as the chart's now, and that one clock decides which bucket is
  // still filling up for everything that says so: the dashed last segment, the tooltip's "in progress" and the hatch (the
  // live region's, below), never the browser's clock, ahead of the server's or behind it. With the panel open on that
  // bucket its figures are held, and the clock goes on past its end
  describe('one clock: the chart’s now, its figures’ as_of, whatever the browser’s clock says', () => {
    afterEach(() => vi.useRealTimers())
    const clocks = [
      ['behind it', -2 * H],
      ['at it', 0],
      ['ahead of it', 2 * H],
    ] as const
    /** The tooltip's head on the bucket at `t`, as ECharts asks for it there. */
    const tipAt = (option: any, t: number) => option.tooltip.formatter([{ seriesId: 's0', seriesName: 'p99', value: [t, 120], axisValue: t, color: '#000' }])

    it.each(clocks)('the browser’s clock %s: read while bucket 23 filled up, it is dashed, in progress, and its empty part never hatched', (_, off) => {
      vi.useFakeTimers({ now: at(23.4) + off, toFake: ['Date'] })
      // With data in it: dashed from the point before, and in progress in its tooltip
      const withData = build({ series: [{ name: 'p99', points: points(range(0, 23)) }], to: at(23.4), now: at(23.4) })
      expect(byId(withData, 's0:partial')).toBeDefined()
      expect(tipAt(withData, at(23))).toContain('in progress')
      expect(tipAt(withData, at(22))).not.toContain('in progress')
      // With none: no hatch in it
      expect(areas(build({ series: [{ name: 'p99', points: points(range(0, 22)) }], to: at(23.4), now: at(23.4) }))).toEqual([])
    })

    it.each(clocks)('the browser’s clock %s: read after bucket 23 closed, it is drawn solid, not in progress, and hatched where it has no data', (_, off) => {
      vi.useFakeTimers({ now: at(25) + off, toFake: ['Date'] })
      const withData = build({ series: [{ name: 'p99', points: points(range(0, 23)) }], to: at(23.4), now: at(25) })
      expect(byId(withData, 's0:partial')).toBeUndefined()
      expect(tipAt(withData, at(23))).not.toContain('in progress')
      expect(areas(build({ series: [{ name: 'p99', points: points(range(0, 22)) }], to: at(23.4), now: at(25) }))).toEqual([[at(23), at(23.4)]])
    })
  })

  // The platform's settle rule, not a grace period of the chart's own. Every bucket with no data that
  // closed more than SETTLE (5 minutes, from the API) before the chart's now (its as_of) is hatched; newer ones never are.
  // The boundary is platform/drill.py's: settling while as_of - its end < SETTLE, so one closed exactly 5 minutes before
  // has settled. A settling bucket reads as closed: drawn solid where it has data, never "in progress"
  describe('the settle rule: a closed bucket settling for 5 minutes after it closes', () => {
    const MIN = 60_000
    const SETTLE = 5 * MIN
    /** Hours 0 to 22 with data, hour 23 with none, cut at 23.4 by the range; read at `now`. */
    const lastEmpty = (now: number, settleMs = SETTLE) =>
      areas(build({ series: [{ name: 'p99', points: points(range(0, 22)) }], to: at(23.4), now, settleMs }))

    it.each([
      ['4:59', 4 * MIN + 59_000, []],
      ['5:00', 5 * MIN, [[at(23), at(23.4)]]],
      ['5:01', 5 * MIN + 1000, [[at(23), at(23.4)]]],
    ] as const)('an empty bucket that closed %s before as_of: hatched only once it has settled', (_, after, hatched) => {
      expect(lastEmpty(at(24) + after)).toEqual(hatched)
    })

    it('settling, it draws no value: no point, no dashed part', () => {
      const option = build({ series: [{ name: 'p99', points: points(range(0, 22)) }], to: at(23.4), now: at(24) + 2 * MIN, settleMs: SETTLE })
      const drawn = option.series.flatMap((s: any) => (s.data ?? []).map((p: any) => (Array.isArray(p) ? p : p.value)))
      expect(drawn.filter((p: any[]) => p[0] >= at(23) && p[1] != null)).toEqual([])
      expect(byId(option, 's0:partial')).toBeUndefined()
    })

    it('the bucket still filling up, as before: never hatched, data or none', () => {
      expect(lastEmpty(at(23.4))).toEqual([])
      expect(lastEmpty(at(23.9))).toEqual([])
    })

    it('a settling bucket with data is drawn as any closed one: solid, not in progress, not hatched', () => {
      const option = build({ series: [{ name: 'p99', points: points(range(0, 23)) }], to: at(23.4), now: at(24) + 2 * MIN, settleMs: SETTLE })
      expect(byId(option, 's0:partial')).toBeUndefined()
      const tip = option.tooltip.formatter([{ seriesId: 's0', seriesName: 'p99', value: [at(23), 120], axisValue: at(23), color: '#000' }])
      expect(tip).not.toContain('in progress')
      expect(areas(option)).toEqual([])
    })

    it('older gaps are hatched as ever, up to the first bucket still settling', () => {
      // Hours 20 to 23 with no data, read 2 minutes after 23 closed: 20 to 22 hatched, 23 not
      expect(areas(build({ series: [{ name: 'p99', points: points(range(0, 19)) }], to: at(23.4), now: at(24) + 2 * MIN, settleMs: SETTLE }))).toEqual([[at(20), at(23)]])
      expect(gapRanges([at(0)], at(0), at(4), 1.5 * H, H, at(4) + 2 * MIN, SETTLE)).toEqual([[at(1), at(3)]])
      expect(gapRanges([at(0)], at(0), at(4), 1.5 * H, H, at(4) + SETTLE, SETTLE)).toEqual([[at(1), at(4)]])
    })

    it('the service page’s minutes, its range between their edges: the last minute closed 4:59 before as_of not hatched, at 5:00 hatched', () => {
      const t = (h: number, m: number, s = 0) => Date.UTC(2026, 10, 16, h, m, s)
      const service = (now: number) =>
        areas(
          buildTimeChartOption(
            {
              from: t(10, 0, 30),
              to: t(11, 0, 30),
              bucketMs: MIN,
              now,
              settleMs: SETTLE,
              series: [{ name: 'Errors', points: Array.from({ length: 59 }, (_, i) => [t(10, i), 0.01] as ChartPoint) }],
            },
            PALETTE,
          ),
        )
      // 10:59 has no data and closed at 11:00; 11:00, in the range to 11:00:30, none either, closed at 11:01
      expect(service(t(11, 4, 59))).toEqual([])
      expect(service(t(11, 5))).toEqual([[t(10, 59), t(11, 0)]])
      expect(service(t(11, 6))).toEqual([[t(10, 59), t(11, 0, 30)]])
    })

    it('without the API’s settle_seconds, no settling: the bucket still filling up alone is left out', () => {
      expect(lastEmpty(at(24) + MIN, 0)).toEqual([[at(23), at(23.4)]])
      expect(lastEmpty(at(24) + MIN, Number.NaN)).toEqual([[at(23), at(23.4)]])
    })
  })

  it('gapRanges without a bucket size: readings as instants, now leaving nothing out', () => {
    expect(gapRanges([at(0)], at(0), at(3.4), 1.5 * H, 0, at(3.4))).toEqual([[at(0), at(3.4)]])
    expect(gapRanges([at(1), at(3)], at(0), at(4), 1.5 * H, 0, at(3.5))).toEqual([[at(1), at(3)]])
  })

  it('gapRanges with a bucket size: the range’s edges are bucket edges, a missing bucket there hatched however near', () => {
    // A lone bucket between two missing ones, the first in the range among them
    expect(gapRanges([at(1), at(3)], at(0), at(4), 1.5 * H, H)).toEqual([
      [at(0), at(1)],
      [at(2), at(3)],
    ])
    // Missing runs at both ends
    expect(gapRanges([at(2), at(3)], at(0), at(6), 1.5 * H, H)).toEqual([
      [at(0), at(2)],
      [at(4), at(6)],
    ])
  })

  it('gapRanges without a bucket size: readings as instants, as before', () => {
    // From one reading to the next where they're more than 1.5 steps apart, the range's ends taken as readings too, so
    // an hour from either end of the range to its nearest reading is no gap
    expect(gapRanges([at(1), at(3)], at(0), at(4), 1.5 * H)).toEqual([[at(1), at(3)]])
    expect(gapRanges([at(2), at(3)], at(0), at(6), 1.5 * H)).toEqual([
      [at(0), at(2)],
      [at(3), at(6)],
    ])
  })

  it('day buckets across the end of summer time, a lone day with data between empty ones: the days with data never hatched', () => {
    const D = (day: number) => Date.UTC(2026, 9, day)
    const option = buildTimeChartOption(
      {
        from: D(20),
        to: D(30),
        bucketMs: DAY_MS,
        now: D(31),
        series: [{ name: 'Errors', points: [20, 21, 23, 25, 27, 28, 29].map(day => [D(day), 1] as ChartPoint) }],
      },
      PALETTE,
    )
    expect(areas(option)).toEqual([
      [D(22), D(23)],
      [D(24), D(25)],
      [D(26), D(27)],
    ])
  })

  it('a chart of readings keeps its readings as instants: a gap runs from one to the next', () => {
    expect(gapRanges([at(0), at(3)], at(0), at(3), 1.5 * H)).toEqual([[at(0), at(3)]])
    expect(gapRanges([at(0), at(3)], at(0), at(3), 1.5 * H, H)).toEqual([[at(1), at(3)]])
  })

  it('hatches nothing when the data covers the range', () => {
    const option = build({ series: [{ name: 'p99', points: points(range(0, 24)) }] })
    expect(areas(option)).toEqual([])
  })

  it('names only the gaps wide enough for the words', () => {
    const option = build({ series: [{ name: 'p99', points: points([...range(0, 3), ...range(12, 24)]) }] })
    const [first] = option.series[0].markArea.data
    expect(first[0]).toMatchObject({ name: 'No data', label: { show: true } })

    const narrow = build({ series: [{ name: 'p99', points: points([...range(0, 10), ...range(12, 24)]) }] })
    expect(narrow.series[0].markArea.data[0][0].label.show).toBe(false)
  })

  it('hatches only where no series has data', () => {
    const option = build({
      series: [
        { name: 'p99', points: points([...range(0, 10), ...range(16, 24)]) },
        { name: 'p50', points: points(range(8, 24)) },
      ],
    })
    expect(areas(option)).toEqual([])
  })

  it('dashes the unfinished last bucket', () => {
    const option = build({ series: [{ name: 'p99', points: points(range(0, 7)) }], now: at(7.5) })
    const main = byId(option, 's0')
    const partial = byId(option, 's0:partial')
    expect(last(main.data)).toEqual([at(6), 99.5])
    expect(partial).toMatchObject({ type: 'line', name: 'p99', lineStyle: { type: 'dashed' } })
    expect(partial.data).toEqual([[at(6), 99.5], [at(7), 99.5]])
  })

  it('draws a finished last bucket solid', () => {
    const option = build({ series: [{ name: 'p99', points: points(range(0, 7)) }], now: at(8) })
    expect(byId(option, 's0:partial')).toBeUndefined()
    expect(last(byId(option, 's0').data)).toEqual([at(7), 99.5])
  })

  it('draws a point with gaps on both sides as a dot, hollow while unfinished', () => {
    const option = build({ series: [{ name: 'p99', points: points([0, 1, 2, 6, 10]) }], now: at(10.5) })
    const dots = byId(option, 's0:points')
    expect(dots).toMatchObject({ type: 'scatter', name: 'p99' })
    expect(dots.data).toEqual([[at(6), 99.5], { value: [at(10), 99.5], symbol: 'emptyCircle' }])
    expect(byId(option, 's0:partial')).toBeUndefined()
  })

  it('labels the target inside the plot, dashed and quiet', () => {
    const option = build({
      series: [{ name: 'Availability', points: points(range(0, 24)) }],
      target: { value: 97.89, label: 'Target 97.89%' },
    })
    const [target] = option.series[0].markLine.data
    expect(target).toMatchObject({
      yAxis: 97.89,
      name: 'Target 97.89%',
      lineStyle: { type: 'dashed', color: PALETTE.text3 },
      label: { formatter: '{b}', position: 'insideEndTop' },
    })
    // Its words, over the series
    expect(byId(option, 'target').markLine.data[0]).toMatchObject({
      yAxis: 97.89,
      name: 'Target 97.89%',
      label: { formatter: '{b}', position: 'insideEndTop', color: PALETTE.text3 },
    })
  })

  it('marks deploys in the range with their version', () => {
    const option = build({
      series: [{ name: 'Availability', points: points(range(0, 24)) }],
      deploys: [
        { at: at(5), label: 'v2.3.1' },
        { at: new Date(at(9)).toISOString(), label: 'v2.3.2' },
        { at: at(30), label: 'v2.4.0' },
      ],
    })
    const lines = option.series[0].markLine.data
    expect(lines.map((l: any) => [l.xAxis, l.name])).toEqual([
      [at(5), 'v2.3.1'],
      [at(9), 'v2.3.2'],
    ])
    expect(lines[0]).toMatchObject({ lineStyle: { color: PALETTE.accent }, label: { color: PALETTE.accent } })
    // Room above the plot for the version labels
    expect(option.grid.top).toBeGreaterThan(build({ series: [{ name: 'a', points: points([0, 1]) }] }).grid.top)
  })

  it('puts the marks on one series, and the target’s words on their own, over the series', () => {
    const option = build({
      series: [
        { name: 'p99', points: points(range(0, 24)) },
        { name: 'p50', points: points(range(0, 24)) },
      ],
      target: { value: 300, label: 'Target 300 ms' },
    })
    expect(option.series.filter((s: any) => s.markLine).map((s: any) => s.id)).toEqual(['s0', 'target'])
  })

  it('colours series by tone: accent first, text-3 after', () => {
    const option = build({
      series: [
        { name: 'p99', points: points([0, 1]) },
        { name: 'p50', points: points([0, 1]) },
        { name: 'breach', points: points([0, 1]), tone: 'bad' },
      ],
    })
    expect(option.series.map((s: any) => s.lineStyle.color)).toEqual([PALETTE.accent, PALETTE.text3, PALETTE.bad])
  })

  it('stretches the y axis to a round number to show a target below the data', () => {
    const option = build({
      series: [{ name: 'Availability', points: [[at(0), 99.2], [at(1), 99.99]] }],
      target: { value: 97.89, label: 'Target 97.89%' },
      yMax: 100,
    })
    expect(option.yAxis.min).toBe(97.5)
    expect(option.yAxis.max).toBe(100)
  })

  it('styles the axes and the tooltip from the palette', () => {
    const option = build({ series: [{ name: 'p99', points: points([0, 1]) }] })
    expect(option.xAxis.axisLine.lineStyle.color).toBe(PALETTE.line)
    expect(option.xAxis.axisLabel).toMatchObject({ color: PALETTE.text3, fontSize: 11 })
    expect(option.yAxis.splitLine.lineStyle.color).toBe(PALETTE.line)
    expect(option.tooltip).toMatchObject({
      trigger: 'axis',
      backgroundColor: PALETTE.surface,
      borderColor: PALETTE.line,
      textStyle: { color: PALETTE.text },
    })
  })

  it('formats values on the axis and in the tooltip, once per series', () => {
    const fmt = (v: number) => `${v.toFixed(2)}%`
    const option = build({
      series: [{ name: 'Availability', points: points(range(0, 7)) }],
      now: at(7.5),
      formatValue: fmt,
      deploys: [{ at: at(6) + 20 * 60_000, label: 'v2.3.1' }],
    })
    expect(option.yAxis.axisLabel.formatter(99.5)).toBe('99.50%')

    // At the last finished point, the main line and the dashed segment both answer
    const html: string = option.tooltip.formatter([
      { seriesId: 's0', seriesName: 'Availability', value: [at(6), 99.5], color: PALETTE.accent, axisValue: at(6) },
      { seriesId: 's0:partial', seriesName: 'Availability', value: [at(6), 99.5], color: PALETTE.accent, axisValue: at(6) },
    ])
    expect(html.match(/99\.50%/g)).toHaveLength(1)
    expect(html).toContain('Deploy v2.3.1')
    expect(html).not.toContain('in progress')

    const unfinished: string = option.tooltip.formatter([
      { seriesId: 's0:partial', seriesName: 'Availability', value: [at(7), 99.5], color: PALETTE.accent, axisValue: at(7) },
    ])
    expect(unfinished).toContain('in progress')
  })

  // An SLI's tooltip reads its bucket's counts, rounded once (formatSli), where its line is drawn from the API's SLI
  it('reads a point in a series’ own words in the tooltip, by its time, where the series has them; the axis and other series keep formatValue', () => {
    const fmt = (v: number) => `${v.toFixed(2)} v`
    const own = vi.fn((t: number, v: number) => `own ${(t - T0) / H} ${v}`)
    const option = build({
      series: [
        { name: 'SLI', points: points(range(0, 7), 0.98475), formatPoint: own },
        { name: 'Other', points: points(range(0, 7), 2) },
      ],
      now: at(8),
      formatValue: fmt,
    })
    const html: string = option.tooltip.formatter([
      { seriesId: 's0', seriesName: 'SLI', value: [at(3), 0.98475], color: PALETTE.accent, axisValue: at(3) },
      { seriesId: 's1', seriesName: 'Other', value: [at(3), 2], color: PALETTE.text3, axisValue: at(3) },
    ])
    expect(html).toContain('own 3 0.98475')
    expect(html).toContain('2.00 v')
    expect(own).toHaveBeenCalledWith(at(3), 0.98475)
    expect(option.yAxis.axisLabel.formatter(0.5)).toBe('0.50 v')
  })

  it('escapes series names in the tooltip', () => {
    const option = build({ series: [{ name: '<b>p99</b>', points: points([0, 1]) }] })
    const html: string = option.tooltip.formatter([
      { seriesId: 's0', seriesName: '<b>p99</b>', value: [at(0), 1], color: PALETTE.accent, axisValue: at(0) },
    ])
    expect(html).not.toContain('<b>')
  })
})

describe('readings and extra lines', () => {
  const data = (over: Partial<TimeChartData> = {}): TimeChartData => ({
    series: [{ name: 'Budget left', points: points(range(0, 5), 0.7), endLabel: '70.0%' }],
    from: at(0),
    to: at(5),
    bucketMs: H,
    now: at(5),
    ...over,
  })
  const seriesOf = (o: ReturnType<typeof buildTimeChartOption>) => o.series as { id: string; endLabel?: { show: boolean; formatter: () => string }; markLine?: { data: { name: string; yAxis?: number }[] } }[]

  it('does not dash the last point of readings, as a reading is not a bucket filling up', () => {
    const o = buildTimeChartOption(data({ readings: true }), PALETTE)
    expect(seriesOf(o).map(s => s.id)).toEqual(['s0'])
    expect(seriesOf(buildTimeChartOption(data(), PALETTE)).map(s => s.id)).toContain('s0:partial')
  })

  it('labels the line at its end', () => {
    const o = buildTimeChartOption(data({ readings: true }), PALETTE)
    expect(seriesOf(o)[0]?.endLabel?.formatter()).toBe('70.0%')
  })

  it("puts the target's label at the start of its line, above it, away from the end label", () => {
    const target = (o: ReturnType<typeof buildTimeChartOption>) =>
      seriesOf(o)[0]?.markLine?.data.find(l => l.name === 'At risk at 25% or less') as unknown as { label?: { position?: string } } | undefined
    const labelled = buildTimeChartOption(data({ readings: true, target: { value: 0.25, label: 'At risk at 25% or less' } }), PALETTE)
    expect(target(labelled)?.label?.position).toBe('insideStartTop')
    // Below the line where asked, still at its start
    const below = buildTimeChartOption(data({ readings: true, target: { value: 0.25, label: 'At risk at 25% or less', labelBelow: true } }), PALETTE)
    expect(target(below)?.label?.position).toBe('insideStartBottom')
    // With no end label there's nothing to meet: the label stays at the end
    const plain = buildTimeChartOption(
      data({ series: [{ name: 'Budget left', points: points(range(0, 5), 0.7) }], target: { value: 0.25, label: 'At risk at 25% or less' } }),
      PALETTE,
    )
    expect(target(plain)?.label?.position).toBe('insideEndTop')
    // Readings whose last one is null have no end label either: the label stays at the end
    const unlabelled = buildTimeChartOption(
      data({ readings: true, series: [{ name: 'Budget left', points: points(range(0, 5), 0.7) }], target: { value: 0.25, label: 'At risk at 25% or less' } }),
      PALETTE,
    )
    expect(target(unlabelled)?.label?.position).toBe('insideEndTop')
  })

  it(`on a chart whose target label sits at the line's start, puts a gap's "No data" in the half of the plot away from the line: the top when the line is under the plot's middle, otherwise the bottom`, () => {
    // Readings only over the range's last 5 hours of 25: a gap from its start, under the target's label
    const gapped = (target: TimeChartData['target'], endLabel: string | null = '30.0%', yMax = 1) =>
      buildTimeChartOption(
        data({ readings: true, from: at(-20), yMin: 0, yMax, series: [{ name: 'Budget left', points: points(range(0, 5), 0.3), endLabel: endLabel ?? undefined }], target }),
        PALETTE,
      )
    const noData = (o: ReturnType<typeof buildTimeChartOption>) => {
      const [first] = (o.series as { markArea: { data: { name: string; label: { show: boolean; position: string } }[][] } }[])[0]!.markArea.data
      expect(first?.[0]).toMatchObject({ name: 'No data', label: { show: true } })
      return first?.[0]?.label.position
    }
    // The line under the plot's middle, its label above it: the gap is named at its top
    expect(noData(gapped({ value: 0.4, label: 'At risk at 40% or less' }))).toBe('insideTop')
    expect(noData(gapped({ value: 0.45, label: 'At risk at 45% or less', labelBelow: true }))).toBe('insideTop')
    // Otherwise, the line at or over the middle: at its bottom
    expect(noData(gapped({ value: 0.5, label: 'At risk at 50% or less' }))).toBe('insideBottom')
    expect(noData(gapped({ value: 0.6, label: 'At risk at 60% or less', labelBelow: true }))).toBe('insideBottom')
    // The plot's middle, not the middle of 0 to 1
    expect(noData(gapped({ value: 0.6, label: 'At risk at 60% or less' }, '30.0%', 2))).toBe('insideTop')
    // At the middle boundary: just under it the top, at it the bottom
    expect(noData(gapped({ value: 0.4999, label: 'At risk at 49.99% or less' }))).toBe('insideTop')
    expect(noData(gapped({ value: 0.9999, label: 'At risk at 99.99% or less' }, '30.0%', 2))).toBe('insideTop')
    expect(noData(gapped({ value: 1, label: 'At risk at 100% or less' }, '30.0%', 2))).toBe('insideBottom')
    // With the target's label at the line's end, or no target, the gap is named in its middle
    expect(noData(gapped({ value: 0.4, label: 'At risk at 40% or less' }, null))).toBe('inside')
    expect(noData(gapped(undefined))).toBe('inside')
  })

  it(`on a chart whose target label sits at the line's start and whose bounds are left to the axis, puts a gap's "No data" in the half of the plot away from the line, the plot running over the data and the line`, () => {
    // Readings only over the range's last 5 hours of 25, and no y bounds given
    const unbounded = (values: number[], target: number) => {
      const o = buildTimeChartOption(
        data({
          readings: true,
          from: at(-20),
          series: [{ name: 'Budget left', points: values.map((v, i) => [at(i), v] as ChartPoint), endLabel: '30.0%' }],
          target: { value: target, label: 'At risk' },
        }),
        PALETTE,
      )
      const [first] = (o.series as { markArea: { data: { name: string; label: { position: string } }[][] } }[])[0]!.markArea.data
      expect(first?.[0]?.name).toBe('No data')
      return first?.[0]?.label.position
    }
    const spread = [0.1, 0.9, 0.5, 0.3, 0.7, 0.3]
    // The line under the middle of 10% to 90%: the top; at or over it: the bottom
    expect(unbounded(spread, 0.3)).toBe('insideTop')
    expect(unbounded(spread, 0.5)).toBe('insideBottom')
    expect(unbounded(spread, 0.7)).toBe('insideBottom')
    // A line over the data is at the plot's top, and one under it at its bottom
    expect(unbounded([0.3, 0.3, 0.3, 0.3, 0.3, 0.3], 0.4)).toBe('insideBottom')
    expect(unbounded([0.7, 0.7, 0.7, 0.7, 0.7, 0.7], 0.25)).toBe('insideTop')
  })

  it('draws extra lines without stretching the axis to them', () => {
    const o = buildTimeChartOption(data({ lines: [{ value: 6, label: '6×' }], readings: true }), PALETTE)
    expect(seriesOf(o)[0]?.markLine?.data).toEqual([expect.objectContaining({ name: '6×', yAxis: 6 })])
    expect((o.yAxis as { max?: number }).max).toBeUndefined()
  })

  it('keeps a count axis on whole numbers', () => {
    expect((buildTimeChartOption(data({ yWhole: true }), PALETTE).yAxis as { minInterval?: number }).minInterval).toBe(1)
    expect((buildTimeChartOption(data(), PALETTE).yAxis as { minInterval?: number }).minInterval).toBeUndefined()
  })

  it('can format the axis apart from the tooltip', () => {
    const o = buildTimeChartOption(data({ formatValue: v => `${v} exact`, formatAxis: v => `${v} round` }), PALETTE)
    const label = (o.yAxis as { axisLabel: { formatter: (v: number) => string } }).axisLabel
    expect(label.formatter(1)).toBe('1 round')
  })
})

// A share's axis, the service page's Errors: never above 100%, its own pick below that. Drawn by ECharts itself (server
// side, as SVG), so the y axis's ends and ticks are the ones a reader sees
describe('a capped y axis', () => {
  // jsdom has no canvas: ECharts measures its text by its own table of widths, as it does without one, unasked
  beforeAll(() => echartsFull.setPlatformAPI({ createCanvas: () => null as unknown as HTMLCanvasElement }))
  /** The y axis's ends and ticks as ECharts lays out `option`. */
  function laidOut(option: unknown): { extent: number[]; ticks: number[] } {
    const chart = echartsFull.init(null, null, { renderer: 'svg', ssr: true, width: 560, height: 170 })
    try {
      chart.setOption(option as Parameters<typeof chart.setOption>[0])
      const scale = (chart as any).getModel().getComponent('yAxis', 0).axis.scale
      return { extent: scale.getExtent(), ticks: scale.getTicks().map((t: { value: number }) => t.value) }
    } finally {
      chart.dispose()
    }
  }
  const share = (values: number[], extra: Partial<TimeChartData> = {}) =>
    build({ series: [{ name: 'Errors', points: values.map((v, i) => [at(i), v] as ChartPoint) }], yMin: 0, ...extra })

  it.each([
    ['every request failed', [1, 1, 1]],
    ['all of one bucket failed', [0, 0.02, 1]],
    ['no request failed', [0, 0, 0]],
    ['a few failed, then all', [0.4, 0.98, 1]],
  ])('%s: the axis ends at 100%%, ticks every 25%%', (_, values) => {
    const { extent, ticks } = laidOut(share(values, { yCap: 1 }))
    expect(extent).toEqual([0, 1])
    expect(ticks).toEqual([0, 0.25, 0.5, 0.75, 1])
  })

  it.each([
    ['3% failed', [0, 0.01, 0.03]],
    ['half failed', [0.2, 0.5]],
    ['nearly all failed', [0.4, 0.99]],
    ['under 1% failed', [0.0004, 0.0021]],
  ])('%s: the axis picks its own top, as it would with no cap', (_, values) => {
    const capped = share(values, { yCap: 1 })
    expect(capped.yAxis.max).toBeUndefined()
    expect(capped.yAxis.interval).toBeUndefined()
    const { extent } = laidOut(capped)
    expect(extent).toEqual(laidOut(share(values)).extent)
    expect(extent[1]).toBeLessThanOrEqual(1)
  })

  it('without the cap, as before: every request failed reads past 100%', () => {
    expect(laidOut(share([1, 1, 1])).extent[1]).toBeGreaterThan(1)
  })

  it('yAutoTop is the top ECharts picks with the bottom set', () => {
    for (const hi of [0.0021, 0.03, 0.5, 0.79, 0.81, 0.99, 1, 3, 37, 1234]) {
      expect(yAutoTop(0, hi)).toBe(laidOut(share([0, hi])).extent[1])
    }
    expect(yAutoTop(0, 0)).toBe(laidOut(share([0, 0])).extent[1])
    expect(yAutoTop(0, 0.4, 1)).toBe(1)
  })

  it('capYAxis brings a set top down to the cap, keeps a set interval, and leaves an axis without a cap alone', () => {
    expect(capYAxis({ min: 0, max: 1.5 }, [1], 1, undefined, undefined)).toEqual({ min: 0, max: 1, interval: undefined })
    expect(capYAxis({ min: 0 }, [1], 1, 0.5, undefined)).toEqual({ min: 0, max: 1, interval: 0.5 })
    expect(capYAxis({ min: 0 }, [1], undefined, undefined, undefined)).toEqual({ min: 0, max: undefined, interval: undefined })
    // With no set bottom there's no pick to measure: left to the axis
    expect(capYAxis({}, [1], 1, undefined, undefined)).toEqual({ min: undefined, max: undefined, interval: undefined })
  })
})

describe('chart helpers', () => {
  it('gapRanges treats the range edges as data', () => {
    expect(gapRanges([], at(0), at(4), 1.5 * H)).toEqual([[at(0), at(4)]])
    expect(gapRanges([at(0), at(1)], at(0), at(1), 1.5 * H)).toEqual([])
    // A point just before the range covers its start
    expect(gapRanges([at(-0.5), at(1)], at(0), at(1), 1.5 * H)).toEqual([])
  })

  it('hasChartData is false for nulls and for points outside the range', () => {
    const base = { from: at(0), to: at(24), bucketMs: H }
    expect(hasChartData({ ...base, series: [{ name: 'a', points: [[at(1), null], [at(2), null]] }] })).toBe(false)
    expect(hasChartData({ ...base, series: [{ name: 'a', points: points([30, 31]) }] })).toBe(false)
    expect(hasChartData({ ...base, series: [{ name: 'a', points: [] }, { name: 'b', points: points([3]) }] })).toBe(true)
  })

  it('yBounds leaves the axis alone when the target is inside the data', () => {
    expect(yBounds([99.2, 99.9], 99.5, undefined, undefined)).toEqual({ min: undefined, max: undefined })
    expect(yBounds([120, 260], 300, 0, undefined)).toEqual({ min: 0, max: 350 })
  })

  it('yBounds copes with 90 days at one minute', () => {
    const values = Array.from({ length: 129_600 }, (_, i) => 99 + (i % 100) / 100)
    expect(yBounds(values, 97.89, undefined, 100).min).toBe(97.5)
  })
})

describe('TimeChart', () => {
  afterEach(() => {
    // Unmount first, so taking the class off doesn't update a mounted chart outside act
    cleanup()
    charts.options = []
    document.documentElement.classList.remove('dark')
    document.head.querySelectorAll('style[data-test-tokens]').forEach(s => s.remove())
  })

  const SERIES = [{ name: 'Availability', points: points(range(0, 23)) }]

  it('is a figure named by its label, drawn at its height', () => {
    render(
      <ThemeProvider>
        <TimeChart label="Checkout availability, last day" series={SERIES} from={at(0)} to={at(24)} bucketMs={H} now={at(30)} height={180} />
      </ThemeProvider>,
    )
    expect(screen.getByRole('img', { name: 'Checkout availability, last day' })).toBeInTheDocument()
    expect(screen.getByTestId('echarts')).toHaveStyle({ width: '100%', height: '180px' })
    const option = last(charts.options)
    expect(option.xAxis).toMatchObject({ min: at(0), max: at(24) })
  })

  it('draws at once, not lazily: ECharts says it has finished only after a draw with no update pending', () => {
    render(
      <ThemeProvider>
        <TimeChart label="Checkout availability, last day" series={SERIES} from={at(0)} to={at(24)} bucketMs={H} now={at(30)} />
      </ThemeProvider>,
    )
    expect(charts.props).toMatchObject({ notMerge: true })
    expect(charts.props.lazyUpdate).toBeUndefined()
  })

  it('fits the chart to its width when it is handed over, and again when its width changes', () => {
    const realObserver = window.ResizeObserver
    const observers: ((width: number) => void)[] = []
    window.ResizeObserver = class {
      callback: ResizeObserverCallback
      constructor(callback: ResizeObserverCallback) {
        this.callback = callback
      }
      observe() {
        observers.push(width => this.callback([{ contentRect: { width } } as ResizeObserverEntry], this as unknown as ResizeObserver))
      }
      unobserve() {}
      disconnect() {}
    } as unknown as typeof ResizeObserver
    try {
      charts.resizes = 0
      render(
        <ThemeProvider>
          <TimeChart label="Checkout availability, last day" series={SERIES} from={at(0)} to={at(24)} bucketMs={H} now={at(30)} />
        </ThemeProvider>,
      )
      const handedOver = charts.resizes
      expect(handedOver).toBeGreaterThan(0)
      // The card changes width, as when the page's charts go to one column
      act(() => observers.forEach(o => o(716)))
      expect(charts.resizes).toBe(handedOver + 1)
      // Under 20 px of change is left to ECharts' own sensor
      act(() => observers.forEach(o => o(712)))
      expect(charts.resizes).toBe(handedOver + 1)
    } finally {
      window.ResizeObserver = realObserver
    }
  })

  it('shows "No data in this range" instead of an empty chart', () => {
    render(
      <ThemeProvider>
        <TimeChart
          label="Search latency"
          series={[{ name: 'p99', points: [[at(1), null]] }]}
          from={at(0)}
          to={at(24)}
          bucketMs={H}
        />
      </ThemeProvider>,
    )
    expect(screen.getByRole('img', { name: 'Search latency: no data in this range' })).toBeInTheDocument()
    expect(screen.queryByTestId('echarts')).not.toBeInTheDocument()
    expect(charts.options).toHaveLength(0)
  })

  // A chart a reader picks on keeps a figure to take focus back to with no data in its range: outside the Tab order,
  // nothing on it to pick, its ring the chart's on a key's focus
  it('with no data, a chart a reader picks on is a figure that takes focus from a script, outside the Tab order; one that picks nothing takes none', () => {
    const empty = (onSelect?: () => void) => (
      <ThemeProvider>
        <TimeChart label="Errors" series={[{ name: 'Errors', points: [] }]} from={at(0)} to={at(24)} bucketMs={H} onSelect={onSelect} />
      </ThemeProvider>
    )
    const { rerender } = render(empty(vi.fn()))
    const figure = screen.getByRole('img', { name: 'Errors: no data in this range' })
    expect(figure).toHaveAttribute('tabindex', '-1')
    expect(figure).toHaveClass('focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:outline-offset-2', 'focus-visible:outline-accent')
    expect(screen.queryByRole('application')).toBeNull()
    act(() => figure.focus())
    expect(figure).toHaveFocus()
    rerender(empty())
    expect(screen.getByRole('img', { name: 'Errors: no data in this range' })).not.toHaveAttribute('tabindex')
  })

  it('takes its colours from the tokens, and again when the theme flips', async () => {
    const style = document.createElement('style')
    style.dataset.testTokens = ''
    style.textContent = ':root { --accent: #111111; --line: #aaaaaa } .dark { --accent: #222222; --line: #bbbbbb }'
    document.head.appendChild(style)

    function DarkSwitch() {
      const { setTheme } = useTheme()
      return (
        <button type="button" onClick={() => setTheme('dark')}>
          Dark
        </button>
      )
    }

    render(
      <ThemeProvider>
        <DarkSwitch />
        <TimeChart label="Availability" series={SERIES} from={at(0)} to={at(24)} bucketMs={H} now={at(30)} />
      </ThemeProvider>,
    )
    const latest = () => last(charts.options)
    expect(latest().series[0].lineStyle.color).toBe('#111111')
    expect(latest().xAxis.axisLine.lineStyle.color).toBe('#aaaaaa')

    // The provider flips the class after the chart's effect has run; the chart sees it anyway.
    // An async act, so the class watcher's update lands inside it.
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Dark' }))
    })
    await waitFor(() => expect(latest().series[0].lineStyle.color).toBe('#222222'))
    expect(latest().xAxis.axisLine.lineStyle.color).toBe('#bbbbbb')
  })
})

describe('tickCount', () => {
  it('asks a narrow chart for fewer ticks, so its dates stay evenly spaced', () => {
    expect(tickCount(330)).toBe(3)
    expect(tickCount(160)).toBe(2)
    expect(tickCount(1400)).toBe(8)
    expect(tickCount(undefined)).toBeUndefined()
    expect(tickCount(0)).toBeUndefined()
  })
})

describe('line labels', () => {
  it('keeps the highest and each that clears the one above it', () => {
    expect([...clearLineLabels([1, 6, 14.4], 10)]).toEqual([14.4, 6, 1])
    // 8.4 apart is 12.6 px, too close; 13.4 apart is 20.1 px
    expect([...clearLineLabels([1, 6, 14.4], 1.5)]).toEqual([14.4, 1])
    expect([...clearLineLabels([1, 6, 14.4], 0.13)]).toEqual([14.4])
  })

  it('keeps them all with no scale to measure by', () => {
    expect([...clearLineLabels([1, 6, 14.4], null)]).toEqual([1, 6, 14.4])
  })

  it('draws every line at a high scale, with only the top label', () => {
    const option: any = buildTimeChartOption(
      {
        from: at(0),
        to: at(24),
        bucketMs: H,
        now: at(1000),
        series: [{ name: 'Burn rate', points: points(range(0, 24), 900) }],
        lines: [1, 6, 14.4].map(v => ({ value: v, label: `${v}×` })),
        yMin: 0,
        yMax: 1000,
      },
      PALETTE,
      { heightPx: 190 },
    )
    const marks = option.series.flatMap((s: any) => s.markLine?.data ?? [])
    expect(marks.map((m: any) => m.yAxis)).toEqual([1, 6, 14.4])
    expect(marks.map((m: any) => m.label.show)).toEqual([false, false, true])
  })

  it('labels every line when the scale has room', () => {
    const option: any = buildTimeChartOption(
      {
        from: at(0),
        to: at(24),
        bucketMs: H,
        now: at(1000),
        series: [{ name: 'Burn rate', points: points(range(0, 24), 10) }],
        lines: [1, 6, 14.4].map(v => ({ value: v, label: `${v}×` })),
        yMin: 0,
        yMax: 20,
      },
      PALETTE,
      { heightPx: 190 },
    )
    const marks = option.series.flatMap((s: any) => s.markLine?.data ?? [])
    expect(marks.map((m: any) => m.label.show)).toEqual([true, true, true])
  })
})

describe('deploy labels', () => {
  const MINUTE = 60_000
  const DAY = 24 * H
  afterEach(() => {
    cleanup()
    charts.options = []
  })
  const day = (d: number) => T0 + d * DAY
  // Six deploys in ten days on a 90-day chart
  const CLUSTER = [
    { at: day(80), label: '0.9.2' },
    { at: day(81.5), label: '0.9.3' },
    { at: day(83), label: '0.10.0' },
    { at: day(85), label: '0.9.3' },
    { at: day(87), label: '0.10.1' },
    { at: day(89), label: '1.0.0' },
  ]
  const ninetyDays = (deploys = CLUSTER, from = day(0), to = day(90)): TimeChartData => ({
    from,
    to,
    bucketMs: DAY,
    now: day(1000),
    series: [{ name: 'SLI', points: Array.from({ length: 90 }, (_, i): ChartPoint => [day(i), 99.5]) }],
    target: { value: 99, label: 'Target 99.00%' },
    deploys,
  })
  const deployMarks = (option: any) => option.series[0].markLine.data.filter((m: any) => m.xAxis != null)
  const shown = (option: any) => deployMarks(option).filter((m: any) => m.label.show !== false)
  /** Where each shown label is across the chart, centred on its line, from the axis's scale at this plot width. */
  const spans = (option: any, plotPx: number) => {
    const { min, max } = option.xAxis
    return shown(option)
      .map((m: any) => {
        const x = ((m.xAxis - min) / (max - min)) * plotPx
        const w = labelWidthPx(m.name, m.label.fontSize)
        return [x - w / 2, x + w / 2] as const
      })
      .sort((a: readonly number[], b: readonly number[]) => a[0]! - b[0]!)
  }

  it('keeps one label for deploys too close to tell apart: the latest', () => {
    // 100 px wide labels a minute apart, at a pixel a minute
    const close = [0, 1, 2].map(m => ({ at: T0 + m * MINUTE, widthPx: 100 }))
    expect([...clearDeployLabels(close, 1 / MINUTE)]).toEqual([2])
  })

  it('keeps every label of deploys well spaced', () => {
    const spaced = [0, 200, 400].map(m => ({ at: T0 + m * MINUTE, widthPx: 100 }))
    expect([...clearDeployLabels(spaced, 1 / MINUTE)].sort()).toEqual([0, 1, 2])
  })

  it('in a cluster beside a deploy on its own, keeps the latest of the cluster and the one on its own', () => {
    const list = [0, 300, 301, 302].map(m => ({ at: T0 + m * MINUTE, widthPx: 40 }))
    expect([...clearDeployLabels(list, 1 / MINUTE)].sort()).toEqual([0, 3])
  })

  it('measures from the labels’ own widths: wide labels need more room than narrow ones the same distance apart', () => {
    const apart = (widthPx: number) => [0, 60].map(m => ({ at: T0 + m * MINUTE, widthPx }))
    expect(clearDeployLabels(apart(40), 1 / MINUTE).size).toBe(2)
    expect(clearDeployLabels(apart(80), 1 / MINUTE).size).toBe(1)
  })

  it('keeps the latest by its time, whatever the order the deploys come in', () => {
    const list = [5, 0, 2].map(m => ({ at: T0 + m * MINUTE, widthPx: 100 }))
    expect([...clearDeployLabels(list, 1 / MINUTE)]).toEqual([0])
  })

  it('keeps one label for deploys at the same time', () => {
    const list = [0, 0].map(m => ({ at: T0 + m * MINUTE, widthPx: 30 }))
    expect(clearDeployLabels(list, 1).size).toBe(1)
  })

  it('keeps them all with no scale to measure by', () => {
    const close = [0, 1, 2].map(m => ({ at: T0 + m * MINUTE, widthPx: 100 }))
    expect([...clearDeployLabels(close, null)].sort()).toEqual([0, 1, 2])
  })

  it('on a 90-day chart with six deploys in ten days, draws every marker line and no two labels over each other', () => {
    const option = buildTimeChartOption(ninetyDays(), PALETTE, { widthPx: 720, heightPx: 190 }) as any
    const marks = deployMarks(option)
    // Every deploy keeps its line, drawn as before
    expect(marks.map((m: any) => [m.xAxis, m.name])).toEqual(CLUSTER.map(d => [d.at, d.label]))
    for (const m of marks) expect(m.lineStyle).toMatchObject({ color: PALETTE.accent, type: 'solid', width: 1 })
    // The latest keeps its label; some of the cluster's are left out, and those shown clear each other
    const labelled = shown(option)
    expect(labelled.map((m: any) => m.name)).toContain('1.0.0')
    expect(labelled.length).toBeLessThan(CLUSTER.length)
    // Across the plot: the chart's width less the room its axes take
    const at = spans(option, 720 - 4 - 16 - 48)
    for (let i = 1; i < at.length; i++) expect(at[i]![0]).toBeGreaterThan(at[i - 1]![1])
  })

  it('still names every deploy in the tooltip, at each one’s day', () => {
    const option = buildTimeChartOption(ninetyDays(), PALETTE, { widthPx: 720, heightPx: 190 }) as any
    for (const d of CLUSTER) {
      const start = Math.floor((d.at - T0) / DAY) * DAY + T0
      const html: string = option.tooltip.formatter([
        { seriesId: 's0', seriesName: 'SLI', value: [start, 99.5], color: PALETTE.accent, axisValue: start },
      ])
      expect(html).toContain(`Deploy ${d.label}`)
    }
  })

  it('reads as before on a 24-hour chart with one or two deploys', () => {
    const day1 = (deploys: { at: number; label: string }[]) =>
      buildTimeChartOption(
        { from: at(0), to: at(24), bucketMs: H, now: at(1000), series: [{ name: 'SLI', points: points(range(0, 23)) }], deploys },
        PALETTE,
        { widthPx: 720, heightPx: 190 },
      ) as any
    const two = day1([
      { at: at(5), label: 'v2.3.1' },
      { at: at(9), label: 'v2.3.2' },
    ])
    expect(shown(two).map((m: any) => m.name)).toEqual(['v2.3.1', 'v2.3.2'])
    for (const m of deployMarks(two)) expect(m.label).toMatchObject({ formatter: '{b}', position: 'end', color: PALETTE.accent, fontSize: 10 })
    expect(shown(day1([{ at: at(12), label: 'v2.3.1' }]))).toHaveLength(1)
  })

  it('measures again at another width or range: a wider chart, or a shorter range, keeps more labels', () => {
    const narrow = shown(buildTimeChartOption(ninetyDays(), PALETTE, { widthPx: 720 })).length
    const wide = shown(buildTimeChartOption(ninetyDays(), PALETTE, { widthPx: 2000 })).length
    expect(wide).toBeGreaterThan(narrow)
    const twelveDays = shown(buildTimeChartOption(ninetyDays(CLUSTER, day(79), day(91)), PALETTE, { widthPx: 720 })).length
    expect(twelveDays).toBe(CLUSTER.length)
  })

  it('puts the plot’s background behind the target’s label, in light and dark, so a deploy line doesn’t run through it', () => {
    const DARK: ChartPalette = { ...PALETTE, surface: '#15181d', text3: '#8a93a1' }
    for (const palette of [PALETTE, DARK]) {
      const option = buildTimeChartOption(ninetyDays(), palette, { widthPx: 720, heightPx: 190 }) as any
      const [target] = option.series[0].markLine.data
      expect(target.name).toBe('Target 99.00%')
      expect(target.label).toMatchObject({ formatter: '{b}', backgroundColor: palette.surface, padding: [1, 2] })
      expect(byId(option, 'target').markLine.data[0].label).toMatchObject({ formatter: '{b}', color: palette.text3, padding: [1, 2] })
    }
  })

  it('in the chart, labels again as its width changes and as its range does', () => {
    const realObserver = window.ResizeObserver
    const observers: ((width: number) => void)[] = []
    window.ResizeObserver = class {
      callback: ResizeObserverCallback
      constructor(callback: ResizeObserverCallback) {
        this.callback = callback
      }
      observe() {
        observers.push(width => this.callback([{ contentRect: { width } } as ResizeObserverEntry], this as unknown as ResizeObserver))
      }
      unobserve() {}
      disconnect() {}
    } as unknown as typeof ResizeObserver
    try {
      const chart = (data: TimeChartData) => (
        <ThemeProvider>
          <TimeChart label="SLI of Checkout availability, last 90 days" {...data} />
        </ThemeProvider>
      )
      const { rerender } = render(chart(ninetyDays()))
      act(() => observers.forEach(o => o(720)))
      const narrow = shown(last(charts.options)).length
      expect(narrow).toBeLessThan(CLUSTER.length)
      act(() => observers.forEach(o => o(2000)))
      expect(shown(last(charts.options)).length).toBeGreaterThan(narrow)
      act(() => observers.forEach(o => o(720)))
      expect(shown(last(charts.options))).toHaveLength(narrow)
      rerender(chart(ninetyDays(CLUSTER, day(79), day(91))))
      expect(shown(last(charts.options))).toHaveLength(CLUSTER.length)
    } finally {
      window.ResizeObserver = realObserver
    }
  })

  it('keeps two labels exactly as far apart as their half widths and 6 px, and one a little nearer', () => {
    // 40 px labels at a pixel a minute: 46 px between their lines is enough, 45.9 isn't
    const apart = (minutes: number) => [0, minutes].map(m => ({ at: T0 + m * MINUTE, widthPx: 40 }))
    expect(clearDeployLabels(apart(46), 1 / MINUTE).size).toBe(2)
    expect([...clearDeployLabels(apart(45.9), 1 / MINUTE)]).toEqual([1])
  })

  it('of deploys at the same time, keeps the label of the one that comes last', () => {
    const list = [0, 0, 0].map(() => ({ at: T0, widthPx: 30 }))
    expect([...clearDeployLabels(list, 1)]).toEqual([2])
  })

  it('measures a label in its own 10 px font: about 0.6 of it a character, with no canvas to measure on', () => {
    expect(labelWidthPx('1.0.0', 10)).toBeCloseTo(30)
    expect(labelWidthPx('0.10.1', 10)).toBeCloseTo(36)
  })

  describe('across the plot', () => {
    // Two 30 px labels ("1.0.0" and "1.0.1") need 36 px between their lines; a range of 1000 minutes
    const pair = (minutes: number): TimeChartData => ({
      from: T0,
      to: T0 + 1000 * MINUTE,
      bucketMs: MINUTE,
      now: T0 + 5000 * MINUTE,
      series: [{ name: 'SLI', points: [[T0, 99.5], [T0 + MINUTE, 99.5]] }],
      deploys: [
        { at: T0 + 100 * MINUTE, label: '1.0.0' },
        { at: T0 + (100 + minutes) * MINUTE, label: '1.0.1' },
      ],
    })
    const kept = (minutes: number, layout: Parameters<typeof buildTimeChartOption>[2]) =>
      shown(buildTimeChartOption(pair(minutes), PALETTE, layout)).map((m: any) => m.name)

    it('as drawn: the chart’s width less the room added before its labels and the room beside the plot', () => {
      // 1100 px less 40 added and 60 beside it: a pixel a minute
      const layout = { widthPx: 1100, padLeftPx: 40, plotInsetPx: 60 }
      expect(kept(36, layout)).toEqual(['1.0.0', '1.0.1'])
      expect(kept(35, layout)).toEqual(['1.0.1'])
    })

    it('before it is drawn: the room beside the plot taken as its margins and about what "99.95%" takes', () => {
      // 1068 px less 4 and 16 of margins and 48 of y axis
      expect(kept(36, { widthPx: 1068 })).toEqual(['1.0.0', '1.0.1'])
      expect(kept(35, { widthPx: 1068 })).toEqual(['1.0.1'])
    })
  })

  describe('the target’s label, near the plot’s top', () => {
    /** The label's box; its words, over the series, go where it goes. */
    const targetLabel = (option: any) => {
      const box = option.series[0].markLine.data.find((m: any) => m.yAxis != null).label
      expect(byId(option, 'target').markLine.data[0].label.position).toBe(box.position)
      return box
    }
    const build = (targetDepthPx: number | undefined, deploys = CLUSTER, labelBelow?: boolean) =>
      buildTimeChartOption({ ...ninetyDays(deploys), target: { value: 99, label: 'Target 99.00%', labelBelow } }, PALETTE, {
        widthPx: 720,
        heightPx: 190,
        targetDepthPx,
      })

    it('goes under its line where, above it, it would reach out of the plot’s top into the latest deploy’s label', () => {
      // 19 px down: 5 px above the line, 1 px of padding each side and the words' 13 px line reach a px out of it
      const option = build(19)
      expect(shown(option).map((m: any) => m.name)).toContain('1.0.0')
      expect(targetLabel(option)).toMatchObject({ position: 'insideEndBottom', backgroundColor: PALETTE.surface })
    })

    it('stays above its line where it has the room, or no deploy’s label is over it, or the chart isn’t drawn yet', () => {
      expect(targetLabel(build(20)).position).toBe('insideEndTop')
      // One deploy, at the plot's left end
      expect(targetLabel(build(4, [{ at: day(5), label: '0.9.2' }])).position).toBe('insideEndTop')
      expect(targetLabel(build(undefined)).position).toBe('insideEndTop')
    })

    it('stays under its line where the page puts it there', () => {
      expect(targetLabel(build(80, CLUSTER, true)).position).toBe('insideEndBottom')
    })

    it('sits above its line at the plot’s right end; where a deploy’s version shown above the plot would touch it, under its line', () => {
      expect(targetLabel(build(80)).position).toBe('insideEndTop')
      expect(targetLabel(build(4)).position).toBe('insideEndBottom')
      // "Target 99.00%" ends 5 px from the plot's right end, 652 px across 90 days: a version 6 px clear of it leaves it
      // above its line, one nearer puts it under
      expect(targetLabel(build(4, [{ at: day(74), label: '1.0.0' }])).position).toBe('insideEndTop')
      expect(targetLabel(build(4, [{ at: day(76), label: '1.0.0' }])).position).toBe('insideEndBottom')
    })

    it('in the chart, goes under its line once the chart is drawn with the target near the top', () => {
      const realObserver = window.ResizeObserver
      const observers: ((width: number) => void)[] = []
      window.ResizeObserver = class {
        callback: ResizeObserverCallback
        constructor(callback: ResizeObserverCallback) {
          this.callback = callback
        }
        observe() {
          observers.push(width => this.callback([{ contentRect: { width } } as ResizeObserverEntry], this as unknown as ResizeObserver))
        }
        unobserve() {}
        disconnect() {}
      } as unknown as typeof ResizeObserver
      // The stand-in's plot starts 12 px down: the target 8 px under that
      charts.yOf = v => (v === 99 ? 20 : 100)
      try {
        render(
          <ThemeProvider>
            <TimeChart label="SLI of Checkout availability, last 90 days" {...ninetyDays()} />
          </ThemeProvider>,
        )
        act(() => observers.forEach(o => o(560)))
        expect(targetLabel(last(charts.options)).position).toBe('insideEndBottom')
        // Further down the plot, back above it
        charts.yOf = v => (v === 99 ? 60 : 100)
        act(() => observers.forEach(o => o(720)))
        expect(targetLabel(last(charts.options)).position).toBe('insideEndTop')
      } finally {
        window.ResizeObserver = realObserver
        charts.yOf = null
      }
    })
  })

  describe('a line’s end figure beside the target’s line', () => {
    // The Error budget chart, 600 px by 190: its plot about 532 px across and 152 px down, 0 to 100% left, "At risk at
    // 20% or less" on its line, the budget's figure at the line's end. A per cent of budget is 1.52 px down the plot
    const budget = (
      left: number,
      layout: Parameters<typeof buildTimeChartOption>[2] = { widthPx: 600, heightPx: 190 },
      { target = 0.2, days = 30 }: { target?: number; days?: number } = {},
    ): any =>
      buildTimeChartOption(
        {
          readings: true,
          from: day(0),
          to: day(29),
          bucketMs: DAY,
          now: day(1000),
          series: [
            {
              name: 'Budget left',
              points: Array.from({ length: days }, (_, i): ChartPoint => [day(i), i < Math.min(26, days - 1) ? 0.6 : left]),
              endLabel: `${(left * 100).toFixed(1)}%`,
            },
          ],
          target: { value: target, label: `At risk at ${Math.round(target * 100)}% or less` },
          yMin: 0,
          yMax: 1,
          yInterval: 0.25,
        },
        PALETTE,
        layout,
      )
    const figure = (option: any) => option.series[0].endLabel
    const ABOVE = { align: 'right', verticalAlign: 'bottom', distance: 8, offset: [0, -4] }
    const UNDER = { align: 'right', verticalAlign: 'top', distance: 8, offset: [0, 4] }
    /** The label's box; its words go where it goes. */
    const targetLabel = (option: any) => {
      const box = option.series[0].markLine.data.find((m: any) => m.yAxis != null).label
      const words = byId(option, 'target').markLine.data[0].label
      expect(words.position).toBe(box.position)
      expect(words.distance).toEqual(box.distance)
      return box
    }

    it('draws the end figure right-aligned 8 px past the line’s last point, 4 px above it, with no halo', () => {
      expect(figure(budget(0.6))).toMatchObject({ ...ABOVE, fontSize: 11, fontWeight: 600 })
      expect(figure(budget(0.6)).textBorderWidth).toBeUndefined()
    })

    it('stays above the line’s end where the target’s line is clear of its words', () => {
      // Above the line; just under it, the line under the words' 4 px; well under it; and the line just over their 17 px
      for (const left of [0.6, 0.21, 0.2, 0.19, 0.186, 0.175, 0.087, 0.05]) {
        expect(figure(budget(left)), String(left)).toMatchObject(ABOVE)
        expect(figure(budget(left)).textBorderWidth, String(left)).toBeUndefined()
      }
    })

    it('goes under the line’s end where the target’s line, above the end, would run through its words', () => {
      // At 13% the line is 11 px above the end, across the words' 4 to 17 px above it; at 17.3% 4.1 px
      for (const left of [0.173, 0.15, 0.13, 0.12]) {
        expect(figure(budget(left)), String(left)).toMatchObject(UNDER)
        expect(figure(budget(left)).textBorderWidth, String(left)).toBeUndefined()
      }
      // On a 25% line, the same 4 to 17 px
      expect(figure(budget(0.18, undefined, { target: 0.25 }))).toMatchObject(UNDER)
      expect(figure(budget(0.23, undefined, { target: 0.25 }))).toMatchObject(ABOVE)
    })

    it('stays above with the target’s words’ halo where there’s no room under the end inside the plot', () => {
      // At 11% the end is 16.7 px above the plot's bottom: the words under it need 17
      for (const left of [0.11, 0.1, 0.09]) {
        expect(figure(budget(left)), String(left)).toMatchObject({ ...ABOVE, textBorderColor: PALETTE.surface, textBorderWidth: 5 })
      }
    })

    it('the target’s words keep their place at their line’s start, above it, wherever the figure goes', () => {
      for (const left of [0.21, 0.186, 0.13, 0.1]) {
        expect(targetLabel(budget(left)), String(left)).toMatchObject({ position: 'insideStartTop', distance: [5, 5] })
      }
    })

    it('stays above where the chart’s height isn’t known yet, or the y axis has no set ends to measure by', () => {
      expect(figure(budget(0.13, { widthPx: 600 }))).toMatchObject(ABOVE)
      const free = buildTimeChartOption(
        {
          readings: true,
          from: day(0),
          to: day(29),
          bucketMs: DAY,
          now: day(1000),
          series: [{ name: 'Budget left', points: Array.from({ length: 30 }, (_, i): ChartPoint => [day(i), 0.13]), endLabel: '13.0%' }],
          target: { value: 0.2, label: 'At risk at 20% or less' },
        },
        PALETTE,
        { widthPx: 600, heightPx: 190 },
      )
      expect(figure(free)).toMatchObject(ABOVE)
    })

    describe('a figure near the target’s words', () => {
      // A line that ends 2 days in, its figure ending 8 px past that: 2 / 29 of 532 px, 44.7 px from the plot's left end
      const early = (left: number, target = 0.2) => budget(left, undefined, { target, days: 3 })

      it('the target’s words go to the other side of their line where the figure would meet them', () => {
        // "21.0%", above its end 1.5 px above the line, reaches down past the words' 5 px above it
        expect(targetLabel(early(0.21))).toMatchObject({ position: 'insideStartBottom', distance: [5, 5] })
        expect(targetLabel(early(0.6))).toMatchObject({ position: 'insideStartTop', distance: [5, 5] })
      })

      it('where the figure stays above with its halo across the line, they keep their side and move along it, clear of the figure', () => {
        // "10.0%", 10.6 px under a 17% line, has no room under its end: it reaches both sides of the line
        const option = early(0.1, 0.17)
        expect(figure(option)).toMatchObject({ ...ABOVE, textBorderWidth: 5 })
        const label = targetLabel(option)
        expect(label.position).toBe('insideStartTop')
        // Starts 2 px clear of where the figure ends
        expect(label.distance[0]).toBeCloseTo((2 / 29) * 532 + 8 + 2, 5)
        expect(label.distance[1]).toBe(5)
      })
    })
  })

  describe('the target’s words beside the plotted line', () => {
    /** The label's box; its words, haloed, go where it goes. */
    const targetLabel = (option: any) => {
      const box = option.series[0].markLine.data.find((m: any) => m.yAxis != null).label
      const words = byId(option, 'target').markLine.data[0].label
      expect(words).toMatchObject({ position: box.position, distance: box.distance, textBorderWidth: 5 })
      return box
    }
    // The Error budget chart, 600 px by 190: about 1.52 px down the plot a per cent of budget, the words 6 to 19 px from
    // "At risk at 20% or less" on its line, at its start, as the budget's figure is at the line's end
    const budget = (first: number, left = 0.13, layout: Parameters<typeof buildTimeChartOption>[2] = { widthPx: 600, heightPx: 190 }): any =>
      buildTimeChartOption(
        {
          readings: true,
          from: day(0),
          to: day(29),
          bucketMs: DAY,
          now: day(1000),
          series: [
            {
              name: 'Budget left',
              points: Array.from({ length: 30 }, (_, i): ChartPoint => [day(i), i < 26 ? first : left]),
              endLabel: `${(left * 100).toFixed(1)}%`,
            },
          ],
          target: { value: 0.2, label: 'At risk at 20% or less' },
          yMin: 0,
          yMax: 1,
          yInterval: 0.25,
        },
        PALETTE,
        layout,
      )
    // An SLI chart, 720 px by 190, 99 to 100%: about 1.52 px down the plot a hundredth of a per cent, the words at the
    // plot's right end
    const sli = (
      values: (i: number) => number,
      { target = 99.9, labelBelow, deploys = [], layout = { widthPx: 720, heightPx: 190 }, days = range(0, 90) }: {
        target?: number
        labelBelow?: boolean
        deploys?: { at: number; label: string }[]
        layout?: Parameters<typeof buildTimeChartOption>[2]
        days?: number[]
      } = {},
    ): any =>
      buildTimeChartOption(
        {
          from: day(0),
          to: day(90),
          bucketMs: DAY,
          now: day(1000),
          series: [{ name: 'SLI', points: days.map((i): ChartPoint => [day(i), values(i)]) }],
          target: { value: target, label: `Target ${target.toFixed(2)}%`, labelBelow },
          deploys,
          yMin: 99,
          yMax: 100,
        },
        PALETTE,
        layout,
      )

    it('go under their line at its start where the budget line, above it there, would run through them', () => {
      // At 30% the line starts 15 px above "At risk at 20% or less", across its words; at 25%, 7.6 px
      for (const first of [0.3, 0.25, 0.32]) {
        expect(targetLabel(budget(first)), String(first)).toMatchObject({ position: 'insideStartBottom', distance: [5, 5] })
      }
    })

    it('stay above their line where the budget line is clear of them there, wherever it ends', () => {
      // Well above them, just over the line under them, and under the line, across where they'd be beneath it
      for (const first of [0.6, 0.34, 0.21, 0.15, 0.1]) {
        for (const left of [0.21, 0.13, 0.104]) {
          expect(targetLabel(budget(first, left)), `${first} to ${left}`).toMatchObject({ position: 'insideStartTop', distance: [5, 5] })
        }
      }
    })

    it('on an SLI chart, go to the other side of their line where the series runs through them at the plot’s right end', () => {
      // 99.95% is 7.6 px above a 99.9% line, 99.85% as far under it
      expect(targetLabel(sli(() => 99.95)).position).toBe('insideEndBottom')
      expect(targetLabel(sli(() => 99.85)).position).toBe('insideEndTop')
      expect(targetLabel(sli(() => 99.5)).position).toBe('insideEndTop')
      // Under the line, where the page puts them there
      expect(targetLabel(sli(() => 99.85, { labelBelow: true })).position).toBe('insideEndTop')
      expect(targetLabel(sli(() => 99.95, { labelBelow: true })).position).toBe('insideEndBottom')
    })

    it('go to the other side only where the series runs through them, not where it runs beside them', () => {
      // "Target 99.90%" is about 88 px of the plot's 652, the last 12 days: a series over the line from day 70, rising
      // to it before them, or only up to day 69
      expect(targetLabel(sli(i => (i >= 70 ? 99.95 : 99.5))).position).toBe('insideEndBottom')
      expect(targetLabel(sli(i => (i < 70 ? 99.95 : 99.5))).position).toBe('insideEndTop')
    })

    it('keep their side, haloed, where the series runs through both sides of their line', () => {
      // Up and down across the line every day
      expect(targetLabel(sli(i => (i % 2 ? 99.95 : 99.85))).position).toBe('insideEndTop')
      expect(targetLabel(sli(i => (i % 2 ? 99.95 : 99.85), { labelBelow: true })).position).toBe('insideEndBottom')
      // Rising across the line under them, from day 84 to day 85
      expect(targetLabel(sli(i => (i >= 85 ? 99.95 : 99.5))).position).toBe('insideEndTop')
    })

    it('keep clear of other words first: where a deploy’s version takes one side and the series the other, they take the version’s other side, haloed', () => {
      // 99.97% is 4.6 px under the plot's top: above it, the words reach into "1.0.0" over the plot. The series 10.6 px
      // under the line runs through the words there
      const deploys = [{ at: day(89), label: '1.0.0' }]
      const layout = { widthPx: 720, heightPx: 190, targetDepthPx: 4.6 }
      expect(targetLabel(sli(() => 99.9, { target: 99.97, deploys, layout })).position).toBe('insideEndBottom')
      // With no version over them, above, clear of the series
      expect(targetLabel(sli(() => 99.9, { target: 99.97, layout: { widthPx: 720, heightPx: 190 } })).position).toBe('insideEndTop')
    })

    it('go to the other side of their line where a gap’s "No data" would meet them', () => {
      // No points from day 71 to day 84: the gap’s words in the plot’s middle, 76 px down, 7.6 px above a 99.45% line
      // and across the last 12 days
      const days = [...range(0, 70), ...range(85, 90)]
      expect(targetLabel(sli(() => 99.2, { target: 99.45, days })).position).toBe('insideEndBottom')
      expect(targetLabel(sli(() => 99.2, { target: 99.45 })).position).toBe('insideEndTop')
      // 7.6 px under a 99.55% line, they stay above it
      expect(targetLabel(sli(() => 99.2, { target: 99.55, days })).position).toBe('insideEndTop')
    })

    it('stay where they are before the chart’s width or height is known, or the y axis has no set ends to measure by', () => {
      expect(targetLabel(sli(() => 99.95, { layout: { heightPx: 190 } })).position).toBe('insideEndTop')
      expect(targetLabel(sli(() => 99.95, { layout: { widthPx: 720 } })).position).toBe('insideEndTop')
      expect(targetLabel(budget(0.3, 0.13, { widthPx: 600 })).position).toBe('insideStartTop')
      const free = buildTimeChartOption(
        {
          from: day(0),
          to: day(90),
          bucketMs: DAY,
          now: day(1000),
          series: [{ name: 'SLI', points: Array.from({ length: 90 }, (_, i): ChartPoint => [day(i), 99.95]) }],
          target: { value: 99.9, label: 'Target 99.90%' },
        },
        PALETTE,
        { widthPx: 720, heightPx: 190 },
      )
      expect(targetLabel(free).position).toBe('insideEndTop')
    })
  })

  it('keeps the same labels on charts lined up with others, measured from the plot each draws, whatever its own y axis takes', () => {
    const realObserver = window.ResizeObserver
    const observers: ((width: number) => void)[] = []
    window.ResizeObserver = class {
      callback: ResizeObserverCallback
      constructor(callback: ResizeObserverCallback) {
        this.callback = callback
      }
      observe() {
        observers.push(width => this.callback([{ contentRect: { width } } as ResizeObserverEntry], this as unknown as ResizeObserver))
      }
      unobserve() {}
      disconnect() {}
    } as unknown as typeof ResizeObserver
    // 50 px of y labels on the percentage's axis, 20 on the count's; both plots end at 520 on the 560 px chart
    const LABELS: Record<number, number> = { 1: 50, 500: 20 }
    charts.plotOf = (option: any) => ({ left: option.grid.left + (LABELS[option.yAxis.max] ?? 0), right: 520, top: 12, bottom: 160 })
    // Two 30 px labels over 2 hours, on the 466 px plots both draw
    const apart = (minutes: number) => [
      { at: FROM + 30 * MIN, label: '1.0.0' },
      { at: FROM + (30 + minutes) * MIN, label: '1.0.1' },
    ]
    let deploys = apart(0)
    const one = (name: string, yMax: number) => (
      <TimeChart key={name} label={name} series={[{ name, points: errorPoints() }]} from={FROM} to={TO} bucketMs={Q} now={TO} height={190} yMax={yMax} deploys={deploys} />
    )
    const lastOf = (yMax: number): any => [...charts.options].reverse().find((o: any) => o.yAxis.max === yMax)
    const page = () => (
      <ThemeProvider>
        <AlignedTimeCharts>
          {one('SLI', 1)}
          {one('Errors', 500)}
        </AlignedTimeCharts>
      </ThemeProvider>
    )
    try {
      // 9.1 minutes apart is 35.3 px, too close; 9.5 is 36.9 px, enough
      deploys = apart(9.1)
      const { rerender } = render(page())
      act(() => observers.forEach(o => o(560)))
      expect(lastOf(500).grid.left).toBe(4 + 30)
      expect(shown(lastOf(1)).map((m: any) => m.name)).toEqual(['1.0.1'])
      expect(shown(lastOf(500)).map((m: any) => m.name)).toEqual(['1.0.1'])
      deploys = apart(9.5)
      rerender(page())
      expect(shown(lastOf(1)).map((m: any) => m.name)).toEqual(['1.0.0', '1.0.1'])
      expect(shown(lastOf(500)).map((m: any) => m.name)).toEqual(['1.0.0', '1.0.1'])
    } finally {
      window.ResizeObserver = realObserver
      charts.plotOf = null
    }
  })
})

describe('a deploy in the tooltip', () => {
  const DAY = 24 * H
  const MINUTE = 60_000
  const day = (d: number) => T0 + d * DAY
  const ninetyDays = (deploys: { at: number; label: string }[], layout: Parameters<typeof buildTimeChartOption>[2] = {}): any =>
    buildTimeChartOption(
      {
        from: day(0),
        to: day(90),
        bucketMs: DAY,
        now: day(1000),
        series: [{ name: 'SLI', points: Array.from({ length: 90 }, (_, i): ChartPoint => [day(i), 99.5]) }],
        deploys,
      },
      PALETTE,
      layout,
    )
  /** The tooltip on the point at `t`, as ECharts hands it over; with no value, a point with no data. */
  const tipOn = (option: any, t: number, value: number | null = 99.5): string =>
    option.tooltip.formatter([{ seriesId: value == null ? 'gaps' : 's0', seriesName: 'SLI', value: [t, value], color: PALETTE.accent, axisValue: t }])
  /** The tooltip's deploy rows, as they read. */
  const rows = (html: string): string[] =>
    [...new DOMParser().parseFromString(html, 'text/html').querySelectorAll('div')]
      .map(d => d.textContent ?? '')
      .filter(text => text.startsWith('Deploy '))
  const names = (html: string) => rows(html).map(r => r.split(' · ')[0])
  const row = (version: string, t: number) => `Deploy ${version} · ${dayjs(t).format('D MMM HH:mm')}`

  it('lists a deploy under the point nearest its time, within half a bucket before or after the point', () => {
    const option = ninetyDays([
      // In the bucket before the point it's nearest
      { at: day(80.7), label: '0.9.2' },
      // Early in its own bucket
      { at: day(83.2), label: '0.9.3' },
      // Half a bucket from two points: under both
      { at: day(85.5), label: '0.10.0' },
    ])
    const under = (d: number) => names(tipOn(option, day(d)))
    expect(under(80)).toEqual([])
    expect(under(81)).toEqual(['Deploy 0.9.2'])
    expect(under(82)).toEqual([])
    expect(under(83)).toEqual(['Deploy 0.9.3'])
    expect(under(84)).toEqual([])
    expect(under(85)).toEqual(['Deploy 0.10.0'])
    expect(under(86)).toEqual(['Deploy 0.10.0'])
  })

  it('reads each row "Deploy {version} · {D MMM HH:mm}", at the deploy’s own time, in local time', () => {
    const at = day(80.7) + 13 * MINUTE
    const html = tipOn(ninetyDays([{ at, label: '0.9.2' }]), day(81))
    expect(rows(html)).toEqual([row('0.9.2', at)])
    expect(rows(html)[0]).toMatch(/^Deploy 0\.9\.2 · \d{1,2} [A-Z][a-z]{2} \d\d:\d\d$/)
  })

  it('shows the rows on a point with no data too', () => {
    const at = day(80.7)
    const html = tipOn(ninetyDays([{ at, label: '0.9.2' }]), day(81), null)
    expect(html).toContain('No data')
    expect(rows(html)).toEqual([row('0.9.2', at)])
  })

  it('escapes a deploy’s version', () => {
    const html = tipOn(ninetyDays([{ at: day(81), label: '<b>1.0</b>' }]), day(81))
    expect(rows(html)).toEqual([row('<b>1.0</b>', day(81))])
    expect(html).not.toContain('<b>')
  })

  it('takes in the pixel a deploy’s line is drawn on, either side of the half bucket', () => {
    // 900 px across 90 days: 10 px a day, so a pixel is 2.4 hours
    const layout = { widthPx: 960, plotInsetPx: 60 }
    const pixel = (90 * DAY) / 900
    const option = ninetyDays(
      [
        { at: day(80.5) + 0.9 * pixel, label: 'in' },
        { at: day(80.5) + 1.1 * pixel, label: 'out' },
      ],
      layout,
    )
    expect(names(tipOn(option, day(80)))).toEqual(['Deploy in'])
    expect(names(tipOn(option, day(81)))).toEqual(['Deploy in', 'Deploy out'])
  })

  it('where points are closer than a pixel, lists a deploy under every point the pointer can snap to on its line', () => {
    // 540 px across 30 days of hours: a pixel is 1 h 20 min
    const at = T0 + 15 * DAY + 0.3 * H
    const option: any = buildTimeChartOption(
      {
        from: T0,
        to: T0 + 30 * DAY,
        bucketMs: H,
        now: T0 + 1000 * DAY,
        series: [{ name: 'SLI', points: Array.from({ length: 30 * 24 }, (_, i): ChartPoint => [T0 + i * H, 99.5]) }],
        deploys: [{ at, label: 'dense' }],
      },
      PALETTE,
      { widthPx: 600, plotInsetPx: 60 },
    )
    const under = (h: number) => names(tipOn(option, T0 + 15 * DAY + h * H))
    expect([-2, -1, 0, 1, 2, 3].map(under)).toEqual([[], ['Deploy dense'], ['Deploy dense'], ['Deploy dense'], ['Deploy dense'], []])
  })

  describe('on a chart whose tooltip is on the bucket under the pointer', () => {
    const layout = { widthPx: 960, plotInsetPx: 60, tipByBucket: true }
    const pixel = (90 * DAY) / 900

    it('lists the deploys in that bucket, and those whose line is within a pixel of its edges', () => {
      const option = ninetyDays(
        [
          { at: day(79.6), label: 'before' },
          { at: day(80) - 0.9 * pixel, label: 'at its start' },
          { at: day(80.7), label: 'late in it' },
          { at: day(81) + 0.9 * pixel, label: 'at its end' },
          { at: day(81.4), label: 'after' },
        ],
        layout,
      )
      expect(names(tipOn(option, day(80)))).toEqual(['Deploy at its start', 'Deploy late in it', 'Deploy at its end'])
      expect(names(tipOn(option, day(80), null))).toEqual(['Deploy at its start', 'Deploy late in it', 'Deploy at its end'])
    })
  })

  // What ECharts does with a pointer on a deploy's line: a chart that snaps its tooltip to the nearest point puts it on
  // the point nearest the pointer; the Errors chart, which a reader picks buckets on, on the bucket under the pointer.
  // The pointer is anywhere on the 1 px line, drawn on the pixel grid: up to a pixel either side of the deploy's time
  // Early and late in the UTC day: late in it, a deploy hours after today's point, at midnight, is still nearest that point
  describe.each([
    ['02:36', Date.UTC(2026, 11, 13, 2, 36)],
    ['23:00', Date.UTC(2026, 11, 13, 23, 0)],
  ])('hovering each deploy’s line names its version, at %s UTC', (_, NOW) => {
    const edge = (daysAgo: number) => Math.floor(NOW / DAY) * DAY - daysAgo * DAY
    // Six deploys in ten days, one at a bucket's edge and two a minute either side of one
    const SIX = [
      { at: NOW - 9.5 * DAY, label: '0.9.2' },
      { at: edge(8) - MINUTE, label: '0.9.3' },
      { at: edge(6), label: '0.10.0' },
      { at: edge(4) + MINUTE, label: '0.9.3' },
      { at: NOW - 0.9 * DAY, label: '0.10.1' },
      { at: NOW - 0.25 * DAY, label: '1.0.0' },
    ]
    // As the SLO page draws them: the series' range on the step's grid, a point at every bucket
    const page = (days: number, bucketMs: number) => {
      const from = Math.floor((NOW - days * DAY) / bucketMs) * bucketMs
      const at: number[] = []
      for (let t = from; t < NOW; t += bucketMs) at.push(t)
      return { from, to: NOW, bucketMs, now: NOW, deploys: SIX, at }
    }
    const CHARTS = [
      { name: 'SLI', tipByBucket: false, extra: { target: { value: 0.99, label: 'Target 99.00%' }, yMin: 0.98, yMax: 1 } },
      { name: 'Burn rate', tipByBucket: false, extra: { lines: [{ value: 1, label: '1×' }], yMin: 0 } },
      { name: 'Errors', tipByBucket: true, extra: { yMin: 0, yWhole: true } },
    ]
    for (const [range, days, bucketMs, count] of [
      ['90-day', 90, DAY, 6],
      ['24-hour', 1, 15 * MINUTE, 2],
    ] as const) {
      for (const chart of CHARTS) {
        it(`on the ${range} ${chart.name} chart (${count} of ${count})${days > 1 ? ', a deploy at a bucket’s edge included' : ''}`, () => {
          const p = page(days, bucketMs)
          const widthPx = 600
          const plotPx = 540
          const option = buildTimeChartOption(
            { ...chart.extra, from: p.from, to: p.to, bucketMs, now: p.now, deploys: p.deploys, series: [{ name: chart.name, points: p.at.map((t): ChartPoint => [t, 0.995]) }] },
            PALETTE,
            { widthPx, plotInsetPx: widthPx - plotPx, tipByBucket: chart.tipByBucket },
          ) as any
          const buckets = chartBuckets({ series: [], from: p.from, to: p.to, bucketMs })
          const msPerPx = (p.to - p.from) / plotPx
          const inRange = SIX.filter(d => d.at >= p.from && d.at <= p.to)
          expect(inRange).toHaveLength(count)
          for (const d of inRange) {
            for (const px of [-1, -0.5, 0, 0.5, 1]) {
              const pointer = d.at + px * msPerPx
              const snapped = chart.tipByBucket
                ? (buckets[bucketUnder(buckets, pointer)] as { at: number }).at
                : p.at.reduce((a, b) => (Math.abs(b - pointer) < Math.abs(a - pointer) ? b : a))
              expect(rows(tipOn(option, snapped, 0.995)), `${d.label} at ${px} px`).toContain(row(d.label, d.at))
            }
          }
        })
      }
    }
  })
})

// From bottom to top: the target's line and the deploys' lines; the target label's box; the series; the label's words,
// with a halo in the plot's background colour. A series crossing the label is then hidden only under the letters
describe('the target’s label over the series', () => {
  const DARK: ChartPalette = { ...PALETTE, surface: '#15181d', text3: '#8a93a1' }
  const data = (target: TimeChartData['target'] | null = { value: 99, label: 'Target 99.00%' }): TimeChartData => ({
    from: at(0),
    to: at(24),
    bucketMs: H,
    now: at(1000),
    series: [{ name: 'SLI', points: [...points(range(0, 10), 99.5), ...points([14]), ...points(range(18, 23), 99.2)] }],
    target: target ?? undefined,
    lines: [{ value: 99.8, label: 'At 99.8' }],
    deploys: [{ at: at(20), label: '1.0.0' }],
  })
  const of = (option: any) => {
    const series = option.series as any[]
    const words = series.filter(s => s.id === 'target')
    const drawn = series.filter(s => s.id !== 'target' && s.id !== 'gaps')
    return { anchor: series[0], words, drawn }
  }

  it('draws the target’s line and the deploys’ lines under the series, on one layer', () => {
    const option = buildTimeChartOption(data(), PALETTE, { widthPx: 720, heightPx: 190 }) as any
    const { anchor, drawn } = of(option)
    const lines = anchor.markLine.data as any[]
    expect(lines.find(m => m.yAxis === 99)).toMatchObject({ lineStyle: { color: PALETTE.text3, type: 'dashed', width: 1 } })
    expect(lines.filter(m => m.xAxis != null)).toHaveLength(1)
    // Every series' line and dot over the marks' layer, none of it on another zlevel
    expect(drawn.map(s => s.type).sort()).toEqual(['line', 'scatter'])
    for (const s of drawn) {
      expect(s.z).toBeGreaterThan(anchor.markLine.z)
      expect(s.zlevel).toBeUndefined()
    }
    expect(anchor.markLine.zlevel).toBeUndefined()
    // Over the hatch, ECharts' markArea at 1
    expect(anchor.markLine.z).toBeGreaterThan(1)
  })

  it('draws the label’s box with the lines, under the series, in the plot’s background colour, light and dark', () => {
    for (const palette of [PALETTE, DARK]) {
      const { anchor } = of(buildTimeChartOption(data(), palette, { widthPx: 720, heightPx: 190 }))
      const box = (anchor.markLine.data as any[]).find(m => m.yAxis === 99)
      expect(box.name).toBe('Target 99.00%')
      expect(box.label).toMatchObject({ formatter: '{b}', backgroundColor: palette.surface, padding: [1, 2], color: 'transparent' })
    }
  })

  it('draws the label’s words over the series, with a 2 to 3 px halo in the plot’s background colour, light and dark', () => {
    for (const palette of [PALETTE, DARK]) {
      const option = buildTimeChartOption(data(), palette, { widthPx: 720, heightPx: 190 }) as any
      const { words, drawn } = of(option)
      expect(words).toHaveLength(1)
      const [carrier] = words
      // On no point of its own: only the words
      expect(carrier).toMatchObject({ type: 'line', data: [], silent: true })
      expect(carrier.zlevel).toBeUndefined()
      expect(carrier.markLine.zlevel).toBeUndefined()
      for (const s of drawn) expect(carrier.markLine.z).toBeGreaterThan(s.z)
      expect(carrier.markLine.data).toHaveLength(1)
      const [mark] = carrier.markLine.data
      expect(mark).toMatchObject({ yAxis: 99, name: 'Target 99.00%', lineStyle: { opacity: 0 } })
      expect(mark.label).toMatchObject({ formatter: '{b}', color: palette.text3, textBorderColor: palette.surface })
      expect(mark.label.backgroundColor).toBeUndefined()
      // Stroked under the letters: half of it shows outside them
      expect(mark.label.textBorderWidth / 2).toBeGreaterThanOrEqual(2)
      expect(mark.label.textBorderWidth / 2).toBeLessThanOrEqual(3)
    }
  })

  it('puts the words exactly on their box: the same place, size and padding', () => {
    for (const target of [{ value: 99, label: 'Target 99.00%' }, { value: 99, label: 'Target 99.00%', labelBelow: true }]) {
      const option = buildTimeChartOption(data(target), PALETTE, { widthPx: 720, heightPx: 190 }) as any
      const { anchor, words } = of(option)
      const box = (anchor.markLine.data as any[]).find(m => m.yAxis === 99).label
      const text = words[0].markLine.data[0].label
      for (const key of ['position', 'distance', 'fontSize', 'padding', 'formatter']) expect(text[key], key).toEqual(box[key])
    }
  })

  it('leaves the other lines’ labels and the deploys’ versions where they were', () => {
    const { anchor } = of(buildTimeChartOption(data(), PALETTE, { widthPx: 720, heightPx: 190 }))
    const lines = anchor.markLine.data as any[]
    expect(lines.find(m => m.yAxis === 99.8).label).toMatchObject({ formatter: '{b}', color: PALETTE.text3 })
    expect(lines.find(m => m.xAxis != null).label).toMatchObject({ formatter: '{b}', color: PALETTE.accent })
  })

  it('draws no words of a target without one', () => {
    expect(of(buildTimeChartOption(data(null), PALETTE, { widthPx: 720, heightPx: 190 })).words).toEqual([])
  })
})

// ---------------------------------------------------------------------------
// Picking a bucket or a range
// ---------------------------------------------------------------------------

// Local times, so the words read the same in any time zone
const local = (h: number, m = 0) => new Date(2026, 10, 12, h, m).getTime()
const MIN = 60_000
const Q = 15 * MIN
const FROM = local(14)
const TO = local(16)
// 15-minute buckets from 14:00: 8 of them, 60 px each on the stand-in's 480 px plot
const ERRORS = [5, 118, 402, 377, 41, 3, 2, 4]
const errorPoints = (values: (number | null)[] = ERRORS): ChartPoint[] => values.map((v, i) => [FROM + i * Q, v])
/** What the page says of a pick, as the SLO page's Errors chart does: the errors in it, "No data" where it has none. */
const errorsIn =
  (values: (number | null)[] = ERRORS) =>
  (from: Date, to: Date): string => {
    const inside = values.filter((v, i) => v != null && FROM + i * Q >= from.getTime() && FROM + i * Q < to.getTime()) as number[]
    return inside.length ? `${inside.reduce((n, v) => n + v, 0)} errors` : 'No data'
  }
const xAt = (t: number, to = TO) => 40 + ((t - FROM) / (to - FROM)) * 480
const Y = 80
const KEYS = 'Arrow keys move between buckets, Shift and an arrow picks a range, Enter shows details'

// jsdom has no PointerEvent: a mouse event that carries a pointer's type and id
class TestPointerEvent extends MouseEvent {
  readonly pointerId: number
  readonly pointerType: string
  constructor(type: string, init: PointerEventInit = {}) {
    super(type, init)
    this.pointerId = init.pointerId ?? 1
    this.pointerType = init.pointerType ?? 'mouse'
  }
}

describe('picking a bucket or a range', () => {
  const realPointerEvent = window.PointerEvent
  beforeAll(() => {
    window.PointerEvent = TestPointerEvent as unknown as typeof PointerEvent
  })
  afterAll(() => {
    window.PointerEvent = realPointerEvent
  })
  afterEach(() => {
    cleanup()
    charts.options = []
    charts.actions = []
    charts.finished = []
  })

  function renderChart(props: Partial<TimeChartProps> = {}) {
    const onSelect = vi.fn()
    const utils = render(
      <ThemeProvider>
        <TimeChart
          label="Errors of POST /payments availability, last 2 hours"
          series={[{ name: 'Errors', points: errorPoints(), tone: 'text-3' }]}
          from={FROM}
          to={TO}
          bucketMs={Q}
          now={TO}
          height={190}
          onSelect={onSelect}
          describeSelection={errorsIn()}
          {...props}
        />
      </ThemeProvider>,
    )
    const chart = screen.queryByRole('application') ?? screen.getByRole('img')
    const live = () => utils.container.querySelector('[aria-live="polite"]')
    const band = (part: 'fill' | 'strip' | 'label') => utils.container.querySelector<HTMLElement>(`[data-band="${part}"]`)
    return { ...utils, onSelect, chart, live, band }
  }

  const picked = (fn: ReturnType<typeof vi.fn>) => fn.mock.calls.map(([a, b]) => [(a as Date).getTime(), (b as Date).getTime()])
  const mouse = (t: number, init: Partial<PointerEventInit> = {}, to = TO) => ({
    clientX: xAt(t, to),
    clientY: Y,
    button: 0,
    pointerType: 'mouse',
    ...init,
  })
  const click = (el: HTMLElement, t: number, init: Partial<PointerEventInit> = {}, to = TO) => {
    fireEvent.pointerDown(el, mouse(t, init, to))
    fireEvent.pointerUp(window, mouse(t, init, to))
  }
  const tap = (el: HTMLElement, t: number, end = t) => {
    fireEvent.pointerDown(el, mouse(t, { pointerType: 'touch' }))
    fireEvent.pointerUp(window, mouse(end, { pointerType: 'touch' }))
  }
  const press = (el: HTMLElement, key: string, shiftKey = false) => fireEvent.keyDown(el, { key, shiftKey })

  it('is one tab stop, named by its label and how its keys work, with a pointer that says it picks', () => {
    const { chart } = renderChart()
    expect(chart).toHaveAttribute('role', 'application')
    expect(chart).toHaveAccessibleName(`Errors of POST /payments availability, last 2 hours. ${KEYS}`)
    expect(chart).toHaveAttribute('tabindex', '0')
    // Over ECharts' own inline cursor too
    expect(chart).toHaveClass('cursor-pointer', '[&_div]:!cursor-pointer')
  })

  it('stays a picture without onSelect: no tab stop, no live region, no band', () => {
    const { chart, live, band } = renderChart({ onSelect: undefined })
    expect(chart).toHaveAttribute('role', 'img')
    expect(chart).toHaveAccessibleName('Errors of POST /payments availability, last 2 hours')
    expect(chart).not.toHaveAttribute('tabindex')
    expect(chart).not.toHaveClass('cursor-pointer')
    expect(live()).toBeNull()
    expect(band('fill')).toBeNull()
  })

  // A chart nobody picks on, whose card hands focus to it after Try again or its placeholder, takes
  // focus from a script: tabIndex -1, never a Tab stop, its own name, the ring the chart a reader picks on has, shown
  // only as a script's focus asks. With no data in its range, its figure does the same, and is no panel's to go back to
  it('takesFocus without onSelect: takes focus from a script, outside the Tab order, with its own name and the chart’s ring', () => {
    const { chart, live, rerender } = renderChart({ onSelect: undefined, describeSelection: undefined, takesFocus: true })
    expect(chart).toHaveAttribute('role', 'img')
    expect(chart).toHaveAccessibleName('Errors of POST /payments availability, last 2 hours')
    expect(chart).toHaveAttribute('tabindex', '-1')
    expect(chart).toHaveClass('rounded-token-sm', 'focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:outline-offset-2', 'focus-visible:outline-accent')
    expect(chart).not.toHaveClass('cursor-pointer')
    expect(live()).toBeNull()
    act(() => chart.focus())
    expect(chart).toHaveFocus()
    // With no data in its range
    rerender(
      <ThemeProvider>
        <TimeChart label="Errors" series={[{ name: 'Errors', points: [] }]} from={FROM} to={TO} bucketMs={Q} takesFocus />
      </ThemeProvider>,
    )
    const empty = screen.getByRole('img', { name: 'Errors: no data in this range' })
    expect(empty).toHaveAttribute('tabindex', '-1')
    expect(empty).not.toHaveAttribute('data-empty-range')
    expect(empty).toHaveClass('focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:outline-offset-2', 'focus-visible:outline-accent')
  })

  // Forced colours draw a transparent outline in the system's own colour: with focus and no ring, as after a click,
  // Tailwind's focus:outline-none is what shows where focus is there
  it('has focus:outline-none’s outline for forced colours wherever it takes focus: picked on, not picked on, and with no data', () => {
    const { chart, rerender } = renderChart({})
    expect(chart).toHaveClass('focus:outline-none')
    const draw = (props: Partial<TimeChartProps>) =>
      rerender(
        <ThemeProvider>
          <TimeChart label="Errors" series={[{ name: 'Errors', points: [] }]} from={FROM} to={TO} bucketMs={Q} {...props} />
        </ThemeProvider>,
      )
    draw({ takesFocus: true, series: [{ name: 'Errors', points: [[FROM, 1]] }] })
    expect(screen.getByRole('img', { name: 'Errors' })).toHaveClass('focus:outline-none')
    draw({ takesFocus: true })
    expect(screen.getByRole('img', { name: 'Errors: no data in this range' })).toHaveClass('focus:outline-none')
    // One that takes no focus has no outline to show
    draw({})
    expect(screen.getByRole('img', { name: 'Errors: no data in this range' })).not.toHaveClass('focus:outline-none')
  })

  it('takesFocus on a chart a reader picks on: still its one Tab stop', () => {
    const { chart } = renderChart({ takesFocus: true })
    expect(chart).toHaveAttribute('role', 'application')
    expect(chart).toHaveAttribute('tabindex', '0')
  })

  it('a click picks the bucket whose band holds the pointer, though the next one’s point is nearer', () => {
    const { chart, onSelect } = renderChart()
    click(chart, local(14, 32))
    // In the right half of 14:30's band, nearer the 14:45 point
    click(chart, local(14, 44))
    click(chart, local(14, 45))
    // The last bucket runs to the plot's right edge
    click(chart, TO)
    expect(picked(onSelect)).toEqual([
      [local(14, 30), local(14, 45)],
      [local(14, 30), local(14, 45)],
      [local(14, 45), local(15)],
      [local(15, 45), TO],
    ])
  })

  it('the tooltip under a mouse is on the bucket whose band holds it, the one a click there picks', () => {
    const { chart } = renderChart()
    // ECharts doesn't move it to the nearest point: the chart does
    expect(last(charts.options).tooltip.triggerOn).toBe('none')
    fireEvent.pointerMove(chart, mouse(local(14, 44)))
    expect(charts.actions.at(-1)).toEqual({ type: 'showTip', x: xAt(local(14, 30)), y: Y })
    fireEvent.pointerMove(chart, mouse(local(14, 46), { clientY: 120 }))
    expect(charts.actions.at(-1)).toEqual({ type: 'showTip', x: xAt(local(14, 45)), y: 120 })

    // Off the plot, and off the chart, it's put away
    fireEvent.pointerMove(chart, mouse(local(14, 46), { clientY: 180 }))
    expect(charts.actions.at(-1)).toEqual({ type: 'hideTip' })
    fireEvent.pointerMove(chart, mouse(local(15, 10)))
    expect(charts.actions.at(-1)).toMatchObject({ type: 'showTip', x: xAt(local(15)) })
    fireEvent.pointerLeave(chart, mouse(local(15, 10)))
    expect(charts.actions.at(-1)).toEqual({ type: 'hideTip' })

    // The keys' tooltip stays while a mouse that showed none passes outside the plot; a finger shows none
    act(() => chart.focus())
    press(chart, 'ArrowLeft')
    const keys = charts.actions.length
    fireEvent.pointerMove(chart, mouse(local(14, 46), { clientY: 180 }))
    fireEvent.pointerMove(chart, mouse(local(14, 46), { pointerType: 'touch' }))
    expect(charts.actions.slice(keys)).toEqual([])
  })

  it('over a bucket with no point, the tooltip stays on that bucket and has no data', () => {
    // Nothing at 14:30 or 14:45; 15:00's point is a little late, in its own bucket still
    const values = [5, 118, null, null, 41, 3, 2, 4]
    const late = errorPoints(values).map(([t, v]): ChartPoint => [t === local(15) ? local(15, 2) : t, v])
    renderChart({ series: [{ name: 'Errors', points: late }], describeSelection: errorsIn(values) })
    const option = last(charts.options)
    // ECharts snaps the tooltip to the nearest point: each gap has its own, with no value, drawn nowhere
    expect(byId(option, 'gaps')).toMatchObject({ type: 'line', showSymbol: false, silent: true })
    expect(byId(option, 'gaps').data).toEqual([
      [local(14, 30), null],
      [local(14, 45), null],
    ])
    expect(option.tooltip.formatter([{ seriesId: 'gaps', value: [local(14, 45), null], axisValue: local(14, 45) }])).toContain('12 Nov 14:45 · No data')
  })

  it('a chart that only explains keeps ECharts’ own tooltip', () => {
    const gappy = [{ name: 'Errors', points: errorPoints([5, 118, null, null, 41, 3, 2, 4]) }]
    renderChart({ onSelect: undefined, describeSelection: undefined, series: gappy })
    expect(last(charts.options).tooltip).not.toHaveProperty('triggerOn')
    expect(byId(last(charts.options), 'gaps')).toBeUndefined()
    cleanup()
    // A band from another chart's pick, with nothing to pick here
    renderChart({ onSelect: undefined, describeSelection: undefined, series: gappy, selection: { from: local(14, 15), to: local(14, 30) } })
    expect(last(charts.options).tooltip).not.toHaveProperty('triggerOn')
    expect(byId(last(charts.options), 'gaps')).toBeUndefined()
  })

  it('the last bucket ends where the chart does, while it is still filling up', () => {
    const to = local(15, 52)
    const { chart, onSelect } = renderChart({ to, now: to })
    click(chart, local(15, 50), {}, to)
    expect(picked(onSelect)).toEqual([[local(15, 45), to]])
  })

  it('a drag picks whole buckets, with a label above the band while the mouse is down', () => {
    const { chart, onSelect, band } = renderChart()
    // Each end in the right half of its bucket's band: the band holds it, not the nearer next point's
    fireEvent.pointerDown(chart, mouse(local(14, 28)))
    fireEvent.pointerMove(window, mouse(local(14, 58)))
    expect(band('label')).toHaveTextContent('14:15 – 15:00 · 45 min')
    expect(band('fill')).toHaveStyle({ left: `${xAt(local(14, 15))}px`, width: `${xAt(local(15)) - xAt(local(14, 15))}px` })
    expect(band('strip')).toHaveStyle({ left: `${xAt(local(14, 15))}px`, height: '3px' })
    expect(onSelect).not.toHaveBeenCalled()

    fireEvent.pointerUp(window, mouse(local(14, 58)))
    expect(picked(onSelect)).toEqual([[local(14, 15), local(15)]])
    // Nothing is picked until the page says so
    expect(band('label')).toBeNull()
    expect(band('fill')).toBeNull()
  })

  it('a drag shorter than one bucket is a click where it started, with no label', () => {
    const { chart, onSelect, band } = renderChart()
    fireEvent.pointerDown(chart, mouse(local(14, 28)))
    fireEvent.pointerMove(window, mouse(local(14, 40)))
    expect(band('label')).toBeNull()
    expect(band('fill')).toHaveStyle({ left: `${xAt(local(14, 15))}px` })
    fireEvent.pointerUp(window, mouse(local(14, 40)))
    expect(picked(onSelect)).toEqual([[local(14, 15), local(14, 30)]])
  })

  it('a drag goes either way, and past the plot it holds to the end', () => {
    const { chart, onSelect } = renderChart()
    fireEvent.pointerDown(chart, mouse(local(14, 52)))
    fireEvent.pointerUp(window, mouse(local(14, 17)))
    fireEvent.pointerDown(chart, mouse(local(15, 20)))
    fireEvent.pointerUp(window, { ...mouse(local(15, 20)), clientX: 700 })
    expect(picked(onSelect)).toEqual([
      [local(14, 15), local(15)],
      [local(15, 15), local(16)],
    ])
  })

  it('keeps the label inside the plot at its right end', () => {
    const width = vi.spyOn(HTMLElement.prototype, 'offsetWidth', 'get').mockImplementation(function (this: HTMLElement) {
      return this.dataset.band === 'label' ? 150 : 0
    })
    try {
      const { chart, band } = renderChart()
      fireEvent.pointerDown(chart, mouse(local(15, 32)))
      fireEvent.pointerMove(window, mouse(local(15, 58)))
      expect(band('label')).toHaveTextContent('15:30 – 16:00 · 30 min')
      // Centred on the band it would end at 535 px, past the plot's 520
      expect(band('label')).toHaveStyle({ left: `${520 - 150}px`, top: `${12 + 6}px` })
      fireEvent.pointerUp(window, mouse(local(15, 58)))
    } finally {
      width.mockRestore()
    }
  })

  it('Shift-click on a second bucket picks the range from the first', () => {
    const { chart, onSelect } = renderChart()
    click(chart, local(14, 15))
    click(chart, local(14, 45), { shiftKey: true })
    // The range grows from the bucket it started on, either way
    click(chart, local(14), { shiftKey: true })
    expect(picked(onSelect)).toEqual([
      [local(14, 15), local(14, 30)],
      [local(14, 15), local(15)],
      [local(14), local(14, 30)],
    ])
  })

  it('Shift-click grows the picked bucket the page shows, and is a click when nothing is picked', () => {
    const { chart, onSelect, rerender } = renderChart({ selection: { from: local(14, 30), to: local(14, 45) } })
    click(chart, local(15, 15), { shiftKey: true })
    expect(picked(onSelect)).toEqual([[local(14, 30), local(15, 30)]])

    rerender(
      <ThemeProvider>
        <TimeChart label="Errors" series={[{ name: 'Errors', points: errorPoints() }]} from={FROM} to={TO} bucketMs={Q} now={TO} height={190} onSelect={onSelect} describeSelection={errorsIn()} selection={null} />
      </ThemeProvider>,
    )
    click(chart, local(15, 15), { shiftKey: true })
    expect(picked(onSelect)[1]).toEqual([local(15, 15), local(15, 30)])
  })

  it('a right click, or a press outside the plot, picks nothing', () => {
    const { chart, onSelect, band } = renderChart()
    click(chart, local(14, 30), { button: 2 })
    click(chart, local(14, 30), { clientY: 180 })
    click(chart, local(14, 30), { clientX: 20 })
    expect(onSelect).not.toHaveBeenCalled()
    expect(band('fill')).toBeNull()
  })

  it('the arrow keys move the tooltip a bucket at a time, and a live region reads each one', async () => {
    const { chart, live } = renderChart()
    act(() => chart.focus())
    // The newest bucket first, as the status bar does
    expect(charts.actions.at(-1)).toEqual({ type: 'showTip', x: xAt(local(15, 45)), y: expect.closeTo(86, 0) })
    expect(live()).toHaveTextContent('12 Nov 15:45 – 16:00, 4 errors')

    press(chart, 'ArrowLeft')
    expect(live()).toHaveTextContent('12 Nov 15:30 – 15:45, 2 errors')
    expect(charts.actions.at(-1)).toMatchObject({ type: 'showTip', x: xAt(local(15, 30)) })
    press(chart, 'Home')
    expect(live()).toHaveTextContent('12 Nov 14:00 – 14:15, 5 errors')
    // At the start already: the same words, cleared and said again so they're read again
    press(chart, 'ArrowLeft')
    expect(live()?.textContent).toBe('')
    await waitFor(() => expect(live()).toHaveTextContent('12 Nov 14:00 – 14:15, 5 errors'))
    press(chart, 'End')
    expect(live()).toHaveTextContent('12 Nov 15:45 – 16:00, 4 errors')

    // Leaving the chart puts the tooltip away
    act(() => chart.blur())
    expect(charts.actions.at(-1)).toEqual({ type: 'hideTip' })
  })

  // jsdom's :focus-visible matches any focus; these give it a browser's rule for focus after a click: never
  it("focus given back as by a key, where the browser marks it by takesFocus's attribute, reads out the bucket as a keyboard's does", () => {
    const realMatches = Element.prototype.matches
    const matches = vi.spyOn(Element.prototype, 'matches').mockImplementation(function (this: Element, selectors: string) {
      return realMatches.call(this, selectors.replace(/:focus-visible/g, ':not(*)'))
    })
    try {
      const { chart, live } = renderChart()
      // A click's focus: no bucket read out
      act(() => chart.focus())
      expect(live()?.textContent).toBe('')
      act(() => chart.blur())
      act(() => {
        takesFocus(chart, true)
      })
      expect(chart).toHaveAttribute('data-focus-visible')
      expect(live()).toHaveTextContent('12 Nov 15:45 – 16:00, 4 errors')
    } finally {
      matches.mockRestore()
    }
  })

  it('focus comes back on the picked bucket, and Shift grows the range from it', () => {
    const { chart, live } = renderChart({ selection: { from: local(14, 30), to: local(14, 45) } })
    act(() => chart.focus())
    expect(charts.actions.at(-1)).toMatchObject({ type: 'showTip', x: xAt(local(14, 30)) })
    expect(live()).toHaveTextContent('12 Nov 14:30 – 14:45, 402 errors')
    press(chart, 'ArrowRight', true)
    expect(live()).toHaveTextContent('12 Nov 14:30 – 15:00, 2 buckets')
  })

  it('focus comes back on a pick the page moved, after the page drops it', () => {
    const chartAt = (selection: TimeChartProps['selection']) => (
      <ThemeProvider>
        <TimeChart label="Errors" series={[{ name: 'Errors', points: errorPoints() }]} from={FROM} to={TO} bucketMs={Q} now={TO} height={190} onSelect={vi.fn()} describeSelection={errorsIn()} selection={selection} />
      </ThemeProvider>
    )
    const { chart, live, rerender } = renderChart({ selection: null })
    click(chart, local(14, 30))
    act(() => chart.blur())
    // A panel's Earlier and Later move the pick; closing the panel drops it
    rerender(chartAt({ from: local(14, 45), to: local(15) }))
    rerender(chartAt({ from: local(15), to: local(15, 15) }))
    rerender(chartAt(null))
    act(() => chart.focus())
    expect(live()).toHaveTextContent('12 Nov 15:00 – 15:15, 41 errors')
    expect(charts.actions.at(-1)).toMatchObject({ type: 'showTip', x: xAt(local(15)) })
    press(chart, 'ArrowRight', true)
    expect(live()).toHaveTextContent('12 Nov 15:00 – 15:30, 2 buckets')
  })

  it('after a click the keys carry on from the clicked bucket', () => {
    const { chart, live } = renderChart()
    click(chart, local(14, 15))
    press(chart, 'ArrowRight')
    expect(live()).toHaveTextContent('12 Nov 14:30 – 14:45, 402 errors')
  })

  it('Enter picks the focused bucket', () => {
    const { chart, onSelect } = renderChart()
    act(() => chart.focus())
    for (let i = 0; i < 5; i++) press(chart, 'ArrowLeft')
    press(chart, 'Enter')
    expect(picked(onSelect)).toEqual([[local(14, 30), local(14, 45)]])
  })

  it('Shift and an arrow pick a range from the bucket they start on, and Enter takes it', () => {
    const { chart, onSelect, live, band } = renderChart()
    act(() => chart.focus())
    press(chart, 'Home')
    press(chart, 'ArrowRight')
    press(chart, 'ArrowRight', true)
    press(chart, 'ArrowRight', true)
    expect(live()).toHaveTextContent('12 Nov 14:15 – 15:00, 3 buckets')
    expect(band('label')).toHaveTextContent('14:15 – 15:00 · 45 min')
    // Shrinks it again, from the same start
    press(chart, 'ArrowLeft', true)
    expect(live()).toHaveTextContent('12 Nov 14:15 – 14:45, 2 buckets')
    press(chart, 'Enter')
    expect(picked(onSelect)).toEqual([[local(14, 15), local(14, 45)]])
    expect(band('label')).toBeNull()

    // An arrow without Shift starts again from where it lands
    press(chart, 'ArrowRight')
    press(chart, 'ArrowRight', true)
    press(chart, 'Enter')
    expect(picked(onSelect)[1]).toEqual([local(14, 45), local(15, 15)])
  })

  // Only the press picks: Enter held down on a panel's Close, or on Zoom page to this, repeats onto the chart once focus
  // is back on it, and a close never ends with a drill-down opening
  it('Enter held down picks once: its repeats pick nothing, on a bucket or over the range it picked', () => {
    const { chart, onSelect } = renderChart()
    act(() => chart.focus())
    // Repeats with no press before them, as when the key went down on a Close that sent focus here
    for (let i = 0; i < 3; i++) fireEvent.keyDown(chart, { key: 'Enter', repeat: true })
    expect(onSelect).not.toHaveBeenCalled()
    for (let i = 0; i < 5; i++) press(chart, 'ArrowLeft')
    press(chart, 'Enter')
    for (let i = 0; i < 3; i++) fireEvent.keyDown(chart, { key: 'Enter', repeat: true })
    expect(picked(onSelect)).toEqual([[local(14, 30), local(14, 45)]])
    // A range picked with Shift and an arrow stays picked: a repeat doesn't pick the cursor's bucket alone in its place
    press(chart, 'ArrowRight')
    press(chart, 'ArrowRight', true)
    press(chart, 'Enter')
    for (let i = 0; i < 3; i++) fireEvent.keyDown(chart, { key: 'Enter', repeat: true })
    expect(picked(onSelect)).toEqual([
      [local(14, 30), local(14, 45)],
      [local(14, 45), local(15, 15)],
    ])
  })

  it('labels the band while Shift and an arrow build a range, as a drag does, step by step', () => {
    const { chart, band } = renderChart()
    act(() => chart.focus())
    press(chart, 'Home')
    press(chart, 'ArrowRight')
    // One bucket isn't a range yet
    expect(band('label')).toBeNull()
    press(chart, 'ArrowRight', true)
    expect(band('label')).toHaveTextContent('14:15 – 14:45 · 30 min')
    // The live region reads the range out; the label is for the eye
    expect(band('label')).toHaveAttribute('aria-hidden', 'true')
    press(chart, 'ArrowRight', true)
    expect(band('label')).toHaveTextContent('14:15 – 15:00 · 45 min')
    press(chart, 'End', true)
    expect(band('label')).toHaveTextContent('14:15 – 16:00 · 1 h 45 min')
    // Past its start the other way, and back onto it: one bucket again
    press(chart, 'Home', true)
    expect(band('label')).toHaveTextContent('14:00 – 14:30 · 30 min')
    press(chart, 'ArrowRight', true)
    expect(band('label')).toBeNull()
  })

  it('dates the label on a chart longer than a day, for a drag and for Shift and the arrows', () => {
    const H = 60 * MIN
    const from = local(0)
    const to = from + 7 * 24 * H
    const hours: ChartPoint[] = Array.from({ length: 7 * 24 }, (_, i) => [from + i * H, 1])
    const { chart, band } = renderChart({ from, to, now: to, bucketMs: H, series: [{ name: 'Errors', points: hours }], describeSelection: () => '4 errors' })
    const x = (t: number) => 40 + ((t - from) / (to - from)) * 480
    fireEvent.pointerDown(chart, { clientX: x(local(16, 30)), clientY: Y, button: 0, pointerType: 'mouse' })
    fireEvent.pointerMove(window, { clientX: x(local(19, 30)), clientY: Y, button: 0, pointerType: 'mouse' })
    expect(band('label')).toHaveTextContent('12 Nov 16:00 – 20:00 · 4 h')
    press(chart, 'Escape')
    fireEvent.pointerUp(window, { clientX: x(local(19, 30)), clientY: Y, button: 0, pointerType: 'mouse' })

    act(() => chart.focus())
    press(chart, 'Home')
    press(chart, 'ArrowRight', true)
    expect(band('label')).toHaveTextContent('12 Nov 00:00 – 02:00 · 2 h')
  })

  it('keeps the clock times on a Last 24 hours chart, which starts at its first bucket, before the range', () => {
    // Asked for the day to 14:07, the series starts at the quarter hour before: a day and 7 minutes
    const to = local(14, 7)
    const from = local(14) - 24 * 60 * MIN
    const { chart, band } = renderChart({ from, to, now: to, series: [{ name: 'Errors', points: [[from, 1]] }], describeSelection: () => '1 error' })
    const x = (t: number) => 40 + ((t - from) / (to - from)) * 480
    fireEvent.pointerDown(chart, { clientX: x(local(11, 20)), clientY: Y, button: 0, pointerType: 'mouse' })
    fireEvent.pointerMove(window, { clientX: x(local(13, 50)), clientY: Y, button: 0, pointerType: 'mouse' })
    expect(band('label')).toHaveTextContent(/^11:15 – 14:00 · 2 h 45 min$/)
  })

  it('reads the figures the page gives for a bucket or a range', () => {
    const sum = (from: Date, to: Date) =>
      ERRORS.reduce((n, v, i) => (FROM + i * Q >= from.getTime() && FROM + i * Q < to.getTime() ? n + v : n), 0)
    const { chart, live } = renderChart({ describeSelection: (from, to) => `${sum(from, to)} errors` })
    act(() => chart.focus())
    press(chart, 'Home')
    press(chart, 'ArrowRight')
    expect(live()).toHaveTextContent('12 Nov 14:15 – 14:30, 118 errors')
    press(chart, 'ArrowRight', true)
    press(chart, 'ArrowRight', true)
    expect(live()).toHaveTextContent('12 Nov 14:15 – 15:00, 3 buckets, 897 errors')
  })

  it('says a bucket is still filling up, and a gap has no data', () => {
    const to = local(15, 52)
    const values = [5, 118, null, 377, 41, 3, 2, 4]
    const { chart, live } = renderChart({ to, now: to, series: [{ name: 'Errors', points: errorPoints(values) }], describeSelection: errorsIn(values) })
    act(() => chart.focus())
    expect(live()).toHaveTextContent('12 Nov 15:45 – 16:00 · in progress, 4 errors')
    press(chart, 'Home')
    press(chart, 'ArrowRight')
    press(chart, 'ArrowRight')
    expect(live()).toHaveTextContent('12 Nov 14:30 – 14:45, No data')
  })

  // The live region judges "still filling" by the chart's now, the page's as_of, as the dashed
  // segment, the hatch and the panel do, never the browser's clock
  it.each([
    ['behind it', -2 * 3_600_000],
    ['ahead of it', 2 * 3_600_000],
  ] as const)('the live region by the chart’s now, the browser’s clock %s', (_, off) => {
    const to = local(15, 52)
    const values = [5, 118, null, 377, 41, 3, 2, 4]
    vi.useFakeTimers({ now: to + off, toFake: ['Date'] })
    try {
      // Read at 15:52: the last bucket filling up then
      const filling = renderChart({ to, now: to, series: [{ name: 'Errors', points: errorPoints(values) }], describeSelection: errorsIn(values) })
      act(() => filling.chart.focus())
      expect(filling.live()).toHaveTextContent('12 Nov 15:45 – 16:00 · in progress, 4 errors')
      filling.unmount()
      // Read at 16:05: it had closed
      const closed = renderChart({ to, now: local(16, 5), series: [{ name: 'Errors', points: errorPoints(values) }], describeSelection: errorsIn(values) })
      act(() => closed.chart.focus())
      expect(closed.live()).toHaveTextContent('12 Nov 15:45 – 16:00, 4 errors')
      expect(closed.live()).not.toHaveTextContent('in progress')
    } finally {
      vi.useRealTimers()
    }
  })

  it('Esc drops a range being picked, and is left to the page otherwise', () => {
    const onPageKey = vi.fn()
    const onSelect = vi.fn()
    const { container } = render(
      <ThemeProvider>
        <div onKeyDown={e => onPageKey(e.key)}>
          <TimeChart label="Errors" series={[{ name: 'Errors', points: errorPoints() }]} from={FROM} to={TO} bucketMs={Q} now={TO} height={190} onSelect={onSelect} describeSelection={errorsIn()} />
        </div>
      </ThemeProvider>,
    )
    const chart = screen.getByRole('application')
    act(() => chart.focus())
    press(chart, 'ArrowLeft', true)
    expect(container.querySelector('[data-band="label"]')).not.toBeNull()
    press(chart, 'Escape')
    expect(container.querySelector('[data-band]')).toBeNull()
    expect(onPageKey).not.toHaveBeenCalledWith('Escape')
    press(chart, 'Escape')
    expect(onPageKey).toHaveBeenLastCalledWith('Escape')

    // And a drag
    fireEvent.pointerDown(chart, mouse(local(14, 17)))
    fireEvent.pointerMove(window, mouse(local(14, 52)))
    press(chart, 'Escape')
    fireEvent.pointerUp(window, mouse(local(14, 52)))
    expect(container.querySelector('[data-band]')).toBeNull()
    expect(onSelect).not.toHaveBeenCalled()
  })

  it('says what range is being picked as it changes, for the other charts to band, and then that none is', () => {
    const onPending = vi.fn()
    const { chart, onSelect, unmount } = renderChart({ onPending })
    const told = () => onPending.mock.calls.map(([r]) => (r ? [(r.from as Date).getTime(), (r.to as Date).getTime()] : null))
    act(() => chart.focus())
    // Shift and the arrows, from 15:45: as onSelect would have it, each time it changes
    press(chart, 'ArrowLeft', true)
    press(chart, 'ArrowLeft', true)
    expect(told().filter(Boolean)).toEqual([
      [local(15, 30), TO],
      [local(15, 15), TO],
    ])
    // Dropped with Esc: none
    press(chart, 'Escape')
    expect(told().at(-1)).toBeNull()
    // A drag says so too, and once it's picked there's none
    onPending.mockClear()
    fireEvent.pointerDown(chart, mouse(local(14, 17)))
    fireEvent.pointerMove(window, mouse(local(14, 52)))
    expect(told().at(-1)).toEqual([local(14, 15), local(15)])
    fireEvent.pointerUp(window, mouse(local(14, 52)))
    expect(picked(onSelect).at(-1)).toEqual([local(14, 15), local(15)])
    expect(told().at(-1)).toBeNull()
    // A chart that goes while a range is being picked leaves none
    act(() => chart.focus())
    press(chart, 'ArrowLeft', true)
    expect(told().at(-1)).not.toBeNull()
    unmount()
    expect(told().at(-1)).toBeNull()
  })

  it('a range being picked as the buckets holding it go (the readings emptied) leaves none, and the chart stays', () => {
    const onPending = vi.fn()
    const now = local(15, 23)
    const chartOf = (points: [number, number][]) => (
      <ThemeProvider>
        <TimeChart
          readings
          label="Error budget left"
          series={[{ name: 'Budget left', points }]}
          from={local(12, 23)}
          to={now}
          bucketMs={60 * MIN}
          height={190}
          onSelect={vi.fn()}
          describeSelection={() => 'No data'}
          onPending={onPending}
        />
      </ThemeProvider>
    )
    const { rerender } = render(chartOf([[local(13), 0.9], [local(14), 0.8], [now, 0.65]]))
    const chart = screen.getByRole('application')
    act(() => chart.focus())
    press(chart, 'ArrowLeft', true)
    expect(onPending.mock.calls.at(-1)?.[0]).not.toBeNull()
    rerender(chartOf([]))
    expect(screen.getByRole('img', { name: 'Error budget left: no data in this range' })).toBeInTheDocument()
    expect(onPending.mock.calls.at(-1)?.[0]).toBeNull()
  })

  it('on a touch screen a tap shows the tooltip, and a second tap on the same bucket picks it', () => {
    const { chart, onSelect, band } = renderChart()
    tap(chart, local(14, 44))
    expect(charts.actions.at(-1)).toEqual({ type: 'showTip', x: xAt(local(14, 30)), y: Y })
    expect(onSelect).not.toHaveBeenCalled()
    tap(chart, local(14, 31))
    expect(picked(onSelect)).toEqual([[local(14, 30), local(14, 45)]])

    // Another bucket's first tap is its tooltip again
    tap(chart, local(15))
    tap(chart, local(15, 15))
    expect(onSelect).toHaveBeenCalledTimes(1)
    tap(chart, local(15, 15))
    expect(picked(onSelect)[1]).toEqual([local(15, 15), local(15, 30)])
    expect(band('fill')).toBeNull()
  })

  it('on a touch screen a drag is a scroll: it picks nothing and draws no band', () => {
    const { chart, onSelect, band } = renderChart()
    fireEvent.pointerDown(chart, mouse(local(14, 17), { pointerType: 'touch' }))
    fireEvent.pointerMove(window, mouse(local(14, 52), { pointerType: 'touch' }))
    expect(band('fill')).toBeNull()
    fireEvent.pointerUp(window, mouse(local(14, 52), { pointerType: 'touch' }))
    tap(chart, local(14, 17), local(14, 52))
    // The browser takes a touch over to scroll
    fireEvent.pointerDown(chart, mouse(local(14, 17), { pointerType: 'touch' }))
    fireEvent.pointerCancel(window, mouse(local(14, 17), { pointerType: 'touch' }))
    tap(chart, local(14, 17))
    expect(onSelect).not.toHaveBeenCalled()
  })

  it('draws the picked bucket or range as a band with a strip on the time axis, and no label', () => {
    const { band, rerender } = renderChart({ selection: { from: local(14, 15), to: local(15) } })
    expect(band('fill')).toHaveStyle({
      left: `${xAt(local(14, 15))}px`,
      width: `${xAt(local(15)) - xAt(local(14, 15))}px`,
      top: `${charts.plot.top}px`,
      height: `${charts.plot.bottom - charts.plot.top}px`,
    })
    expect(band('strip')).toHaveStyle({ width: `${xAt(local(15)) - xAt(local(14, 15))}px`, height: '3px' })
    expect(band('label')).toBeNull()

    // A chart that shares the axis but has no panel still shows it
    rerender(
      <ThemeProvider>
        <TimeChart label="SLI" series={[{ name: 'SLI', points: errorPoints() }]} from={FROM} to={TO} bucketMs={Q} now={TO} height={190} selection={{ from: local(14, 15), to: local(15) }} />
      </ThemeProvider>,
    )
    expect(screen.getByRole('img', { name: 'SLI' })).toBeInTheDocument()
    expect(band('fill')).toHaveStyle({ left: `${xAt(local(14, 15))}px` })
  })

  describe('a narrow bucket', () => {
    // Two days of quarter hours: 192 buckets, 2.5 px each on the stand-in's 480 px plot
    const DAYS_TO = FROM + 192 * Q
    const nth = (i: number) => ({ from: FROM + i * Q, to: FROM + (i + 1) * Q })
    const narrow = (props: Partial<TimeChartProps> = {}) => renderChart({ to: DAYS_TO, now: DAYS_TO, ...props })
    const press = (el: HTMLElement, x: number) => fireEvent.pointerDown(el, { clientX: x, clientY: Y, button: 0, pointerType: 'mouse' })
    const release = (x: number) => fireEvent.pointerUp(window, { clientX: x, clientY: Y, button: 0, pointerType: 'mouse' })

    it('is drawn 6 px wide, centred on its own 2.5 px, strip and all, and kept in the plot', () => {
      const { band, rerender } = narrow({ selection: nth(8) })
      // 60 to 62.5 px
      expect(band('fill')).toHaveStyle({ left: '58.25px', width: '6px', top: `${charts.plot.top}px` })
      expect(band('strip')).toHaveStyle({ left: '58.25px', width: '6px' })
      rerender(
        <ThemeProvider>
          <TimeChart label="SLI" series={[{ name: 'SLI', points: errorPoints() }]} from={FROM} to={DAYS_TO} bucketMs={Q} now={DAYS_TO} height={190} selection={nth(0)} />
        </ThemeProvider>,
      )
      // The first bucket's, at the plot's left edge, starts there
      expect(band('fill')).toHaveStyle({ left: '40px', width: '6px' })
    })

    it('the live bucket’s is 6 px ending at the plot’s right edge, however little of it has run', () => {
      // The last quarter hour has run 5 minutes: 0.84 px
      const to = FROM + 191 * Q + 5 * MIN
      const { band } = narrow({ to, now: to, selection: { from: FROM + 191 * Q, to } })
      expect(band('fill')).toHaveStyle({ left: `${520 - 6}px`, width: '6px' })
      expect(band('strip')).toHaveStyle({ left: `${520 - 6}px`, width: '6px' })
    })

    it('a press draws it so too, and picking stays on each bucket’s own span', () => {
      const { chart, band, onSelect } = narrow({ selection: null })
      press(chart, 61)
      expect(band('fill')).toHaveStyle({ left: '58.25px', width: '6px' })
      release(61)
      // Inside the 6 px drawn for bucket 8, but in bucket 9's span, and bucket 7's
      press(chart, 63.5)
      release(63.5)
      press(chart, 59)
      release(59)
      expect(picked(onSelect)).toEqual([nth(8), nth(9), nth(7)].map(b => [b.from, b.to]))
    })
  })

  it('measures the plot again after a draw at a new size, so the band follows it; a hover’s draw measures nothing', () => {
    const { band } = renderChart({ selection: { from: local(14, 15), to: local(14, 30) } })
    expect(band('fill')).toHaveStyle({ left: '100px' })
    charts.plot = { ...charts.plot, left: 60 }
    try {
      // The same size: a repaint, such as the axis pointer following the mouse
      charts.contains = 0
      act(() => charts.finished.forEach(f => f()))
      expect(charts.contains).toBe(0)
      expect(band('fill')).toHaveStyle({ left: '100px' })
      charts.width = 600
      act(() => charts.finished.forEach(f => f()))
      expect(band('fill')).toHaveStyle({ left: `${60 + (15 / 120) * 460}px` })
    } finally {
      charts.plot = { ...charts.plot, left: 40 }
      charts.width = 560
    }
  })

  it('measures the plot again with a new option, which can move it', () => {
    const chartWith = (points: ChartPoint[]) => (
      <ThemeProvider>
        <TimeChart label="Errors" series={[{ name: 'Errors', points }]} from={FROM} to={TO} bucketMs={Q} now={TO} height={190} onSelect={vi.fn()} describeSelection={errorsIn()} selection={{ from: local(14, 15), to: local(14, 30) }} />
      </ThemeProvider>
    )
    const { band, rerender } = renderChart({ selection: { from: local(14, 15), to: local(14, 30) } })
    expect(band('fill')).toHaveStyle({ left: '100px' })
    // Wider axis labels for bigger numbers: the plot starts further in
    charts.plot = { ...charts.plot, left: 60 }
    try {
      rerender(chartWith(errorPoints([5, 1180, 4020, 3770, 41, 3, 2, 4])))
      expect(band('fill')).toHaveStyle({ left: `${60 + (15 / 120) * 460}px` })
    } finally {
      charts.plot = { ...charts.plot, left: 40 }
    }
  })

  it('the keys’ tooltip goes back on its bucket when the chart is laid out again under it, while it has focus', () => {
    const { chart } = renderChart()
    act(() => chart.focus())
    press(chart, 'ArrowLeft')
    expect(charts.actions.at(-1)).toMatchObject({ type: 'showTip', x: xAt(local(15, 30)) })
    // The page widens as a panel closes: the chart is drawn wider, and its plot with it
    const wider = { left: 40, right: 760, top: 12, bottom: 160 }
    charts.plot = wider
    charts.width = 800
    try {
      act(() => charts.finished.forEach(f => f()))
      expect(charts.actions.at(-1)).toEqual({ type: 'showTip', x: 40 + (90 / 120) * 720, y: 86 })
      // Without focus there's no tooltip to put back
      act(() => chart.blur())
      const before = charts.actions.length
      charts.plot = { ...wider, right: 700 }
      charts.width = 740
      act(() => charts.finished.forEach(f => f()))
      expect(charts.actions.slice(before).filter(a => a.type === 'showTip')).toEqual([])
    } finally {
      charts.plot = { left: 40, right: 520, top: 12, bottom: 160 }
      charts.width = 560
    }
  })

  it('focus back on the bucket the live region last read reads it again', async () => {
    const { chart, live } = renderChart({ selection: { from: local(14, 30), to: local(14, 45) } })
    act(() => chart.focus())
    expect(live()).toHaveTextContent('12 Nov 14:30 – 14:45, 402 errors')
    // A panel took focus, and gives it back
    act(() => chart.blur())
    act(() => chart.focus())
    expect(live()?.textContent).toBe('')
    await waitFor(() => expect(live()).toHaveTextContent('12 Nov 14:30 – 14:45, 402 errors'))
  })

  it('a reading stands for the step up to it, the last one from the reading before', () => {
    const H = 60 * MIN
    const now = local(15, 23)
    const onSelect = vi.fn()
    render(
      <ThemeProvider>
        <TimeChart
          readings
          label="Error budget left"
          series={[{ name: 'Budget left', points: [[local(13), 0.9], [local(14), 0.8], [local(15), 0.7], [now, 0.65]] }]}
          from={local(12, 23)}
          to={now}
          bucketMs={H}
          height={190}
          onSelect={onSelect}
          describeSelection={() => 'No data'}
        />
      </ThemeProvider>,
    )
    const chart = screen.getByRole('application')
    const x = (t: number) => 40 + ((t - local(12, 23)) / (now - local(12, 23))) * 480
    const clickAt = (t: number) => {
      fireEvent.pointerDown(chart, { clientX: x(t), clientY: Y, button: 0, pointerType: 'mouse' })
      fireEvent.pointerUp(window, { clientX: x(t), clientY: Y, button: 0, pointerType: 'mouse' })
    }
    // Its band runs from the reading before it: 13:55 is the 14:00 reading's, 14:05 the 15:00 one's
    clickAt(local(13, 55))
    clickAt(local(14, 5))
    clickAt(now)
    expect(picked(onSelect)).toEqual([
      [local(13), local(14)],
      [local(14), local(15)],
      [local(15), now],
    ])
    // And the tooltip there is on that reading, at its point
    fireEvent.pointerMove(chart, { clientX: x(local(14, 5)), clientY: Y, pointerType: 'mouse' })
    expect(charts.actions.at(-1)).toEqual({ type: 'showTip', x: x(local(15)), y: Y })
  })
})

describe('chart buckets', () => {
  const base = { series: [{ name: 'Errors', points: errorPoints() }], from: FROM, to: TO, bucketMs: Q }

  it('start at the range start, one a step, the last cut at the range end', () => {
    const buckets = chartBuckets({ ...base, to: local(15, 52) })
    expect(buckets).toHaveLength(8)
    expect(buckets[0]).toEqual({ from: FROM, to: local(14, 15), at: FROM, end: local(14, 15) })
    expect(buckets[7]).toEqual({ from: local(15, 45), to: local(15, 52), at: local(15, 45), end: local(16) })
  })

  it('a reading reaches back a step, never past the reading before it', () => {
    const now = local(15, 23)
    const buckets = chartBuckets({ ...base, readings: true, from: local(12), to: now, bucketMs: 60 * MIN, series: [{ name: 'b', points: [[local(13), 1], [local(14), null], [now, 1]] }] })
    expect(buckets.map(b => [b.from, b.to])).toEqual([
      [local(12), local(13)],
      [local(13), local(14)],
      [local(14), now],
    ])
  })

  it('nothing to pick without a step or a range, or with too many buckets', () => {
    expect(chartBuckets({ ...base, bucketMs: 0 })).toEqual([])
    expect(chartBuckets({ ...base, to: FROM })).toEqual([])
    expect(chartBuckets({ ...base, bucketMs: 1 })).toEqual([])
  })

  it('finds the bucket whose span holds a time, holding to the ends', () => {
    const buckets = chartBuckets(base)
    expect(bucketUnder(buckets, local(14, 22))).toBe(1)
    expect(bucketUnder(buckets, local(14, 30) - 1)).toBe(1)
    expect(bucketUnder(buckets, local(14, 30))).toBe(2)
    expect(bucketUnder(buckets, local(13))).toBe(0)
    expect(bucketUnder(buckets, TO)).toBe(7)
    expect(bucketUnder(buckets, local(17))).toBe(7)
    expect(bucketUnder([], FROM)).toBe(-1)
    // A reading's span runs from the reading before it
    const readings = chartBuckets({ ...base, readings: true, from: local(12), to: local(15), bucketMs: 60 * MIN, series: [{ name: 'b', points: [[local(13), 1], [local(14), 1], [local(15), 1]] }] })
    expect(bucketUnder(readings, local(13, 30))).toBe(1)
    expect(bucketUnder(readings, local(12, 30))).toBe(0)
  })

  it('finds the bucket whose point is nearest, holding to the ends', () => {
    const buckets = chartBuckets(base)
    expect(bucketAt(buckets, local(14, 22))).toBe(1)
    expect(bucketAt(buckets, local(14, 23))).toBe(2)
    // Halfway goes to the earlier one
    expect(bucketAt(buckets, local(14, 22) + 30_000)).toBe(1)
    expect(bucketAt(buckets, local(13))).toBe(0)
    expect(bucketAt(buckets, local(17))).toBe(7)
    expect(bucketAt([], FROM)).toBe(-1)
  })

  it('finds the buckets a picked range covers', () => {
    const buckets = chartBuckets(base)
    expect(bucketsIn(buckets, local(14, 15), local(15))).toEqual([1, 3])
    expect(bucketsIn(buckets, local(15, 45), local(16))).toEqual([7, 7])
    expect(bucketsIn(buckets, local(17), local(18))).toBeNull()
  })
})

describe('bucket and range words', () => {
  const buckets = chartBuckets({ series: [], from: FROM, to: TO, bucketMs: Q })
  const b = (i: number) => buckets[i]!

  it('give a bucket as the tooltip does, its date and time kept on one line', () => {
    expect(spanText(b(2), b(2), Q)).toBe(formatBucket(local(14, 30), Q, { together: true }))
    expect(spanText(b(2), b(2), Q)).toBe('12\u00a0Nov\u00a014:30 – 14:45')
    // The tooltip's own words, which every chart shows, are spaced as they always were
    expect(formatBucket(local(14, 30), Q)).toBe('12 Nov 14:30 – 14:45')
    expect(formatBucket(local(0), 24 * 60 * MIN)).toBe('12 Nov')
  })

  it('give a range with its end, dated only on another day', () => {
    expect(spanText(b(1), b(3), Q)).toBe('12\u00a0Nov\u00a014:15 – 15:00')
    const late = chartBuckets({ series: [], from: local(22), to: local(26), bucketMs: 60 * MIN })
    expect(spanText(late[0]!, late[1]!, 60 * MIN)).toBe('12\u00a0Nov\u00a022:00 – 00:00')
    expect(spanText(late[0]!, late[3]!, 60 * MIN)).toBe('12\u00a0Nov\u00a022:00 – 13\u00a0Nov\u00a002:00')
    expect(rangeLabel(late[0]!, late[3]!, 60 * MIN)).toBe('12\u00a0Nov\u00a022:00 – 13\u00a0Nov\u00a002:00 ·\u00a04\u00a0h')
  })

  it('label a range being picked with its clock times and its length', () => {
    expect(rangeLabel(b(1), b(3), Q)).toBe('14:15 – 15:00 ·\u00a045\u00a0min')
    expect(rangeLabel(b(0), b(5), Q)).toBe('14:00 – 15:30 ·\u00a01\u00a0h\u00a030\u00a0min')
    expect(rangeLabel(b(0), b(7), Q)).toBe('14:00 – 16:00 ·\u00a02\u00a0h')
  })

  it('label a range on a chart longer than a day as the panel’s header gives it, with its date', () => {
    const H = 60 * MIN
    const WEEK = 7 * 24 * H
    const hourly = chartBuckets({ series: [], from: local(0), to: local(0) + WEEK, bucketMs: H })
    expect(rangeLabel(hourly[16]!, hourly[19]!, H, false, WEEK)).toBe('12\u00a0Nov\u00a016:00 – 20:00 ·\u00a04\u00a0h')
    // Across midnight, and to it
    expect(rangeLabel(hourly[22]!, hourly[25]!, H, false, WEEK)).toBe('12\u00a0Nov\u00a022:00 – 13\u00a0Nov\u00a002:00 ·\u00a04\u00a0h')
    expect(rangeLabel(hourly[20]!, hourly[23]!, H, false, WEEK)).toBe('12\u00a0Nov\u00a020:00 – 00:00 ·\u00a04\u00a0h')
    // The header's own helpers, so its words and the label's stay one
    expect(rangeLabel(hourly[22]!, hourly[25]!, H, false, WEEK)).toBe(`${selectionText(local(22), local(26), H)} ·\u00a0${selectionLength(local(22), local(26), H)}`)
    // A day's chart, or a shorter one, keeps its clock times
    expect(rangeLabel(hourly[16]!, hourly[19]!, H, false, 24 * H)).toBe('16:00 – 20:00 ·\u00a04\u00a0h')
    expect(rangeLabel(hourly[22]!, hourly[25]!, H, false, 24 * H)).toBe('12\u00a0Nov\u00a022:00 – 13\u00a0Nov\u00a002:00 ·\u00a04\u00a0h')
    // So does a Last 24 hours chart, whose first bucket starts up to a step before the range: a day and part of a bucket
    const quarters = chartBuckets({ series: [], from: local(0), to: local(24, 14), bucketMs: Q })
    expect(rangeLabel(quarters[45]!, quarters[55]!, Q, false, 24 * H + 14 * MIN)).toBe(`11:15 – 14:00 ·\u00a0${lengthWords(165 * MIN)}`)
    expect(rangeLabel(quarters[45]!, quarters[55]!, Q, false, 24 * H + Q)).toBe(`11:15 – 14:00 ·\u00a0${lengthWords(165 * MIN)}`)
    // More than a day and its first bucket is a longer chart: a zoom on 25 hours of a week's chart, or a week
    expect(rangeLabel(quarters[45]!, quarters[55]!, Q, false, 25 * H)).toBe(`12\u00a0Nov\u00a011:15 – 14:00 ·\u00a0${lengthWords(165 * MIN)}`)
    expect(rangeLabel(hourly[16]!, hourly[19]!, H, false, WEEK + 37 * MIN)).toBe('12\u00a0Nov\u00a016:00 – 20:00 ·\u00a04\u00a0h')
  })

  it('give whole local days by their first and last day, what they share once, a long range with its length in days', () => {
    const DAY = 24 * 60 * MIN
    const days = chartBuckets({ series: [], from: local(0), to: local(0) + 3 * DAY, bucketMs: DAY })
    expect(spanText(days[0]!, days[0]!, DAY)).toBe('12\u00a0Nov')
    // The range ends at 15 Nov 00:00, so its last day is 14 Nov: never "12 Nov – 15 Nov", which reads as four
    expect(spanText(days[0]!, days[2]!, DAY)).toBe('12 – 14\u00a0Nov')
    expect(rangeLabel(days[0]!, days[2]!, DAY)).toBe('12 – 14\u00a0Nov ·\u00a03\u00a0days')
    // On the 90-day chart, its band's label as the header gives it
    expect(rangeLabel(days[0]!, days[1]!, DAY, false, 90 * DAY)).toBe('12 – 13\u00a0Nov ·\u00a02\u00a0days')
    // Buckets under a day too: from midnight to midnight they're whole days, named by their days, never by the
    // midnight after them
    const hourly = chartBuckets({ series: [], from: local(0), to: local(0) + 2 * DAY, bucketMs: 60 * MIN })
    expect(spanText(hourly[0]!, hourly[47]!, 60 * MIN)).toBe('12 – 13\u00a0Nov')
  })

  it('give a panel’s selection as the tooltip gives a bucket, and a range by its ends with its length beside', () => {
    expect(selectionText(local(14, 30), local(14, 45), Q)).toBe('12\u00a0Nov\u00a014:30 – 14:45')
    expect(selectionLength(local(14, 30), local(14, 45), Q)).toBeNull()
    expect(selectionText(local(14, 15), local(15), Q)).toBe('12\u00a0Nov\u00a014:15 – 15:00')
    expect(selectionLength(local(14, 15), local(15), Q)).toBe('45\u00a0min')
    expect(selectionText(local(22), local(26), 60 * MIN)).toBe('12\u00a0Nov\u00a022:00 – 13\u00a0Nov\u00a002:00')
    expect(selectionLength(local(22), local(26), 60 * MIN)).toBe('4\u00a0h')
    const DAY = 24 * 60 * MIN
    expect(selectionText(local(0), local(0) + DAY, DAY)).toBe('12\u00a0Nov')
    // A bucket of a day has its length beside it, as one that isn't a whole local day gives both its ends
    expect(selectionLength(local(0), local(0) + DAY, DAY)).toBe('24\u00a0h')
    expect(selectionText(local(0), local(0) + 3 * DAY, DAY)).toBe('12 – 14\u00a0Nov')
    expect(selectionLength(local(0), local(0) + 3 * DAY, DAY)).toBe('3\u00a0days')
    const nov6 = new Date(2026, 10, 6).getTime()
    expect(selectionText(nov6, new Date(2026, 10, 8).getTime(), DAY)).toBe('6 – 7\u00a0Nov')
  })

  it('give the band and the panel’s heading one length: minutes under an hour, whole hours, hours and minutes, whole days from 2', () => {
    const HOUR = 60 * MIN
    const hourly = chartBuckets({ series: [], from: local(0), to: local(0) + 7 * 24 * HOUR, bucketMs: HOUR })
    const ends = (n: number) => [hourly[0]!, hourly[n - 1]!] as const
    // The 7-day page's hour buckets: 36 of them, 48, and 49. The 48 run from midnight to midnight, two whole days
    expect(rangeLabel(...ends(36), HOUR)).toBe('12\u00a0Nov\u00a000:00 – 13\u00a0Nov\u00a012:00 ·\u00a036\u00a0h')
    expect(selectionLength(local(0), local(0) + 36 * HOUR, HOUR)).toBe('36\u00a0h')
    expect(rangeLabel(...ends(48), HOUR)).toBe('12 – 13\u00a0Nov ·\u00a02\u00a0days')
    expect(selectionLength(local(0), local(0) + 48 * HOUR, HOUR)).toBe('2\u00a0days')
    expect(rangeLabel(...ends(49), HOUR)).toBe('12\u00a0Nov\u00a000:00 – 14\u00a0Nov\u00a001:00 ·\u00a049\u00a0h')
    expect(selectionLength(local(0), local(0) + 49 * HOUR, HOUR)).toBe('49\u00a0h')
    // Six quarter hours are 1 h 30 min, never rounded to hours
    expect(selectionLength(local(14), local(15, 30), Q)).toBe('1\u00a0h\u00a030\u00a0min')
    // A custom range's quarter hours past 2 days, never rounded to days
    expect(selectionLength(local(0), local(0) + 48 * HOUR + Q, Q)).toBe('48\u00a0h\u00a015\u00a0min')
  })
})

/** A describe's tests with the clock in `zone`, as a reader there has it: the series' days are UTC's wherever they are. */
function inZone(zone: string) {
  const was = process.env.TZ
  beforeAll(() => {
    process.env.TZ = zone
  })
  afterAll(() => {
    if (was === undefined) delete process.env.TZ
    else process.env.TZ = was
  })
}

describe('a 90-day chart’s days, read in UTC', () => {
  inZone('UTC')
  const DAY = 24 * 60 * MIN
  const from = Date.UTC(2026, 7, 14)
  const to = Date.UTC(2026, 10, 12)
  const days = chartBuckets({ series: [], from, to, bucketMs: DAY })

  it('heads the whole range by its first and last day, as the approved design’s frame M has it with its last day', () => {
    expect(days).toHaveLength(90)
    // It ends at 12 Nov 00:00: 11 Nov is its last day
    expect(`${selectionText(from, to, DAY)} ·\u00a0${selectionLength(from, to, DAY)}`).toBe('14\u00a0Aug – 11\u00a0Nov ·\u00a090\u00a0days')
    expect(rangeLabel(days[0]!, days[89]!, DAY, false, to - from)).toBe('14\u00a0Aug – 11\u00a0Nov ·\u00a090\u00a0days')
    // Two of its days, and across a month both months, as the chart's live region names them too. In UTC, as the
    // series' days are: from one local midnight to another, 31 Oct to 2 Nov is 49 hours where summer time ends 1 Nov
    expect(rangeLabel(days[84]!, days[85]!, DAY, false, to - from)).toBe('6 – 7\u00a0Nov ·\u00a02\u00a0days')
    expect(spanText(days[78]!, days[79]!, DAY)).toBe('31\u00a0Oct – 1\u00a0Nov')
  })
})

/**
 * A 90-day chart's day buckets are UTC's (the series' steps are), so a bucket is a whole local day only where UTC's
 * midnight is a local one: in UTC, and in London in winter. Anywhere else, or in London's summer, each is named by its
 * times. A day of it, two, and the whole chart, as the tooltip, the chart's live region, the band's label and the
 * panel's header name them, in each zone.
 */
const FROM_90 = Date.UTC(2026, 7, 14)
const TO_90 = Date.UTC(2026, 10, 12)
describe.each([
  {
    zone: 'UTC', when: 'any day', day: Date.UTC(2026, 10, 6),
    tip: '6 Nov', live: '6\u00a0Nov', one: '6\u00a0Nov ·\u00a024\u00a0h', two: '6 – 7\u00a0Nov ·\u00a02\u00a0days',
    all: '14\u00a0Aug – 11\u00a0Nov ·\u00a090\u00a0days',
  },
  {
    zone: 'Europe/London', when: 'a summer day, before 25 Oct', day: Date.UTC(2026, 7, 20),
    tip: '20 Aug 01:00 – 21 Aug 01:00', live: '20\u00a0Aug\u00a001:00 – 21\u00a0Aug\u00a001:00',
    one: '20\u00a0Aug\u00a001:00 – 21\u00a0Aug\u00a001:00 ·\u00a024\u00a0h', two: '20\u00a0Aug\u00a001:00 – 22\u00a0Aug\u00a001:00 ·\u00a02\u00a0days',
    all: '14\u00a0Aug\u00a001:00 – 12\u00a0Nov\u00a000:00 ·\u00a090\u00a0days',
  },
  {
    zone: 'Europe/London', when: 'a winter day', day: Date.UTC(2026, 10, 6),
    tip: '6 Nov', live: '6\u00a0Nov', one: '6\u00a0Nov ·\u00a024\u00a0h', two: '6 – 7\u00a0Nov ·\u00a02\u00a0days',
    all: '14\u00a0Aug\u00a001:00 – 12\u00a0Nov\u00a000:00 ·\u00a090\u00a0days',
  },
  {
    zone: 'Asia/Kolkata', when: '+05:30', day: Date.UTC(2026, 10, 6),
    tip: '6 Nov 05:30 – 7 Nov 05:30', live: '6\u00a0Nov\u00a005:30 – 7\u00a0Nov\u00a005:30',
    one: '6\u00a0Nov\u00a005:30 – 7\u00a0Nov\u00a005:30 ·\u00a024\u00a0h', two: '6\u00a0Nov\u00a005:30 – 8\u00a0Nov\u00a005:30 ·\u00a02\u00a0days',
    all: '14\u00a0Aug\u00a005:30 – 12\u00a0Nov\u00a005:30 ·\u00a090\u00a0days',
  },
  {
    zone: 'America/St_Johns', when: '-03:30', day: Date.UTC(2026, 10, 6),
    tip: '5 Nov 20:30 – 6 Nov 20:30', live: '5\u00a0Nov\u00a020:30 – 6\u00a0Nov\u00a020:30',
    one: '5\u00a0Nov\u00a020:30 – 6\u00a0Nov\u00a020:30 ·\u00a024\u00a0h', two: '5\u00a0Nov\u00a020:30 – 7\u00a0Nov\u00a020:30 ·\u00a02\u00a0days',
    // Its summer's -02:30 at the start
    all: '13\u00a0Aug\u00a021:30 – 11\u00a0Nov\u00a020:30 ·\u00a090\u00a0days',
  },
])('a 90-day chart read in $zone, $when', ({ zone, day, tip, live, one, two, all }) => {
  inZone(zone)
  const DAY = 24 * 60 * MIN
  const header = (from: number, to: number) => `${selectionText(from, to, DAY)} ·\u00a0${selectionLength(from, to, DAY)}`

  it('names a bucket of a day as whole days only from a local midnight to one, and by both its times otherwise', () => {
    const days = chartBuckets({ series: [], from: FROM_90, to: TO_90, bucketMs: DAY })
    const i = days.findIndex(b => b.from === day)
    const bucket = days[i]!
    // The tooltip's date line, spaced as it always is
    const option = build({ series: [{ name: 'Errors', points: [[day, 5]] }], from: FROM_90, to: TO_90, bucketMs: DAY, now: TO_90 + DAY })
    const html: string = option.tooltip.formatter([{ seriesId: 's0', seriesName: 'Errors', value: [day, 5], color: PALETTE.accent, axisValue: day }])
    expect(/^<div[^>]*>([^<]*)<\/div>/.exec(html)?.[1]).toBe(tip)
    expect(formatBucket(day, DAY)).toBe(tip)
    // The chart's live region on it, and the panel's header with its length
    expect(spanText(bucket, bucket, DAY)).toBe(live)
    expect(header(bucket.from, bucket.end)).toBe(one)
    // Two of them: the band's label and the header
    expect(rangeLabel(bucket, days[i + 1]!, DAY, false, TO_90 - FROM_90)).toBe(two)
    expect(header(bucket.from, days[i + 1]!.end)).toBe(two)
    // The whole chart
    expect(rangeLabel(days[0]!, days[89]!, DAY, false, TO_90 - FROM_90)).toBe(all)
    expect(header(FROM_90, TO_90)).toBe(all)
  })
})

describe('measurePlot', () => {
  const fake = (plot: { left: number; right: number; top: number; bottom: number }, height = 190) => ({
    getHeight: () => height,
    convertToPixel: (_: unknown, v: number) => plot.left + (v / 100) * (plot.right - plot.left),
    containPixel: (_: unknown, [x, y]: number[]) => x! >= plot.left && x! <= plot.right && y! >= plot.top && y! <= plot.bottom,
  })

  it('finds the plot ECharts laid out', () => {
    const box = measurePlot(fake({ left: 44, right: 524, top: 12, bottom: 164 }) as any, 0, 100)!
    expect(box.left).toBe(44)
    expect(box.right).toBe(524)
    expect(box.top).toBeCloseTo(12, 0)
    expect(box.bottom).toBeCloseTo(164, 0)
  })

  it('is null before the chart is laid out', () => {
    expect(measurePlot(fake({ left: 44, right: 524, top: 0, bottom: 0 }) as any, 0, 100)).toBeNull()
    expect(measurePlot({ ...fake({ left: 44, right: 524, top: 12, bottom: 164 }), convertToPixel: () => { throw new Error('no grid') } } as any, 0, 100)).toBeNull()
  })
})

describe('AlignedTimeCharts', () => {
  afterEach(() => {
    cleanup()
    charts.options = []
    charts.plotOf = null
  })

  // A plot starts after its y axis's labels: 50 px of them for a percentage axis, 20 px for a count's
  const LABELS: Record<number, number> = { 1: 50, 500: 20 }
  const plotOf = (option: any) => ({ left: option.grid.left + (LABELS[option.yAxis.max] ?? 0), right: 520, top: 12, bottom: 160 })
  const selection = { from: local(14, 15), to: local(14, 30) }
  const chart = (name: string, yMax: number) => (
    <TimeChart key={name} label={name} series={[{ name, points: errorPoints() }]} from={FROM} to={TO} bucketMs={Q} now={TO} height={190} yMax={yMax} selection={selection} />
  )
  const lastOf = (yMax: number): any => [...charts.options].reverse().find((o: any) => o.yAxis.max === yMax)

  it('give each chart the room the widest y axis takes, so their plots and bands start at one x', () => {
    charts.plotOf = plotOf
    const { container, rerender } = render(
      <ThemeProvider>
        <AlignedTimeCharts>
          {chart('SLI', 1)}
          {chart('Errors', 500)}
        </AlignedTimeCharts>
      </ThemeProvider>,
    )
    // The count's labels are 30 px narrower: its plot starts 30 px further in, where the percentage's does
    expect(lastOf(1).grid.left).toBe(4)
    expect(lastOf(500).grid.left).toBe(4 + 30)
    const bands = [...container.querySelectorAll<HTMLElement>('[data-band="fill"]')].map(b => b.style.left)
    expect(bands).toEqual([`${54 + (15 / 120) * 466}px`, `${54 + (15 / 120) * 466}px`])

    // Without the widest, the others draw on their own again
    rerender(
      <ThemeProvider>
        <AlignedTimeCharts>{chart('Errors', 500)}</AlignedTimeCharts>
      </ThemeProvider>,
    )
    expect(lastOf(500).grid.left).toBe(4)
  })

  it('leave a chart outside one with its own y axis', () => {
    charts.plotOf = plotOf
    render(
      <ThemeProvider>
        {chart('SLI', 1)}
        {chart('Errors', 500)}
      </ThemeProvider>,
    )
    expect(lastOf(1).grid.left).toBe(4)
    expect(lastOf(500).grid.left).toBe(4)
  })
})

/**
 * One rule for every end: a date on its own names a whole day, so a range's last end is its last day; an end with a
 * time names that instant. So a range from a local midnight to a local midnight is named by its days whatever its
 * buckets, its length as true as ever across a change of the clocks, and one whose ends aren't both local midnights
 * keeps its times. The series' hours, quarter hours and 6 hours are UTC's: the chart's live region, the band's label
 * and the panel's header, in each zone.
 */
interface Picked {
  from: number
  to: number
  step: number
  chart: number
  span: string
  length: string
}
const DAY_MS = 24 * H
describe.each<{ zone: string; when: string; whole: Picked; timed: Picked }>([
  {
    zone: 'UTC', when: 'a 7-day chart’s hours',
    whole: { from: Date.UTC(2026, 10, 11), to: Date.UTC(2026, 10, 13), step: H, chart: 7 * DAY_MS, span: '11 – 12\u00a0Nov', length: '2\u00a0days' },
    timed: {
      from: Date.UTC(2026, 10, 11, 6), to: Date.UTC(2026, 10, 13, 6), step: H, chart: 7 * DAY_MS,
      span: '11\u00a0Nov\u00a006:00 – 13\u00a0Nov\u00a006:00', length: '2\u00a0days',
    },
  },
  {
    // Summer time ends at 02:00 on 25 Oct: 24 Oct 00:00 to 26 Oct 00:00 is 49 hours
    zone: 'Europe/London', when: 'across 25 Oct',
    whole: { from: Date.UTC(2026, 9, 23, 23), to: Date.UTC(2026, 9, 26), step: H, chart: 7 * DAY_MS, span: '24 – 25\u00a0Oct', length: '49\u00a0h' },
    // UTC's days there: from 01:00 in summer time to midnight in winter time, one end with a time
    timed: {
      from: Date.UTC(2026, 9, 24), to: Date.UTC(2026, 9, 26), step: H, chart: 7 * DAY_MS,
      span: '24\u00a0Oct\u00a001:00 – 26\u00a0Oct\u00a000:00', length: '2\u00a0days',
    },
  },
  {
    zone: 'Europe/London', when: 'in winter',
    whole: { from: Date.UTC(2026, 10, 11), to: Date.UTC(2026, 10, 13), step: H, chart: 7 * DAY_MS, span: '11 – 12\u00a0Nov', length: '2\u00a0days' },
    timed: {
      from: Date.UTC(2026, 10, 11, 6), to: Date.UTC(2026, 10, 13, 6), step: H, chart: 7 * DAY_MS,
      span: '11\u00a0Nov\u00a006:00 – 13\u00a0Nov\u00a006:00', length: '2\u00a0days',
    },
  },
  {
    // A day's chart of quarter hours, whose clock times would say which day: its whole day still by its date
    zone: 'Asia/Kolkata', when: '+05:30, a day’s quarter hours',
    whole: { from: Date.UTC(2026, 10, 10, 18, 30), to: Date.UTC(2026, 10, 11, 18, 30), step: Q, chart: DAY_MS, span: '11\u00a0Nov', length: '24\u00a0h' },
    // UTC's day, 05:30 to 05:30
    timed: {
      from: Date.UTC(2026, 10, 11), to: Date.UTC(2026, 10, 12), step: Q, chart: DAY_MS,
      span: '11\u00a0Nov\u00a005:30 – 12\u00a0Nov\u00a005:30', length: '24\u00a0h',
    },
  },
  {
    // Summer time ends at 02:00 on 1 Nov, -02:30 to -03:30: its day is 25 hours
    zone: 'America/St_Johns', when: 'across 1 Nov',
    whole: { from: Date.UTC(2026, 10, 1, 2, 30), to: Date.UTC(2026, 10, 2, 3, 30), step: Q, chart: 2 * DAY_MS, span: '1\u00a0Nov', length: '25\u00a0h' },
    // The 30-day chart's 6 hours from 06:00 UTC, 20 days across the change
    timed: {
      from: Date.UTC(2026, 9, 20, 6), to: Date.UTC(2026, 10, 9, 6), step: 6 * H, chart: 30 * DAY_MS,
      span: '20\u00a0Oct\u00a003:30 – 9\u00a0Nov\u00a002:30', length: '20\u00a0days',
    },
  },
  {
    // Summer time ends at 02:00 on 1 Nov: 31 Oct 00:00 to 2 Nov 00:00 is 49 hours
    zone: 'America/New_York', when: 'across 1 Nov',
    whole: { from: Date.UTC(2026, 9, 31, 4), to: Date.UTC(2026, 10, 2, 5), step: H, chart: 7 * DAY_MS, span: '31\u00a0Oct – 1\u00a0Nov', length: '49\u00a0h' },
    timed: {
      from: Date.UTC(2026, 9, 31), to: Date.UTC(2026, 10, 2), step: H, chart: 7 * DAY_MS,
      span: '30\u00a0Oct\u00a020:00 – 1\u00a0Nov\u00a019:00', length: '2\u00a0days',
    },
  },
  {
    zone: 'America/New_York', when: 'in winter',
    whole: { from: Date.UTC(2026, 10, 11, 5), to: Date.UTC(2026, 10, 13, 5), step: H, chart: 7 * DAY_MS, span: '11 – 12\u00a0Nov', length: '2\u00a0days' },
    timed: {
      from: Date.UTC(2026, 10, 11), to: Date.UTC(2026, 10, 13), step: H, chart: 7 * DAY_MS,
      span: '10\u00a0Nov\u00a019:00 – 12\u00a0Nov\u00a019:00', length: '2\u00a0days',
    },
  },
])('a range of buckets under a day, read in $zone, $when', ({ zone, whole, timed }) => {
  inZone(zone)
  /** The range's buckets on a chart reaching a day either side, and its words where each place gives them. */
  const words = ({ from, to, step, chart }: Picked) => {
    const buckets = chartBuckets({ series: [], from: from - DAY_MS, to: to + DAY_MS, bucketMs: step })
    const first = buckets.find(b => b.from === from)!
    const last = buckets.find(b => b.end === to)!
    return {
      live: spanText(first, last, step),
      band: rangeLabel(first, last, step, false, chart),
      header: `${selectionText(from, to, step)} ·\u00a0${selectionLength(from, to, step)}`,
    }
  }

  it('names a range from a local midnight to one by its days, with its length, wherever it’s written', () => {
    const { span, length } = whole
    expect(words(whole)).toEqual({ live: span, band: `${span} ·\u00a0${length}`, header: `${span} ·\u00a0${length}` })
  })

  it('keeps the times of a range whose ends aren’t both local midnights', () => {
    const { span, length } = timed
    expect(words(timed)).toEqual({ live: span, band: `${span} ·\u00a0${length}`, header: `${span} ·\u00a0${length}` })
  })
})

/**
 * One helper for every span with times (clockEnds): an end on a later local date than its start carries its date, and
 * an end exactly at midnight keeps the short form. A bucket under a day running past local midnight, or ending at it,
 * from the series' UTC steps or from the time a chart asked for, in each zone: the tooltip's date line, spaced as it
 * always is, and the chart's live region on it and the panel's header, kept together.
 */
type Spanned = [start: number, step: number, tooltip: string]
describe.each<{ zone: string; when: string; past: Spanned[]; atMidnight: Spanned[] }>([
  {
    zone: 'UTC', when: 'a chart from the time it asked for',
    past: [[Date.UTC(2026, 10, 12, 23, 50), Q, '12 Nov 23:50 – 13 Nov 00:05']],
    atMidnight: [[Date.UTC(2026, 10, 12, 23, 45), Q, '12 Nov 23:45 – 00:00']],
  },
  {
    zone: 'Europe/London', when: 'across 25 Oct, and in winter',
    // 6 hours from 18:00 UTC: 19:00 to 01:00 in summer time, 18:00 to midnight in winter
    past: [[Date.UTC(2026, 9, 24, 18), 6 * H, '24 Oct 19:00 – 25 Oct 01:00']],
    atMidnight: [[Date.UTC(2026, 10, 12, 18), 6 * H, '12 Nov 18:00 – 00:00']],
  },
  {
    zone: 'Asia/Kolkata', when: '+05:30',
    past: [
      [Date.UTC(2026, 10, 12, 18), H, '12 Nov 23:30 – 13 Nov 00:30'],
      [Date.UTC(2026, 10, 12, 18), 6 * H, '12 Nov 23:30 – 13 Nov 05:30'],
      // 6 hours from the time a chart asked for
      [Date.UTC(2026, 10, 12, 13), 6 * H, '12 Nov 18:30 – 13 Nov 00:30'],
    ],
    atMidnight: [[Date.UTC(2026, 10, 12, 18, 15), Q, '12 Nov 23:45 – 00:00']],
  },
  {
    zone: 'America/St_Johns', when: 'either side of 1 Nov',
    // An hour from 02:00 UTC is 23:30 to 00:30 at -02:30, and from 03:00 UTC at -03:30
    past: [
      [Date.UTC(2026, 10, 1, 2), H, '31 Oct 23:30 – 1 Nov 00:30'],
      [Date.UTC(2026, 10, 2, 3), H, '1 Nov 23:30 – 2 Nov 00:30'],
    ],
    atMidnight: [[Date.UTC(2026, 10, 2, 3, 15), Q, '1 Nov 23:45 – 00:00']],
  },
  {
    zone: 'America/New_York', when: 'across 1 Nov, and in winter',
    // 6 hours from midnight UTC: 20:00 in summer time to 01:00 in winter time, then 19:00 to 01:00
    past: [
      [Date.UTC(2026, 10, 1), 6 * H, '31 Oct 20:00 – 1 Nov 01:00'],
      [Date.UTC(2026, 10, 12), 6 * H, '11 Nov 19:00 – 12 Nov 01:00'],
    ],
    atMidnight: [[Date.UTC(2026, 10, 12, 4), H, '11 Nov 23:00 – 00:00']],
  },
])('a bucket under a day past local midnight, read in $zone, $when', ({ zone, past, atMidnight }) => {
  inZone(zone)
  /** A bucket's words: the tooltip's date line on its chart, the chart's live region on it, and the panel's header. */
  const words = ([start, step]: Spanned) => {
    const option = build({ series: [{ name: 'Errors', points: [[start, 5]] }], from: start, to: start + step, bucketMs: step, now: start + 2 * step })
    const html: string = option.tooltip.formatter([{ seriesId: 's0', seriesName: 'Errors', value: [start, 5], color: PALETTE.accent, axisValue: start }])
    const [bucket] = chartBuckets({ series: [], from: start, to: start + step, bucketMs: step })
    return {
      tooltip: /^<div[^>]*>([^<]*)<\/div>/.exec(html)?.[1],
      formatted: formatBucket(start, step),
      live: spanText(bucket!, bucket!, step),
      header: selectionText(start, start + step, step),
    }
  }
  /** The drill's words keep each date and time together, the en dash's spaces left to break. */
  const together = (tooltip: string) => tooltip.split(' – ').map(end => end.replace(/ /g, '\u00a0')).join(' – ')

  it('gives the end its date when it runs past midnight', () => {
    for (const bucket of past) {
      const tooltip = bucket[2]
      expect(words(bucket)).toEqual({ tooltip, formatted: tooltip, live: together(tooltip), header: together(tooltip) })
    }
  })

  it('keeps the short form for an end exactly at midnight', () => {
    for (const bucket of atMidnight) {
      const tooltip = bucket[2]
      expect(words(bucket)).toEqual({ tooltip, formatted: tooltip, live: together(tooltip), header: together(tooltip) })
    }
  })
})

/**
 * A span of 24 h or more dates its end only when the end's local date differs from the start's, at local midnight too:
 * London's 24 h from 01:00 on 25 Oct, the day the clocks go back (25 h long), reads "25 Oct 01:00 – 26 Oct 00:00 · 24 h",
 * never "25 Oct 01:00 – 00:00", and a range of readings from one local midnight to the next
 * "12 Nov 00:00 – 13 Nov 00:00 · 24 h". 24 h from 00:00 in that day of 25 h end on its own date, so the date isn't
 * repeated: "25 Oct 00:00 – 23:00 · 24 h", as before. The short "– 00:00" form is only for a span under 24 h that ends
 * at local midnight, and whole local days keep their days. In each zone: the tooltip's date line (one bucket), spaced
 * as it always is, the chart's live region and the panel's header with its length; for readings, the live region and
 * the band's label on a 30-day chart and on a chart of a day.
 * By time's strip, whose two ends aren't a span written with a dash, keeps its clock times as before (clockEnds,
 * clockOnly).
 */
type Long = { from: number; to: number; step: number; tooltip?: string; live: string; length: string; strip: [string, string] }
const nb = (s: string) => s.replace(/ /g, '\u00a0')
/** Readings every 6 h, picked from one local midnight [from] to the next [to]. */
type Midnights = { from: number; to: number }
describe.each<{ zone: string; dated: Long[]; oneDate: Long; readings: Midnights; ordinary: Long; under: Long; week: Long }>([
  {
    zone: 'Europe/London',
    dated: [
      // A day bucket of 25 Oct: 00:00 UTC is 01:00 in summer time, and 24 h on is midnight in winter time
      {
        from: Date.UTC(2026, 9, 25), to: Date.UTC(2026, 9, 26), step: DAY_MS, tooltip: '25 Oct 01:00 – 26 Oct 00:00',
        live: `${nb('25 Oct 01:00')} – ${nb('26 Oct 00:00')}`, length: nb('24 h'), strip: ['01:00', '00:00'],
      },
      // The same 24 hours of a 7-day chart's hours
      {
        from: Date.UTC(2026, 9, 25), to: Date.UTC(2026, 9, 26), step: H,
        live: `${nb('25 Oct 01:00')} – ${nb('26 Oct 00:00')}`, length: nb('24 h'), strip: ['01:00', '00:00'],
      },
    ],
    // 24 hours of a chart's hours from 00:00 on 25 Oct, in summer time, end at 23:00 that day, in winter time: one date
    oneDate: {
      from: Date.UTC(2026, 9, 24, 23), to: Date.UTC(2026, 9, 25, 23), step: H,
      live: `${nb('25 Oct 00:00')} – 23:00`, length: nb('24 h'), strip: ['00:00', '23:00'],
    },
    readings: { from: Date.UTC(2026, 10, 12), to: Date.UTC(2026, 10, 13) },
    ordinary: { from: Date.UTC(2026, 10, 12), to: Date.UTC(2026, 10, 13), step: DAY_MS, tooltip: '12 Nov', live: nb('12 Nov'), length: nb('24 h'), strip: ['00:00', '00:00'] },
    // From the second 01:00 that day, in winter time: 23 h by the clock, under 24 h, so the short form
    under: { from: Date.UTC(2026, 9, 25, 1), to: Date.UTC(2026, 9, 26), step: H, live: `${nb('25 Oct 01:00')} – 00:00`, length: nb('23 h'), strip: ['01:00', '00:00'] },
    week: { from: Date.UTC(2026, 10, 5), to: Date.UTC(2026, 10, 12), step: DAY_MS, live: `5 – ${nb('11 Nov')}`, length: nb('7 days'), strip: [nb('5 Nov 00:00'), nb('12 Nov 00:00')] },
  },
  {
    zone: 'America/St_Johns',
    // Summer time ends at 02:00 on 1 Nov, -02:30 to -03:30: 24 hours from the first 01:00 end at midnight
    dated: [{
      from: Date.UTC(2026, 10, 1, 3, 30), to: Date.UTC(2026, 10, 2, 3, 30), step: H,
      live: `${nb('1 Nov 01:00')} – ${nb('2 Nov 00:00')}`, length: nb('24 h'), strip: ['01:00', '00:00'],
    }],
    // 24 hours from 00:00 on 1 Nov, in summer time, end at 23:00 that day, in winter time: one date
    oneDate: {
      from: Date.UTC(2026, 10, 1, 2, 30), to: Date.UTC(2026, 10, 2, 2, 30), step: H,
      live: `${nb('1 Nov 00:00')} – 23:00`, length: nb('24 h'), strip: ['00:00', '23:00'],
    },
    readings: { from: Date.UTC(2026, 10, 12, 3, 30), to: Date.UTC(2026, 10, 13, 3, 30) },
    ordinary: { from: Date.UTC(2026, 10, 12, 3, 30), to: Date.UTC(2026, 10, 13, 3, 30), step: DAY_MS, tooltip: '12 Nov', live: nb('12 Nov'), length: nb('24 h'), strip: ['00:00', '00:00'] },
    under: { from: Date.UTC(2026, 10, 13, 1, 30), to: Date.UTC(2026, 10, 13, 3, 30), step: H, live: `${nb('12 Nov 22:00')} – 00:00`, length: nb('2 h'), strip: ['22:00', '00:00'] },
    week: { from: Date.UTC(2026, 10, 5, 3, 30), to: Date.UTC(2026, 10, 12, 3, 30), step: DAY_MS, live: `5 – ${nb('11 Nov')}`, length: nb('7 days'), strip: [nb('5 Nov 00:00'), nb('12 Nov 00:00')] },
  },
  {
    // No clock change: 24 h ending at local midnight is always a whole local day. London's day bucket of 25 Oct,
    // 05:30 to 05:30 here, already named both dates
    zone: 'Asia/Kolkata',
    dated: [{
      from: Date.UTC(2026, 9, 25), to: Date.UTC(2026, 9, 26), step: DAY_MS, tooltip: '25 Oct 05:30 – 26 Oct 05:30',
      live: `${nb('25 Oct 05:30')} – ${nb('26 Oct 05:30')}`, length: nb('24 h'), strip: [nb('25 Oct 05:30'), nb('26 Oct 05:30')],
    }],
    // No day of 25 h, so 24 h never end on their start's date: London's 24 hours from 00:00 on 25 Oct, 04:30 to 04:30
    // here, end on the next date and name it
    oneDate: {
      from: Date.UTC(2026, 9, 24, 23), to: Date.UTC(2026, 9, 25, 23), step: H,
      live: `${nb('25 Oct 04:30')} – ${nb('26 Oct 04:30')}`, length: nb('24 h'), strip: [nb('25 Oct 04:30'), nb('26 Oct 04:30')],
    },
    readings: { from: Date.UTC(2026, 10, 11, 18, 30), to: Date.UTC(2026, 10, 12, 18, 30) },
    ordinary: { from: Date.UTC(2026, 10, 11, 18, 30), to: Date.UTC(2026, 10, 12, 18, 30), step: DAY_MS, tooltip: '12 Nov', live: nb('12 Nov'), length: nb('24 h'), strip: ['00:00', '00:00'] },
    under: { from: Date.UTC(2026, 10, 12, 16, 30), to: Date.UTC(2026, 10, 12, 18, 30), step: H, live: `${nb('12 Nov 22:00')} – 00:00`, length: nb('2 h'), strip: ['22:00', '00:00'] },
    week: { from: Date.UTC(2026, 10, 4, 18, 30), to: Date.UTC(2026, 10, 11, 18, 30), step: DAY_MS, live: `5 – ${nb('11 Nov')}`, length: nb('7 days'), strip: [nb('5 Nov 00:00'), nb('12 Nov 00:00')] },
  },
])('a span of 24 h or more by its dates, read in $zone', ({ zone, dated, oneDate, readings, ordinary, under, week }) => {
  inZone(zone)
  /** The tooltip's date line (one bucket only), the live region, the panel's header and By time's strip's two ends. */
  const words = ({ from, to, step }: Long) => {
    const buckets = chartBuckets({ series: [], from, to, bucketMs: step })
    let tooltip: string | undefined
    if (to - from === step) {
      const option = build({ series: [{ name: 'Errors', points: [[from, 5]] }], from, to, bucketMs: step, now: to + step })
      const html: string = option.tooltip.formatter([{ seriesId: 's0', seriesName: 'Errors', value: [from, 5], color: PALETTE.accent, axisValue: from }])
      tooltip = /^<div[^>]*>([^<]*)<\/div>/.exec(html)?.[1]
    }
    return {
      tooltip,
      live: spanText(buckets[0]!, buckets[buckets.length - 1]!, step),
      header: `${selectionText(from, to, step)} ·\u00a0${selectionLength(from, to, step)}`,
      strip: clockEnds(from, to, 'HH:mm', { clockOnly: true }),
    }
  }
  const expected = (s: Long) => ({ tooltip: s.tooltip, live: s.live, header: `${s.live} ·\u00a0${s.length}`, strip: s.strip })

  it('names both dates of a span of 24 h or more ending on a later local date, its end at local midnight too, never the short form', () => {
    for (const span of dated) {
      expect(span.to - span.from).toBe(DAY_MS)
      expect(words(span)).toEqual(expected(span))
    }
  })

  it('dates the end of 24 h only when its local date differs from the start’s: "25 Oct 00:00 – 23:00 · 24 h" in a day of 25 h', () => {
    expect(oneDate.to - oneDate.from).toBe(DAY_MS)
    expect(words(oneDate)).toEqual(expected(oneDate))
  })

  it('names both dates of a range of readings from one local midnight to the next: "12 Nov 00:00 – 13 Nov 00:00 · 24 h"', () => {
    const { from, to } = readings
    const step = 6 * H
    const points: [number, number][] = []
    for (let t = from - 30 * DAY_MS; t <= to + step; t += step) points.push([t, 1])
    const buckets = chartBuckets({ series: [{ name: 'Budget left', points }], from: from - 30 * DAY_MS, to: to + step, bucketMs: step, readings: true })
    const first = buckets.find(b => b.to === from + step)
    const last = buckets.find(b => b.to === to)
    expect([first?.from, last?.to]).toEqual([from, to])
    const live = `${nb('12 Nov 00:00')} – ${nb('13 Nov 00:00')}`
    expect(spanText(first!, last!, step, true)).toBe(live)
    // The band's label on a 30-day chart, and on a chart of a day, whose clock times alone would otherwise say the day
    expect(rangeLabel(first!, last!, step, true, 30 * DAY_MS + step)).toBe(`${live} ·\u00a0${nb('24 h')}`)
    expect(rangeLabel(first!, last!, step, true, DAY_MS)).toBe(`${live} ·\u00a0${nb('24 h')}`)
  })

  it('keeps the short form for a span under 24 h ending at local midnight', () => {
    expect(under.to - under.from).toBeLessThan(DAY_MS)
    expect(words(under)).toEqual(expected(under))
  })

  it('keeps whole local days by their days: a day, "12 Nov · 24 h", and a week, "5 – 11 Nov · 7 days"', () => {
    expect(words(ordinary)).toEqual(expected(ordinary))
    expect(words(week)).toEqual(expected(week))
  })
})
