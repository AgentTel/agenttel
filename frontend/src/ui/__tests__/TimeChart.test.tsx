import { afterEach, describe, it, expect, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type { CSSProperties } from 'react'
import { ThemeProvider, useTheme } from '@/contexts/ThemeContext'
import { TimeChart, buildTimeChartOption, clearLineLabels, gapRanges, hasChartData, yBounds, type ChartPalette, type ChartPoint, type TimeChartData, tickCount } from '../TimeChart'

// The chart itself draws on a canvas jsdom doesn't have: capture the option instead
const charts = vi.hoisted(() => ({ options: [] as unknown[] }))
vi.mock('echarts-for-react/lib/core', () => ({
  default: ({ option, style }: { option: unknown; style: CSSProperties }) => {
    charts.options.push(option)
    return <div data-testid="echarts" style={style} />
  },
}))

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
    expect(areas(option)).toEqual([
      [at(-5), at(0)],
      [at(3), at(6)],
      [at(8), at(12)],
    ])
    expect(option.series[0].markArea.silent).toBe(true)
    expect(option.series[0].markArea.itemStyle.color).toMatchObject({ repeat: 'repeat' })
    expect(option.series[0].markArea.itemStyle.color.image).toMatch(/^data:image\/svg\+xml/)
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

  it('puts the marks on one series only', () => {
    const option = build({
      series: [
        { name: 'p99', points: points(range(0, 24)) },
        { name: 'p50', points: points(range(0, 24)) },
      ],
      target: { value: 300, label: 'Target 300 ms' },
    })
    expect(option.series.filter((s: any) => s.markLine)).toHaveLength(1)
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
