import { afterEach, describe, expect, it, vi } from 'vitest'
import { api } from '../client'

function respond(meta: Record<string, unknown>) {
  return vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ data: [], error: null, meta }), { status: 200 }))
}

describe('a page of the audit log', () => {
  afterEach(() => vi.restoreAllMocks())

  it("asks for a service's rows in the range after the cursor, and hands back the next cursor", async () => {
    const fetch = respond({ total: 12, limit: 10, offset: 0, has_more: true, next_cursor: 'c2' })
    const page = await api.listAuditPage({ service: 'checkout', from: 'now-6h', to: 'now', limit: 10, cursor: 'c1' })
    expect(fetch.mock.calls[0]![0]).toBe('/api/audit?service=checkout&from=now-6h&to=now&limit=10&cursor=c1')
    expect(page.meta.next_cursor).toBe('c2')
  })

  it('asks for the log oldest first when told to (the pages above leave the order out)', async () => {
    const fetch = respond({ total: 120, limit: 100, offset: 0, has_more: true, next_cursor: 'c2' })
    const page = await api.listAuditPage({ service: 'checkout', from: '2026-11-12T14:30:00Z', to: '2026-11-12T15:45:00Z', order: 'oldest', limit: 100 })
    expect(fetch.mock.calls[0]![0]).toBe('/api/audit?service=checkout&from=2026-11-12T14%3A30%3A00Z&to=2026-11-12T15%3A45%3A00Z&order=oldest&limit=100')
    expect(page.meta.next_cursor).toBe('c2')
  })

  it("asks for one SLO's rows, those that name it or none, when given one", async () => {
    const fetch = respond({ total: 101, limit: 101, offset: 0, has_more: true, next_cursor: 'c2' })
    await api.listAuditPage({ service: 'checkout', slo: 'slo-1', from: '2026-11-12T14:30:00Z', order: 'oldest', limit: 101 })
    expect(fetch.mock.calls[0]![0]).toBe('/api/audit?service=checkout&slo=slo-1&from=2026-11-12T14%3A30%3A00Z&order=oldest&limit=101')
  })

  it("asks without a service-wide SLO's operation alerts only when told to", async () => {
    const meta = { total: 1, limit: 10, offset: 0, has_more: false, next_cursor: null }
    const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(JSON.stringify({ data: [], error: null, meta }), { status: 200 }))
    await api.listAudit({ service: 'checkout', slo: 'slo-1', operation_alerts: false, limit: 10 })
    await api.listAudit({ service: 'checkout', slo: 'slo-1', operation_alerts: true, limit: 10 })
    expect(fetch.mock.calls.map(c => c[0])).toEqual([
      '/api/audit?service=checkout&slo=slo-1&operation_alerts=false&limit=10',
      '/api/audit?service=checkout&slo=slo-1&limit=10',
    ])
  })

  it('asks for the first page without a cursor, and reads no next cursor as the last page', async () => {
    const fetch = respond({ total: 2, limit: 10, offset: 0, has_more: false })
    const page = await api.listAuditPage({ service: 'checkout', from: 'now-6h', to: 'now', limit: 10, cursor: undefined })
    expect(fetch.mock.calls[0]![0]).toBe('/api/audit?service=checkout&from=now-6h&to=now&limit=10')
    expect(page.meta.next_cursor).toBeNull()
  })
})
