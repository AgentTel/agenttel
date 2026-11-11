import { describe, expect, it, vi } from 'vitest'
import { screen, within } from '@testing-library/react'
import { render } from '../../test/utils'
import { SpanDetailPanel, type SpanDetail } from '../SpanDetailPanel'

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }))

const SPAN: SpanDetail = {
  span_id: 's1', trace_id: 't1', parent_span_id: null, service_name: 'checkout',
  operation_name: 'POST /pay', span_kind: 'SERVER',
  start_time: '2026-10-26T12:00:00Z', end_time: '2026-10-26T12:00:01.300Z', duration_ms: 1300,
  status_code: 2, status_message: '', is_error: true,
  attributes: { 'error.type': 'Timeout', 'http.route': '/pay' },
  events: [{ timestamp: '2026-10-26T12:00:01Z', name: 'exception', attributes: { 'exception.type': 'Timeout', 'exception.message': 'upstream timed out' } }],
  resource_attributes: {}, links: [],
}

const value = (label: string) => screen.getByText(label).nextSibling as HTMLElement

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

  it('writes its readings in text-3, not the faint decoration colour', () => {
    render(<SpanDetailPanel span={SPAN} onClose={() => {}} childDurationMs={8} />)
    const shares = screen.getByText(/^Self \(\d+%\)$/).parentElement!
    expect(shares.className).toContain('text-text-3')
    const stamp = screen.getByText('exception').previousSibling as HTMLElement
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
