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
    // The target's words, where they show: drawn in a colour
    words: all.flatMap((e, i) => (e.tagName === 'text' && /^Target /.test(e.textContent ?? '') && visibleFill(e) ? [i] : [])),
  }
}

/** The corners of a box drawn as "M x y l dx dy ... Z". */
function outline(d: string): [number, number][] {
  const steps = [...d.matchAll(/([Ml])\s*(-?[\d.]+)[ ,](-?[\d.]+)/g)]
  const corners: [number, number][] = []
  for (const [, op, a, b] of steps) {
    const last = corners[corners.length - 1] ?? [0, 0]
    corners.push(op === 'M' ? [Number(a), Number(b)] : [last[0] + Number(a), last[1] + Number(b)])
  }
  return corners
}

function visibleFill(e: Element): boolean {
  const fill = e.getAttribute('fill')
  return fill != null && fill !== 'none' && fill !== 'transparent' && Number(e.getAttribute('fill-opacity') ?? 1) > 0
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

  it('draws the target’s words over the series, once, with a 2 to 3 px halo in the plot’s background colour', () => {
    const all = draw(sli)
    const at = order(all)
    expect(at.words).toHaveLength(1)
    expect(at.words[0]).toBeGreaterThan(at.line)
    const words = all[at.words[0]!]!
    expect(words.getAttribute('fill')).toBe(PALETTE.text3)
    expect(words.getAttribute('stroke')).toBe(PALETTE.surface)
    // Stroked before it's filled, so half the stroke shows outside the letters
    expect(words.getAttribute('paint-order')).toBe('stroke')
    const halo = Number(words.getAttribute('stroke-width')) / 2
    expect(halo).toBeGreaterThanOrEqual(2)
    expect(halo).toBeLessThanOrEqual(3)
  })

  it('draws the target’s words on their box', () => {
    const all = draw(sli)
    const at = order(all)
    const box = all[at.box]!
    const words = all[at.words[0]!]!
    // Both placed from the same point, the box's corners and the words' anchor from there
    expect(words.getAttribute('transform')).toBe(box.getAttribute('transform'))
    const corners = outline(box.getAttribute('d') ?? '')
    const x = Number(words.getAttribute('x') ?? 0)
    const y = Number(words.getAttribute('y') ?? 0)
    expect(x).toBeGreaterThanOrEqual(Math.min(...corners.map(c => c[0])))
    expect(x).toBeLessThanOrEqual(Math.max(...corners.map(c => c[0])))
    expect(y).toBeGreaterThanOrEqual(Math.min(...corners.map(c => c[1])))
    expect(y).toBeLessThanOrEqual(Math.max(...corners.map(c => c[1])))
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
