import { describe, it, expect } from 'vitest'
import baseline from './raw-palette-baseline.json'

/**
 * Screens use the design tokens (tokens.css: bg-surface, text-text-2, text-ok-text,
 * border-line, …), never a palette shade like text-red-600, so that green, amber and
 * red keep meaning SLO state (design system DS1). Screens from before the design
 * system are listed in raw-palette-baseline.json with their count. The baseline only
 * shrinks: no file may add raw colours, and a rebuilt screen lowers or deletes its entry.
 */
const sources = import.meta.glob('../../**/*.{ts,tsx}', { query: '?raw', import: 'default', eager: true }) as Record<string, string>
const isTest = (path: string) => /__tests__|\.test\.|\/test\//.test(path)

const RAW = /(?<![\w-])(?:[a-z]+:)*(?:text|bg|border|ring|fill|stroke|from|via|to|outline|divide|placeholder|decoration|caret|accent|shadow|ring-offset)-(?:red|green|amber|yellow|blue|gray|slate|zinc|neutral|stone|emerald|orange|purple|indigo|rose|sky|teal|cyan|lime|violet|fuchsia|pink)-\d{2,3}(?![\w-])/g

function countsNow(): Record<string, number> {
  const out: Record<string, number> = {}
  for (const [path, code] of Object.entries(sources)) {
    if (isTest(path)) continue
    const n = code.match(RAW)?.length ?? 0
    if (n) out[path.replace(/^(\.\.\/)+/, '')] = n
  }
  return out
}

describe('no raw palette colours', () => {
  const now = countsNow()
  const base = baseline as Record<string, number>

  it('found the screens', () => {
    expect(Object.keys(sources).length).toBeGreaterThan(100)
  })

  it('adds none: new code uses tokens', () => {
    const grew = Object.entries(now)
      .filter(([file, n]) => n > (base[file] ?? 0))
      .map(([file, n]) => `${file}: ${n} (baseline ${base[file] ?? 0})`)
    expect(grew, 'use tokens (bg-surface, text-text-2, text-ok-text, …), not palette shades like text-red-600').toEqual([])
  })

  it('only shrinks: a rebuilt screen lowers its entry', () => {
    const stale = Object.entries(base)
      .filter(([file, n]) => (now[file] ?? 0) < n)
      .map(([file, n]) => `${file}: ${now[file] ?? 0} now, baseline ${n}`)
    expect(stale, 'lower these entries in raw-palette-baseline.json, or delete them at 0').toEqual([])
  })
})
