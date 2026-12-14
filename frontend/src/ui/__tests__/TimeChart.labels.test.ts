// Where ECharts draws every label's words, from the chart's option: drawn to an SVG string with its server-side
// renderer, as jsdom has no canvas, and measured the way ECharts measured them to lay them out: each line of words with
// the room ECharts gives it above and below the letters. No two may meet, and no line may run through a line's end
// figure, but one drawn before it where its words are stroked round with a halo, which hides the line under them. No
// plotted line, a series', may run through the target's words where the other side of their line has room for them.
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
  /** Where it comes in drawing order, among the words and the lines. */
  order: number
  /** Stroked round in the plot's background colour before it's filled. */
  halo: boolean
}

/** A straight piece of a drawn line, in the chart's pixels. */
interface Piece {
  x1: number
  y1: number
  x2: number
  y2: number
  order: number
  /** A series' line, drawn 1.5 px wide: the marks' lines are 1 px. */
  plotted: boolean
  dashed: boolean
}

/**
 * The words and the lines, in the order they're drawn. Not the hatch's pattern, which draws nothing here, and which the
 * server-side renderer writes with attributes that have no values, so the drawing wouldn't read as XML with it.
 */
const drawnOf = (svg: string) =>
  [...new DOMParser().parseFromString(svg.replace(/<pattern\b[\s\S]*?<\/pattern>/g, ''), 'image/svg+xml').querySelectorAll('text, path')]

/** Each label's words as drawn, in the chart's pixels. */
function wordsOf(svg: string): Words[] {
  return drawnOf(svg).flatMap((e, order) => {
    if (e.tagName !== 'text') return []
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
    const halo = e.getAttribute('stroke') === PALETTE.surface && Number(e.getAttribute('stroke-width') ?? 0) > 0 && e.getAttribute('paint-order') === 'stroke'
    return [{ text, left, right: left + width, top: y - size / 2, bottom: y + size / 2, order, halo }]
  })
}

/**
 * The chart's lines as drawn, piece by piece: its series and the target's, deploys' and other lines. Not the grid's faint
 * lines, nor a line drawn unseen, nor a shape's outline.
 */
function linesOf(svg: string): Piece[] {
  return drawnOf(svg).flatMap((e, order) => {
    const stroke = e.getAttribute('stroke')
    if (e.tagName !== 'path' || e.getAttribute('fill') !== 'none' || !stroke || stroke === 'none' || stroke === PALETTE.line) return []
    if (Number(e.getAttribute('stroke-opacity') ?? 1) === 0) return []
    const d = e.getAttribute('d') ?? ''
    if (e.getAttribute('transform') || /[^ML\d\s.,e-]/.test(d)) throw new Error(`a line not drawn in absolute moves: ${d}`)
    const pieces: Piece[] = []
    const plotted = e.getAttribute('stroke-width') === '1.5'
    const dashed = e.hasAttribute('stroke-dasharray')
    let at: [number, number] | null = null
    for (const [, cmd, x, y] of d.matchAll(/([ML])\s*(-?[\d.]+(?:e-?\d+)?)[ ,](-?[\d.]+(?:e-?\d+)?)/g)) {
      const to: [number, number] = [Number(x), Number(y)]
      if (cmd === 'L' && at) pieces.push({ x1: at[0], y1: at[1], x2: to[0], y2: to[1], order, plotted, dashed })
      at = to
    }
    return pieces
  })
}

/** A piece of line runs through the words: some of it lies inside their box, not just on its edge. */
function runsThrough(w: Words, p: Piece): boolean {
  let t0 = 0
  let t1 = 1
  const dx = p.x2 - p.x1
  const dy = p.y2 - p.y1
  for (const [q, r] of [
    [-dx, p.x1 - w.left],
    [dx, w.right - p.x1],
    [-dy, p.y1 - w.top],
    [dy, w.bottom - p.y1],
  ] as const) {
    if (q === 0) {
      if (r <= 0) return false
    } else if (q < 0) t0 = Math.max(t0, r / q)
    else t1 = Math.min(t1, r / q)
  }
  return t0 < t1
}

/** Each line that runs through the figure's words, but one drawn before them where their halo hides it. */
function linesThrough(svg: string, figure: string): string[] {
  const words = wordsOf(svg).filter(w => w.text === figure)
  if (words.length !== 1) throw new Error(`"${figure}" drawn ${words.length} times`)
  const [w] = words as [Words]
  return linesOf(svg)
    .filter(p => !(w.halo && p.order < w.order) && runsThrough(w, p))
    .map(p => `a line from (${p.x1}, ${p.y1}) to (${p.x2}, ${p.y2}) through "${figure}"`)
}

const meet = (a: Words, b: Words) => a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom

/**
 * Each plotted line that runs through the target's words, halo or not, where the other side of their line, as far from
 * it, has room for them: no plotted line through it, and no other words within 6 px across or 4 px down, the least room
 * the chart keeps between them and other words, give or take how it measures them.
 */
