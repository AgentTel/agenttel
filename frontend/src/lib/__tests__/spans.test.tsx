import { describe, it, expect, vi } from 'vitest'
import { screen } from '@testing-library/react'
import { render } from '../../test/utils'
import { spanIsError } from '../spans'
import { SpanDetailPanel, type SpanDetail } from '../../components/SpanDetailPanel'

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }))

// A 503 with the OTel status left unset: the server marks it is_error (HTTP 5xx rule).
const SERVER_ERROR: SpanDetail = {
  span_id: 's1', trace_id: 't1', parent_span_id: null, service_name: 'checkout',
  operation_name: 'POST /pay', span_kind: 'SERVER',
  start_time: '2026-10-26T12:00:00Z', end_time: '2026-10-26T12:00:00.120Z', duration_ms: 120,
  self_time_ms: 120, child_time_ms: 0,
  status_code: 0, status_message: '', is_error: true,
  attributes: { 'http.response.status_code': 503 }, events: [], resource_attributes: {}, links: [],
}

describe('spanIsError', () => {
  it("trusts the server's is_error over the OTel status", () => {
    expect(spanIsError({ is_error: true, status_code: 0 })).toBe(true)
    expect(spanIsError({ is_error: false, status_code: 0 })).toBe(false)
  })

  it('falls back to status_code ERROR when is_error is missing', () => {
    expect(spanIsError({ status_code: 2 })).toBe(true)
    expect(spanIsError({ status_code: 1 })).toBe(false)
  })

  it('shows a 503 with an unset status as ERROR in the span panel', () => {
    render(<SpanDetailPanel span={SERVER_ERROR} onClose={() => {}} />)
    expect(screen.getByText('ERROR')).toBeInTheDocument()
    expect(screen.queryByText('OK')).toBeNull()
  })
})
