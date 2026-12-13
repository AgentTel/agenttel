// What ECharts draws from the chart's option, and in what order: drawn to an SVG string with its server-side renderer,
// as jsdom has no canvas. Later elements paint over earlier ones.
import { describe, expect, it } from 'vitest'
import { SVGRenderer } from 'echarts/renderers'
import { echarts } from '@/lib/echarts-setup'
import { buildTimeChartOption, type ChartPalette, type TimeChartData } from '../TimeChart'

echarts.use([SVGRenderer])
// No canvas to measure words on: about 0.6 of the font size a character
echarts.setPlatformAPI({
  measureText: (text: string, font?: string) => ({ width: text.length * Number(/(\d+)px/.exec(font ?? '')?.[1] ?? 12) * 0.6 }),
} as Parameters<typeof echarts.setPlatformAPI>[0])

const PALETTE: ChartPalette = {
  accent: '#2f5bea',
  ok: '#1f9d55',
  warn: '#c27c0e',
  bad: '#d23c3c',
  text: '#14171c',
  text3: '#626a77',
  line: '#e3e6eb',
  surface: '#fefefe',
  hatch: '#eef0f3',
  nodata: '#c9ced6',
}
const DAY = 86_400_000
const T0 = Date.UTC(2026, 0, 1)

function draw(data: TimeChartData, width = 600, height = 190): Element[] {
  const chart = echarts.init(null, undefined, { renderer: 'svg', ssr: true, width, height })
  try {
    chart.setOption(buildTimeChartOption(data, PALETTE, { widthPx: width, heightPx: height }))
    return [...new DOMParser().parseFromString(chart.renderToSVGString(), 'image/svg+xml').querySelectorAll('*')]
  } finally {
    chart.dispose()
  }
}

/** Where each thing is in paint order. */
function order(all: Element[]) {
  const stroke = (e: Element) => e.tagName === 'path' && e.getAttribute('stroke') === PALETTE.accent && e.getAttribute('fill') === 'none'
  const vertical = (e: Element) => /^M(\S+) \S+L\1 \S+$/.test(e.getAttribute('d') ?? '')
  return {
    // The box behind the target's words
    box: all.findIndex(e => e.getAttribute('fill') === PALETTE.surface),
    // The series' line, many points long
    line: all.findIndex(e => stroke(e) && !vertical(e) && (e.getAttribute('d') ?? '').split('L').length > 10),
    deploys: all.flatMap((e, i) => (stroke(e) && vertical(e) ? [i] : [])),
  }
}

describe('what the chart draws over what', () => {
  // An SLI just above its target at the right end, where the target's label is, a deploy crossing it
  const sli: TimeChartData = {
    from: T0,
    to: T0 + 30 * DAY,
    bucketMs: DAY,
    now: T0 + 100 * DAY,
    series: [{ name: 'SLI', points: Array.from({ length: 30 }, (_, i): [number, number] => [T0 + i * DAY, i < 26 ? 99.6 : 99.04]) }],
    target: { value: 99, label: 'Target 99.00%' },
    deploys: [{ at: T0 + 29.5 * DAY, label: '1.0.0' }],
  }

  it('draws the series over the target’s label, so its box hides none of the newest values', () => {
    const at = order(draw(sli))
    expect(at.box).toBeGreaterThan(-1)
    expect(at.line).toBeGreaterThan(at.box)
  })

  it('draws the target’s label over the deploys’ lines, so a line crossing it doesn’t run through the words', () => {
    const at = order(draw(sli))
    expect(at.deploys).toHaveLength(1)
    expect(at.box).toBeGreaterThan(at.deploys[0]!)
  })

  it('draws a budget line just above its "at risk" line over that line’s label', () => {
    const at = order(
      draw({
        readings: true,
        from: T0,
        to: T0 + 29 * DAY,
        bucketMs: DAY,
        now: T0 + 100 * DAY,
        series: [{ name: 'Budget left', points: Array.from({ length: 30 }, (_, i): [number, number] => [T0 + i * DAY, i < 26 ? 0.6 : 0.24]), endLabel: '24%' }],
        target: { value: 0.2, label: 'At risk under 20%' },
        yMin: 0,
        yMax: 1,
        yInterval: 0.25,
      }),
    )
    expect(at.line).toBeGreaterThan(at.box)
  })
})
