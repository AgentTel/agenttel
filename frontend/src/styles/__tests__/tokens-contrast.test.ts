import { describe, it, expect } from 'vitest'
import css from '../tokens.css?raw'

/**
 * Every text token passes WCAG AA (4.5:1) on the surfaces it sits on, and every
 * status fill passes 3:1 against a card, in both themes. The design system page
 * showed the same ratios live; this keeps them true as tokens change.
 */
function block(selector: string): Record<string, string> {
  const start = css.indexOf(`${selector} {`)
  const body = css.slice(start, css.indexOf('\n}', start))
  return Object.fromEntries([...body.matchAll(/--([\w-]+):\s*(#[0-9a-fA-F]{6}|\d+ \d+ \d+);/g)].map(m => [m[1]!, m[2]!]))
}
const light = block(':root')
const dark = { ...light, ...block('.dark') }

function rgb(value: string): number[] {
  if (value.startsWith('#')) return [1, 3, 5].map(i => parseInt(value.slice(i, i + 2), 16))
  return value.split(' ').map(Number)
}
function luminance(value: string): number {
  return rgb(value)
    .map(v => v / 255)
    .map(v => (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4))
    .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i]!, 0)
}
function ratio(a: string, b: string): number {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x)
  return (hi! + 0.05) / (lo! + 0.05)
}

const WHITE = '#ffffff'
const PAIRS: [fg: string, bg: string, min: number][] = [
  ...['text', 'text-2', 'text-3'].flatMap(t => ['bg', 'surface', 'surface-2'].map(s => [t, s, 4.5] as [string, string, number])),
  ...['ok', 'warn', 'bad', 'wu', 'fe'].flatMap(k => [[`${k}-text`, `${k}-soft`, 4.5], [`${k}-text`, 'surface', 4.5], [k, 'surface', 3]] as [string, string, number][]),
  ['accent-text', 'surface', 4.5],
  ['accent-text', 'bg', 4.5],
  ['accent-text', 'accent-soft', 4.5],
  ['accent-text', 'accent-soft-hover', 4.5],
  ['accent', 'surface', 3],
  ['on-accent', 'accent', 4.5],
  ['tip-text', 'tip', 4.5],
  ['p-text-600', 'surface', 4.5],
  ['p-text-700', 'surface', 4.5],
]

describe.each([['light', light], ['dark', dark]] as const)('tokens in %s', (_name, tokens) => {
  it.each(PAIRS)('%s on %s is at least %s:1', (fg, bg, min) => {
    expect(ratio(tokens[fg]!, tokens[bg]!)).toBeGreaterThanOrEqual(min)
  })

  it.each(['accent-solid', 'p-fill-600', 'p-fill-700'])('white text on %s is at least 4.5:1', fill => {
    expect(ratio(WHITE, tokens[fill]!)).toBeGreaterThanOrEqual(4.5)
  })
})
