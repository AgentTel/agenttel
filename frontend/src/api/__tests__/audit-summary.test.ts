import { afterEach, describe, expect, it, vi } from 'vitest'
import { ResponseError, api } from '../client'

// The audit summary reads its envelope with the meta beside the data, and fails as every other read does

describe('the audit summary', () => {
  afterEach(() => vi.restoreAllMocks())

  it('hands back the data and its meta', async () => {
    const meta = { from: '2026-11-07T00:00:00Z', to: '2026-11-14T00:00:00Z', total: 3 }
    const fetch = vi
      .spyOn(globalThis, 'fetch')
      .mockResolvedValue(new Response(JSON.stringify({ data: [], error: null, meta }), { status: 200 }))
    const summary = await api.getAuditSummary({ from: 'now-7d', to: 'now' })
    expect(fetch.mock.calls[0]![0]).toBe('/api/audit/summary?from=now-7d&to=now')
    expect(summary).toEqual({ data: [], meta })
  })

  it('fails with the HTTP status and the server’s words, as a read does', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ detail: 'from must be before to' }), { status: 422 }))
    const failure = await api.getAuditSummary({ from: 'now', to: 'now-7d' }).catch((e: unknown) => e)
    expect(failure).toBeInstanceOf(ResponseError)
    expect((failure as ResponseError).status).toBe(422)
    expect((failure as ResponseError).message).toBe('from must be before to')
  })
})
