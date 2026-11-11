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

  it('asks for the first page without a cursor, and reads no next cursor as the last page', async () => {
    const fetch = respond({ total: 2, limit: 10, offset: 0, has_more: false })
    const page = await api.listAuditPage({ service: 'checkout', from: 'now-6h', to: 'now', limit: 10, cursor: undefined })
    expect(fetch.mock.calls[0]![0]).toBe('/api/audit?service=checkout&from=now-6h&to=now&limit=10')
    expect(page.meta.next_cursor).toBeNull()
  })
})
