import { describe, it, expect, vi, afterEach } from 'vitest'
import { HIDDEN_FEATURES, isHidden, type HiddenFeatureId } from '../hidden-features'

/**
 * Hidden features must not get lost: each names the issue that says
 * what's missing, and each is still asked about somewhere in the app.
 */
const sources = import.meta.glob('../../**/*.{ts,tsx}', { query: '?raw', import: 'default', eager: true }) as Record<string, string>
const isTest = (path: string) => /__tests__|\.test\.|\/test\/|test-utils/.test(path)
const ids = Object.keys(HIDDEN_FEATURES) as HiddenFeatureId[]

describe('hidden features', () => {
  afterEach(() => {
    vi.unstubAllEnvs()
  })

  it('names an issue for every hidden feature', () => {
    const issues = Object.values(HIDDEN_FEATURES).map(f => f.issue)
    for (const [id, feature] of Object.entries(HIDDEN_FEATURES)) {
      expect(Number.isInteger(feature.issue) && feature.issue > 0, `${id} has no issue number`).toBe(true)
      expect(feature.what.trim(), `${id} doesn't say what it hides`).not.toBe('')
    }
    expect(new Set(issues).size).toBe(issues.length)
  })

  it('lists only features the app still hides', () => {
    const app = Object.entries(sources)
      .filter(([path]) => !isTest(path) && !path.endsWith('lib/hidden-features.ts'))
      .map(([, code]) => code)
      .join('\n')
    const unused = ids.filter(id => !app.includes(`'${id}'`))
    expect(unused, 'remove these entries, nothing asks about them').toEqual([])
  })

  it('hides them all by default', () => {
    expect(ids.filter(isHidden)).toEqual(ids)
  })

  it('shows them on the dev server with VITE_SHOW_HIDDEN=true', () => {
    vi.stubEnv('VITE_SHOW_HIDDEN', 'true')
    expect(ids.filter(isHidden)).toEqual([])
  })

  it('ignores VITE_SHOW_HIDDEN in a production build', () => {
    vi.stubEnv('VITE_SHOW_HIDDEN', 'true')
    vi.stubEnv('DEV', false)
    expect(ids.filter(isHidden)).toEqual(ids)
  })
})
