import { describe, it, expect } from 'vitest'
import { DEFAULT_MIN_DURATION_MS, readTracesView, tracesPath, writeTracesView, type TracesView } from '../traces-url'

const read = (search: string) => readTracesView(new URLSearchParams(search))
const written = (view: TracesView) => writeTracesView(new URLSearchParams(), view).toString()

const DEFAULT: TracesView = { tab: 'all', service: '', operation: '', entry: null, traceId: '', minDuration: DEFAULT_MIN_DURATION_MS }

describe('the Traces page’s URL', () => {
  it('opens on All Traces with nothing filtered', () => {
    expect(read('')).toEqual(DEFAULT)
    expect(written(DEFAULT)).toBe('')
    expect(tracesPath({})).toBe('/traces')
  })

  it('reads what Open in Traces writes: the tab, service, operation, served requests and threshold', () => {
    expect(read('tab=slow&service=checkout&operation=POST+%2Fpayments&entry=served&min_duration=304.4370214406966')).toEqual({
      ...DEFAULT,
      tab: 'slow',
      service: 'checkout',
      operation: 'POST /payments',
      entry: 'served',
      minDuration: 304.4370214406966,
    })
  })

  it('takes what it can’t read as the default', () => {
    expect(read('tab=bogus&entry=all&min_duration=fast')).toEqual(DEFAULT)
    expect(read('min_duration=0').minDuration).toBe(DEFAULT_MIN_DURATION_MS)
  })

  it('writes the operation and served requests only on the tabs that list spans', () => {
    const filtered = { ...DEFAULT, service: 'checkout', operation: 'POST /payments', entry: 'served' } as const
    expect(written(filtered)).toBe('service=checkout')
    expect(written({ ...filtered, tab: 'errors' })).toBe('tab=errors&service=checkout&operation=POST+%2Fpayments&entry=served')
    expect(written({ ...filtered, tab: 'slow' })).toBe('tab=slow&service=checkout&operation=POST+%2Fpayments&entry=served')
  })

  it('takes an operation only with its service, which it is one of: without one it neither reads nor writes it', () => {
    expect(read('tab=errors&operation=POST+%2Fpayments')).toEqual({ ...DEFAULT, tab: 'errors' })
    expect(read('tab=slow&operation=POST+%2Fpayments&entry=served')).toEqual({ ...DEFAULT, tab: 'slow', entry: 'served' })
    expect(written({ ...DEFAULT, tab: 'errors', operation: 'POST /payments' })).toBe('tab=errors')
    expect(tracesPath({ tab: 'errors', operation: 'POST /payments' })).toBe('/traces?tab=errors')
  })

  it('writes the threshold only on the slow tab and away from its default, at full precision', () => {
    expect(written({ ...DEFAULT, tab: 'slow', minDuration: 304.4370214406966 })).toBe('tab=slow&min_duration=304.4370214406966')
    expect(written({ ...DEFAULT, tab: 'slow' })).toBe('tab=slow')
    expect(written({ ...DEFAULT, tab: 'errors', minDuration: 304.4370214406966 })).toBe('tab=errors')
  })

  it('keeps what the params already hold, the range, ahead of the view', () => {
    const params = new URLSearchParams({ from: 'now-6h', to: 'now' })
    expect(writeTracesView(params, { ...DEFAULT, tab: 'errors', traceId: 'abc' }).toString()).toBe('from=now-6h&to=now&tab=errors&trace_id=abc')
  })

  it('builds a link that reads back as the view it was given', () => {
    const view: TracesView = { ...DEFAULT, tab: 'errors', service: 'a b', operation: 'GET /cart?x=1&y', entry: 'served' }
    const href = tracesPath(view, { from: '2026-11-12T14:30:00Z', to: '2026-11-12T14:45:00Z' })
    const url = new URL(href, 'http://x')
    expect(url.pathname).toBe('/traces')
    expect(url.searchParams.get('from')).toBe('2026-11-12T14:30:00Z')
    expect(url.searchParams.get('to')).toBe('2026-11-12T14:45:00Z')
    expect(readTracesView(url.searchParams)).toEqual(view)
  })

  it('reads a range’s end as the page does before cutting it at the browser’s now', () => {
    const now = Date.parse('2026-11-12T16:01:40Z')
    const to = (end: string) => new URL(tracesPath({}, { from: 'now-1h', to: end }, now), 'http://x').searchParams.get('to')
    // Relative ends are never after now
    expect(to('now')).toBe('now')
    // Naive means UTC, as on the server: 80 s ahead is past the page's minute, 60 s isn't
    expect(to('2026-11-12T16:03:00')).toBe('2026-11-12T16:01:40Z')
    expect(to('2026-11-12T16:02:40')).toBe('2026-11-12T16:02:40')
    // What the page can't read is left for the page to refuse
    expect(to('soon')).toBe('soon')
  })
})
