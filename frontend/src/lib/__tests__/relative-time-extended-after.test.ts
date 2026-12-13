import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'

// dayjs installs a plugin once, with the options of the first extend. Here a module extends relativeTime with none
// after format.ts has loaded, as a page's own module may; the imports are dynamic so that this file decides the order.
describe('a relative time never rounds up, when another module extends dayjs after format.ts', () => {
  const NOW = new Date(2026, 10, 11, 12, 0).getTime()
  const MIN = 60_000

  beforeEach(() => vi.useFakeTimers({ toFake: ['Date'], now: NOW }))
  afterEach(() => vi.useRealTimers())

  it('reads 51 minutes as "51 minutes ago", and 23 h 59 min as "23 hours ago"', async () => {
    const { formatRelativeTime } = await import('../format')
    const { default: dayjs } = await import('dayjs')
    const { default: relativeTime } = await import('dayjs/plugin/relativeTime')
    dayjs.extend(relativeTime)
    expect(formatRelativeTime(new Date(NOW - 51 * MIN).toISOString())).toBe('51 minutes ago')
    expect(formatRelativeTime(new Date(NOW - 24 * 60 * MIN + MIN).toISOString())).toBe('23 hours ago')
    expect(dayjs(NOW - 51 * MIN).fromNow()).toBe('51 minutes ago')
  })
})
