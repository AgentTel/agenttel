// Where ECharts draws every label's words, from the chart's option: drawn to an SVG string with its server-side
// renderer, as jsdom has no canvas, and measured the way ECharts measured them to lay them out: each line of words with
// the room ECharts gives it above and below the letters. No two may meet.
import { describe, expect, it } from 'vitest'
import { SVGRenderer } from 'echarts/renderers'
import { echarts } from '@/lib/echarts-setup'
import { formatBudgetLeft } from '@/lib/format'
import { buildTimeChartOption, type ChartPalette, type TimeChartData } from '../TimeChart'

echarts.use([SVGRenderer])
// No canvas to measure words on: about 0.6 of the font size a character, and a line as tall as the font, as a
// browser's is ('国' is how ECharts measures a line)
const fontPx = (font?: string) => Number(/(\d+)px/.exec(font ?? '')?.[1] ?? 12)
echarts.setPlatformAPI({
  measureText: (text: string, font?: string) => ({ width: text === '国' ? fontPx(font) : text.length * fontPx(font) * 0.6 }),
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
// Each sweep draws the chart a few hundred times, twice each
const SWEEP_MS = 60_000

interface Words {
  text: string
  left: number
  right: number
  top: number
  bottom: number
}

/** Each label's words as drawn, in the chart's pixels. */
function wordsOf(svg: string): Words[] {
  const all = [...new DOMParser().parseFromString(svg, 'image/svg+xml').querySelectorAll('text')]
  return all.flatMap(e => {
    const fill = e.getAttribute('fill')
    if (fill == null || fill === 'none' || fill === 'transparent' || Number(e.getAttribute('fill-opacity') ?? 1) === 0) return []
    const transform = e.getAttribute('transform') ?? ''
    const moved = /^translate\((-?[\d.]+)[ ,](-?[\d.]+)\)$/.exec(transform) ?? /^matrix\(1[ ,]0[ ,]0[ ,]1[ ,](-?[\d.]+)[ ,](-?[\d.]+)\)$/.exec(transform)
    if (transform && !moved) throw new Error(`words turned or scaled: ${transform}`)
    if (e.getAttribute('dominant-baseline') !== 'central') throw new Error(`words not placed by their middle: ${e.textContent}`)
    const size = fontPx(e.getAttribute('style') ?? '')
    const text = e.textContent ?? ''
    const width = text.length * size * 0.6
    const x = Number(e.getAttribute('x') ?? 0) + Number(moved?.[1] ?? 0)
    const y = Number(e.getAttribute('y') ?? 0) + Number(moved?.[2] ?? 0)
    const anchor = e.getAttribute('text-anchor') ?? 'start'
    const left = anchor === 'end' ? x - width : anchor === 'middle' ? x - width / 2 : x
    return [{ text, left, right: left + width, top: y - size / 2, bottom: y + size / 2 }]
  })
}

const meet = (a: Words, b: Words) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom

/** Every two labels whose words meet. */
function overlaps(words: Words[]): string[] {
  const found: string[] = []
  words.forEach((a, i) => words.slice(i + 1).forEach(b => meet(a, b) && found.push(`"${a.text}" and "${b.text}"`)))
  return found
}

/**
 * The chart drawn as the page draws it: once, then again with where its plot and its target's line were drawn, as the
 * chart measures them after each draw.
 */
function draw(data: TimeChartData, width: number, height: number): string {
  const chart = echarts.init(null, undefined, { renderer: 'svg', ssr: true, width, height })
  try {
    chart.setOption(buildTimeChartOption(data, PALETTE, { widthPx: width, heightPx: height }))
    const from = Number(data.from)
    const to = Number(data.to)
    const left = chart.convertToPixel({ xAxisIndex: 0 }, from)
    const right = chart.convertToPixel({ xAxisIndex: 0 }, to)
    const top = data.deploys?.length ? 22 : 12
    const targetDepthPx = data.target ? chart.convertToPixel({ yAxisIndex: 0 }, data.target.value) - top : undefined
    chart.setOption(
      buildTimeChartOption(data, PALETTE, { widthPx: width, heightPx: height, plotInsetPx: width - (right - left), targetDepthPx }),
      { notMerge: true },
    )
    return chart.renderToSVGString()
  } finally {
    chart.dispose()
  }
}

describe('no label’s words meet another’s', () => {
  // The Error budget chart: 30 days of readings, the budget falling to its last reading in the last few days, its
  // figure at the line's end and "At risk under 20%" on its line
  const budget = (left: number): TimeChartData => ({
    readings: true,
    from: T0,
    to: T0 + 29 * DAY,
    bucketMs: DAY,
    now: T0 + 100 * DAY,
    series: [
      {
        name: 'Budget left',
        points: Array.from({ length: 30 }, (_, i): [number, number] => [T0 + i * DAY, i < 26 ? 0.6 : left]),
        endLabel: formatBudgetLeft(left),
      },
    ],
    target: { value: 0.2, label: 'At risk under 20%' },
    yMin: 0,
    yMax: 1,
    yInterval: 0.25,
  })

  for (const [width, height] of [
    [600, 190],
    [360, 190],
    [1100, 190],
  ] as const) {
    it(`on the Error budget chart, ${width} px wide, with the budget anywhere from 0 to 100% left`, () => {
      const found: string[] = []
      // Every whole per cent, and every 0.5% from 5% to 35%, round the line
      const lefts = [...new Set([...Array.from({ length: 101 }, (_, i) => i * 10), ...Array.from({ length: 61 }, (_, i) => 50 + i * 5)])].sort((x, y) => x - y)
      for (const tenths of lefts) {
        const words = wordsOf(draw(budget(tenths / 1000), width, height))
        expect(words.map(w => w.text)).toContain('At risk under 20%')
        for (const o of overlaps(words)) found.push(`${(tenths / 10).toFixed(1)}%: ${o}`)
      }
      expect(found).toEqual([])
    }, SWEEP_MS)
  }

  // An SLI just above its target, with a cluster of deploys near the plot's right end, the target's line anywhere from
  // the plot's top down
  const sli = (target: number): TimeChartData => ({
    from: T0,
    to: T0 + 90 * DAY,
    bucketMs: DAY,
    now: T0 + 1000 * DAY,
    series: [{ name: 'SLI', points: Array.from({ length: 90 }, (_, i): [number, number] => [T0 + i * DAY, 99.95]) }],
    target: { value: target, label: `Target ${target.toFixed(2)}%` },
    deploys: [80, 81.5, 83, 85, 87, 89].map((d, i) => ({ at: T0 + d * DAY, label: ['0.9.2', '0.9.3', '0.10.0', '0.9.3', '0.10.1', '1.0.0'][i]! })),
    yMin: 99,
    yMax: 100,
  })

  it('on an SLI chart with deploys, the target’s line anywhere from the plot’s top down', () => {
    const found: string[] = []
    for (let hundredths = 9900; hundredths <= 9999; hundredths += 1) {
      for (const o of overlaps(wordsOf(draw(sli(hundredths / 100), 720, 190)))) found.push(`${(hundredths / 100).toFixed(2)}: ${o}`)
    }
    expect(found).toEqual([])
  }, SWEEP_MS)
})