function plottedThroughTarget(svg: string, label: string): string[] {
  const words = wordsOf(svg)
  const own = words.filter(w => w.text === label)
  if (own.length !== 1) throw new Error(`"${label}" drawn ${own.length} times`)
  const [w] = own as [Words]
  const pieces = linesOf(svg)
  const plotted = pieces.filter(p => p.plotted)
  const through = plotted.filter(p => runsThrough(w, p))
  if (!through.length) return []
  // Their line: the dashed mark line nearest them
  const middle = (w.top + w.bottom) / 2
  const marks = pieces.filter(p => p.dashed && !p.plotted && p.y1 === p.y2)
  const line = marks.reduce<Piece | null>((a, p) => (a && Math.abs(a.y1 - middle) <= Math.abs(p.y1 - middle) ? a : p), null)
  if (!line) throw new Error(`no line for "${label}"`)
  const other: Words = { ...w, top: 2 * line.y1 - w.bottom, bottom: 2 * line.y1 - w.top }
  const near: Words = { ...other, left: other.left - 6, right: other.right + 6, top: other.top - 4, bottom: other.bottom + 4 }
  if (plotted.some(p => runsThrough(other, p)) || words.some(o => o !== w && meet(near, o))) return []
  return through.map(p => `a plotted line from (${p.x1}, ${p.y1}) to (${p.x2}, ${p.y2}) through "${label}", the other side of its line clear`)
}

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
  // figure at the line's end and "At risk at 20% or less" on its line, at its start
  const budget = (left: number, target = 0.2, first = 0.6, gap = false): TimeChartData => ({
    readings: true,
    from: T0,
    to: T0 + 29 * DAY,
    bucketMs: DAY,
    now: T0 + 100 * DAY,
    series: [
      {
        name: 'Budget left',
        // With a gap, no readings from day 9 to day 14
        points: Array.from({ length: 30 }, (_, i): [number, number] => [T0 + i * DAY, i < 26 ? first : left]).filter((_, i) => !gap || i < 9 || i > 14),
        endLabel: formatBudgetLeft(left),
      },
    ],
    target: { value: target, label: `At risk at ${Math.round(target * 100)}% or less` },
    yMin: 0,
    yMax: 1,
    yInterval: 0.25,
  })

  for (const [width, height, target] of [
    [600, 190, 0.2],
    [360, 190, 0.2],
    [1100, 190, 0.2],
    [600, 190, 0.25],
  ] as const) {
    it(`on the Error budget chart, ${width} px wide, on a ${target * 100}% line, with the budget anywhere from 0 to 100% left`, () => {
      const found: string[] = []
      const label = `At risk at ${target * 100}% or less`
      // Every whole per cent, and every 0.5% from 5% to 35%, round the line
      const lefts = [...new Set([...Array.from({ length: 101 }, (_, i) => i * 10), ...Array.from({ length: 61 }, (_, i) => 50 + i * 5)])].sort((x, y) => x - y)
      for (const tenths of lefts) {
        const data = budget(tenths / 1000, target)
        const svg = draw(data, width, height)
        const words = wordsOf(svg)
        expect(words.map(w => w.text)).toContain(label)
        for (const o of overlaps(words)) found.push(`${(tenths / 10).toFixed(1)}%: ${o}`)
        for (const o of linesThrough(svg, data.series[0]!.endLabel!)) found.push(`${(tenths / 10).toFixed(1)}%: ${o}`)
        for (const o of plottedThroughTarget(svg, label)) found.push(`${(tenths / 10).toFixed(1)}%: ${o}`)
      }
      expect(found).toEqual([])
    }, SWEEP_MS)
  }

  for (const left of [0.13, 0.104, 0.211]) {
    it(`on the Error budget chart, ending at ${formatBudgetLeft(left)} left, with the budget starting anywhere from 0 to 100% left, and a gap named "No data"`, () => {
      const found: string[] = []
      const label = 'At risk at 20% or less'
      // Every whole per cent, and every 0.5% from 5% to 35%, round the line
      const firsts = [...new Set([...Array.from({ length: 101 }, (_, i) => i * 10), ...Array.from({ length: 61 }, (_, i) => 50 + i * 5)])].sort((x, y) => x - y)
      for (const tenths of firsts) {
        const data = budget(left, 0.2, tenths / 1000, true)
        const svg = draw(data, 600, 190)
        const words = wordsOf(svg)
        expect(words.map(w => w.text)).toEqual(expect.arrayContaining([label, 'No data']))
        for (const o of overlaps(words)) found.push(`${(tenths / 10).toFixed(1)}%: ${o}`)
        for (const o of linesThrough(svg, data.series[0]!.endLabel!)) found.push(`${(tenths / 10).toFixed(1)}%: ${o}`)
        for (const o of plottedThroughTarget(svg, label)) found.push(`${(tenths / 10).toFixed(1)}%: ${o}`)
      }
      expect(found).toEqual([])
    }, SWEEP_MS)
  }

  it('finds a plotted line through the target’s words, halo or not, where the other side of their line has room', () => {
    // "At risk at 20% or less" above its line at 139.5, at the plot's start, and a budget line at 125.2 across it
    const svg = (budgetY: number, extra = '') =>
      `<svg><path d="M41.4 139.5L581.1 139.5" fill="none" stroke="${PALETTE.text3}" stroke-dasharray="4,2"/>` +
      `<path d="M41.4 ${budgetY}L581.1 ${budgetY}" fill="none" stroke="${PALETTE.accent}" stroke-width="1.5"/>` +
      `<text dominant-baseline="central" text-anchor="start" style="font-size:11px" x="2" y="-6.5" transform="translate(46.4 134.1)" fill="${PALETTE.text3}"` +
      ` stroke="${PALETTE.surface}" stroke-width="5" paint-order="stroke">At risk at 20% or less</text>${extra}</svg>`
    const label = 'At risk at 20% or less'
    expect(plottedThroughTarget(svg(125.2), label)).toEqual([
      'a plotted line from (41.4, 125.2) to (581.1, 125.2) through "At risk at 20% or less", the other side of its line clear',
    ])
    // Clear of it, beside the words
    expect(plottedThroughTarget(svg(119), label)).toEqual([])
    // A deploy's line, a mark, isn't plotted
    expect(plottedThroughTarget(svg(119, `<path d="M60 27.5L60 167" fill="none" stroke="${PALETTE.accent}" stroke-opacity="0.8"/>`), label)).toEqual([])
    // The other side has a plotted line through it too, or other words in it
    const under = `<path d="M41.4 152L581.1 152" fill="none" stroke="${PALETTE.text}" stroke-width="1.5"/>`
    expect(plottedThroughTarget(svg(125.2, under), label)).toEqual([])
    const words = `<text dominant-baseline="central" text-anchor="start" style="font-size:11px" transform="translate(60 150)" fill="${PALETTE.text}">No data</text>`
    expect(plottedThroughTarget(svg(125.2, words), label)).toEqual([])
  })

  it('finds a line through a figure’s words, and none under its halo', () => {
    // 13% under a 20% line, drawn as the figure was before it moved: the target's line across its words
    const svg = (halo: boolean) =>
      `<svg><path d="M36.6 137.5L584 137.5" fill="none" stroke="${PALETTE.text3}"/><path d="M36.6 129.5L584 129.5" fill="none" stroke="${PALETTE.line}"/>` +
      `<text dominant-baseline="central" text-anchor="end" style="font-size:11px" y="-5.5" transform="translate(592 143.565)" fill="${PALETTE.text}"` +
      `${halo ? ` stroke="${PALETTE.surface}" stroke-width="5" paint-order="stroke"` : ''}>13.0%</text></svg>`
    expect(linesThrough(svg(false), '13.0%')).toEqual(['a line from (36.6, 137.5) to (584, 137.5) through "13.0%"'])
    expect(linesThrough(svg(true), '13.0%')).toEqual([])
    // A line drawn over the words runs through them, halo or not
    const over = svg(true).replace('</svg>', `<path d="M36.6 137.5L584 137.5" fill="none" stroke="${PALETTE.accent}"/></svg>`)
    expect(linesThrough(over, '13.0%')).toEqual(['a line from (36.6, 137.5) to (584, 137.5) through "13.0%"'])
  })

  // An SLI just above its target, with a cluster of deploys near the plot's right end, the target's line anywhere from
  // the plot's top down
  const sli = (target: number, gap = false): TimeChartData => ({
    from: T0,
    to: T0 + 90 * DAY,
    bucketMs: DAY,
    now: T0 + 1000 * DAY,
    // With a gap, no points from day 71 to day 84
    series: [{ name: 'SLI', points: Array.from({ length: 90 }, (_, i): [number, number] => [T0 + i * DAY, 99.95]).filter((_, i) => !gap || i <= 70 || i >= 85) }],
    target: { value: target, label: `Target ${target.toFixed(2)}%` },
    deploys: [80, 81.5, 83, 85, 87, 89].map((d, i) => ({ at: T0 + d * DAY, label: ['0.9.2', '0.9.3', '0.10.0', '0.9.3', '0.10.1', '1.0.0'][i]! })),
    yMin: 99,
    yMax: 100,
  })

  for (const gap of [false, true]) {
    it(`on an SLI chart with deploys${gap ? ' and a gap named "No data" near its right end' : ''}, the target’s line anywhere from the plot’s top down`, () => {
      const found: string[] = []
      for (let hundredths = 9900; hundredths <= 9999; hundredths += 1) {
        const target = hundredths / 100
        const svg = draw(sli(target, gap), 720, 190)
        const words = wordsOf(svg)
        if (gap) expect(words.map(w => w.text)).toContain('No data')
        for (const o of overlaps(words)) found.push(`${target.toFixed(2)}: ${o}`)
        for (const o of plottedThroughTarget(svg, `Target ${target.toFixed(2)}%`)) found.push(`${target.toFixed(2)}: ${o}`)
      }
      expect(found).toEqual([])
    }, SWEEP_MS)
  }
})
