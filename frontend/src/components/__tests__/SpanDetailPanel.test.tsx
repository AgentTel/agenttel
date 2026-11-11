import { afterEach, describe, expect, it, vi } from 'vitest'
import { screen, within } from '@testing-library/react'
import dayjs from 'dayjs'
import { render } from '../../test/utils'
import { formatTimestampFull } from '../../lib/format'
import { SpanDetailPanel, type SpanDetail } from '../SpanDetailPanel'

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }))

const SPAN: SpanDetail = {
  span_id: 's1', trace_id: 't1', parent_span_id: null, service_name: 'checkout',
  operation_name: 'POST /pay', span_kind: 'SERVER',
  start_time: '2026-10-26T12:00:00Z', end_time: '2026-10-26T12:00:01.300Z', duration_ms: 1300,
  status_code: 2, status_message: '', is_error: true,
  attributes: { 'error.type': 'Timeout', 'http.route': '/pay' },
  events: [{ time: '2026-10-26T12:00:01Z', name: 'exception', attributes: { 'exception.type': 'Timeout', 'exception.message': 'upstream timed out' } }],
  resource_attributes: {}, links: [],
}

const value = (label: string) => screen.getByText(label).nextSibling as HTMLElement
const stampOf = (event: string) => screen.getByText(event).previousSibling as HTMLElement

afterEach(() => {
  vi.useRealTimers()
})

describe('SpanDetailPanel', () => {
  it('reads its durations with formatMs', () => {
    render(<SpanDetailPanel span={SPAN} onClose={() => {}} childDurationMs={8} />)
    expect(within(screen.getByRole('heading', { name: 'POST /pay' }).parentElement!.parentElement!).getByText('1.3 s')).toBeInTheDocument()
    // Self time is the span less its children: 1300 - 8 = 1292 ms, which formatMs reads as 1.3 s
    expect(value('Self time')).toHaveTextContent(/^1\.3 s$/)
    expect(value('Child time')).toHaveTextContent(/^8 ms$/)
    expect(screen.queryByText('1300ms')).toBeNull()
  })

  it('reads a span under a millisecond, and none, in the same form', () => {
    render(<SpanDetailPanel span={{ ...SPAN, duration_ms: 0.4 }} onClose={() => {}} />)
    expect(value('Self time')).toHaveTextContent(/^0\.4 ms$/)
    expect(value('Child time')).toHaveTextContent(/^0 ms$/)
  })

  it('shows each event at its own time, and a dash when it has none', () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date('2026-11-11T13:00:00Z'))
    const now = dayjs().format('MMM D, h:mm:ss A')
    render(<SpanDetailPanel span={{
      ...SPAN,
      events: [
        { time: '2026-11-10T09:00:01.500000+00:00', name: 'cache.miss', attributes: { 'cache.key': 'cart:42' } },
        { time: '', name: 'cart.loaded', attributes: {} },
      ],
    }} onClose={() => {}} />)
    expect(stampOf('cache.miss')).toHaveTextContent(dayjs('2026-11-10T09:00:01.500Z').format('MMM D, h:mm:ss A'))
    expect(stampOf('cache.miss')).not.toHaveTextContent(now)
    expect(stampOf('cart.loaded')).toHaveTextContent(/^—$/)
  })

  it('gives every event time one slot, as wide as the longest time, so the names line up', () => {
    // The longest time formatTimestampFull writes: a two-digit day and hour, in any month
    const longest = Math.max(...Array.from({ length: 12 }, (_, month) =>
      formatTimestampFull(new Date(2026, month, 10, 12, 0, 1).toISOString()).length))
    expect(longest).toBe(19)
    render(<SpanDetailPanel span={{
      ...SPAN,
      events: [
        { time: '2026-11-10T09:00:01Z', name: 'cache.miss', attributes: {} },
        { time: '', name: 'cart.loaded', attributes: {} },
        ...SPAN.events,
      ],
    }} onClose={() => {}} />)
    expect(stampOf('cart.loaded')).toHaveTextContent(/^—$/)
    // A timed, an untimed and an exception event: the same fixed width, never wrapped,
    // and a name that wraps inside its own column, not past the row
    for (const name of ['cache.miss', 'cart.loaded', 'exception']) {
      expect(stampOf(name).className).toContain(`w-[${longest}ch]`)
      expect(stampOf(name).className).toContain('whitespace-nowrap')
      expect(stampOf(name).className).toContain('shrink-0')
      expect(screen.getByText(name).className).toContain('min-w-0')
      expect(screen.getByText(name).className).toContain('break-words')
    }
  })

  it('shows a dash for a start or end it has no time for', () => {
    render(<SpanDetailPanel span={{ ...SPAN, start_time: '', end_time: '' }} onClose={() => {}} />)
    expect(value('Start')).toHaveTextContent(/^—$/)
    expect(value('End')).toHaveTextContent(/^—$/)
    expect(screen.queryByText('Invalid Date')).toBeNull()
  })

  it('writes its readings in text-3, not the faint decoration colour', () => {
    render(<SpanDetailPanel span={SPAN} onClose={() => {}} childDurationMs={8} />)
    const shares = screen.getByText(/^Self \(\d+%\)$/).parentElement!
    expect(shares.className).toContain('text-text-3')
    const stamp = stampOf('exception')
    expect(stamp.className).toContain('text-text-3')
    for (const el of [shares, stamp]) expect(el.className).not.toContain('text-surface-400')
  })

  it('shows an error in the bad token, so dark mode follows', () => {
    render(<SpanDetailPanel span={SPAN} onClose={() => {}} />)
    expect(screen.getByText('ERROR').className).toContain('text-bad-text')
    expect(screen.getByText('Timeout', { selector: 'span' }).className).toContain('text-bad-text')
    expect(screen.getByText('upstream timed out').className).toContain('text-bad-text')
    expect(screen.getByText('exception').closest('div.py-1\\.5')!.className).toContain('var(--bad-soft)')
  })
})
