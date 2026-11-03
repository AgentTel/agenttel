import { describe, it, expect } from 'vitest'
import zeroBaseline from './no-data-zeros-baseline.json'

/**
 * Screens must never show invented numbers. These patterns are how made-up
 * data got in before (#142): random values and "mock" fallbacks when an API
 * call failed. Decorative animation is the only allowed use of randomness.
 */
const sources = import.meta.glob('../../**/*.{ts,tsx}', { query: '?raw', import: 'default', eager: true }) as Record<string, string>

const isTest = (path: string) => /__tests__|\.test\.|\/test\/|test-utils/.test(path)
const DECORATIVE = ['AgentThoughtParticles.tsx']

describe('no made-up data in app code', () => {
  const appFiles = Object.entries(sources).filter(([path]) => !isTest(path))

  it('found the app sources', () => {
    expect(appFiles.length).toBeGreaterThan(50)
  })

  it('uses no random values outside decorative animation', () => {
    const offenders = appFiles
      .filter(([path, code]) => code.includes('Math.random(') && !DECORATIVE.some(d => path.endsWith(d)))
      .map(([path]) => path)
    expect(offenders).toEqual([])
  })

  it('claims no hard-coded track record or model name', () => {
    const offenders = appFiles
      .filter(([, code]) => /accuracy:\s*\d/.test(code) || /model:\s*'Claude /.test(code))
      .map(([path]) => path)
    expect(offenders).toEqual([])
  })

  it('has no mock data fallbacks', () => {
    const offenders = appFiles
      .filter(([, code]) => /function mock[A-Z]|return mock[A-Z]\w*\(/.test(code))
      .map(([path]) => path)
    expect(offenders).toEqual([])
  })
})

/**
 * Zeros that mean "no data": the API sends null when
 * nothing was measured, and a screen turns it into 0 and shows it as measured:
 * a green "0%" error rate, "0.0h saved", a 0× burn, a budget line at 0.
 * Show "—" or "No data" instead; the formatters in lib/format.ts do.
 *
 * What it matches, exactly:
 * 1. `?? 0` or `|| 0` straight after a property read (`x.burn_rate ?? 0`,
 *    `x?.max_p99_ms || 0`) of a field named for a measured value: budget left,
 *    burn rate, error or success rate, latency or a percentile, an SLI, a cost,
 *    a score, hours saved, time to exhaustion.
 * 2. A percentage made up for an empty denominator: `total > 0 ? … : '100.0'`
 *    (or '0.0', '0%').
 *
 * What it leaves alone: counts (a missing count is usually a real 0), local
 * variables (`const v = usd ?? 0`), `Number(x) || 0` around user input, and
 * zeros the API itself sends. Code from before this rule is listed in
 * no-data-zeros-baseline.json with its count; like the palette baseline, it
 * only shrinks, and a rebuilt screen deletes its entry.
 */
const MEASURED = [
  String.raw`\w*(?:budget_remaining|budget_minutes_remaining|burn_rate|error_rate|success_rate|latency|exhaustion)\w*`,
  String.raw`\w*budget\w*_pct`,
  String.raw`\w*p(?:50|75|90|95|99|999)(?:_ms)?`,
  String.raw`(?:\w+_)?sli`,
  String.raw`\w*cost\w*`,
  String.raw`\w*_usd`,
  String.raw`\w*score`,
  'reliability',
  'hours_saved',
].join('|')
const ZERO_FOR_MISSING = new RegExp(String.raw`(?<=\.)(?:${MEASURED})\s*(?:\?\?|\|\|)\s*0(?:\.0+)?(?![\w.])`, 'g')
const PERCENT_FOR_EMPTY = /\w\s*>\s*0\s*\?[^:\n]*:\s*(['"`])(?:100(?:\.0+)?%?|0\.0+%?|0%)\1/g

function zerosIn(code: string): string[] {
  return [...code.matchAll(ZERO_FOR_MISSING), ...code.matchAll(PERCENT_FOR_EMPTY)].map(m => m[0])
}

describe('no zeros that mean no data', () => {
  const now: Record<string, string[]> = {}
  for (const [path, code] of Object.entries(sources)) {
    if (isTest(path)) continue
    const found = zerosIn(code)
    if (found.length) now[path.replace(/^(\.\.\/)+/, '')] = found
  }
  const base = zeroBaseline as Record<string, number>

  it('matches the patterns it should, and not the ones it shouldn\'t', () => {
    expect(zerosIn('const e = svc.health?.avg_error_rate ?? 0')).toHaveLength(1)
    expect(zerosIn('{(row.health_score || 0).toFixed(1)}%')).toHaveLength(1)
    expect(zerosIn('data.map(p => p.burn_rate ?? 0.0)')).toHaveLength(1)
    expect(zerosIn("`${calls > 0 ? (ok / calls * 100).toFixed(1) : '100.0'}% success`")).toHaveLength(1)
    // Counts, local variables, other fallbacks and real defaults
    expect(zerosIn('const n = summary?.total_services ?? 0')).toEqual([])
    expect(zerosIn('const v = usd ?? 0')).toEqual([])
    expect(zerosIn('const b = slo.burn_rate ?? null')).toEqual([])
    expect(zerosIn('sort((a, b) => (b.burn_rate ?? -1) - (a.burn_rate ?? -1))')).toEqual([])
    expect(zerosIn('const t = x.error_rate ?? 0.05')).toEqual([])
    expect(zerosIn("n > 0 ? String(n) : '0'")).toEqual([])
  })

  it('adds none: show "—" or "No data" for a missing value', () => {
    const grew = Object.entries(now)
      .filter(([file, found]) => found.length > (base[file] ?? 0))
      .map(([file, found]) => `${file}: ${found.length} (baseline ${base[file] ?? 0}): ${found.join(' | ')}`)
    expect(grew, 'a missing measured value is "—" or "No data", never 0 (use formatPercent, formatMs, formatBurn…)').toEqual([])
  })

  it('only shrinks: a rebuilt screen lowers its entry', () => {
    const stale = Object.entries(base)
      .filter(([file, n]) => (now[file]?.length ?? 0) < n)
      .map(([file, n]) => `${file}: ${now[file]?.length ?? 0} now, baseline ${n}`)
    expect(stale, 'lower these entries in no-data-zeros-baseline.json, or delete them at 0').toEqual([])
  })
})
