import { describe, it, expect, vi, afterEach } from 'vitest'
import { AccessError, FieldError, ResponseError, api, request } from '../client'

function respond(status: number, body: unknown) {
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify(body), { status }))
}

describe('a refused write', () => {
  afterEach(() => vi.restoreAllMocks())

  it('is an AccessError in the live demo', async () => {
    respond(403, { data: null, error: { code: 'read_only_demo', message: 'This is a read-only demo' }, detail: 'This is a read-only demo' })
    const error = await request('/approvals/1', { method: 'POST' }).catch(e => e)
    expect(error).toBeInstanceOf(AccessError)
    expect(error).toMatchObject({ code: 'read_only_demo', message: 'This is a read-only demo' })
  })

  it("is an AccessError for a role that can't", async () => {
    respond(403, { data: null, error: { code: 'forbidden_role', message: 'Requires role: operator, admin' }, detail: 'Requires role: operator, admin' })
    await expect(request('/slos', { method: 'POST' })).rejects.toMatchObject({ code: 'forbidden_role' })
  })

  it("keeps the server's sentence for any other failure", async () => {
    respond(403, { detail: 'Requires role: admin' })
    const error = await request('/settings/llm', { method: 'PUT' }).catch(e => e)
    expect(error).not.toBeInstanceOf(AccessError)
    expect(error.message).toBe('Requires role: admin')
  })
})

describe('a refused value', () => {
  afterEach(() => vi.restoreAllMocks())

  it('names the field a form should show it on', async () => {
    const message = 'Enter the full value for headers.Authorization: the destination changed'
    respond(422, { data: null, error: { code: 'destination_changed', message, field: 'headers.Authorization' }, detail: message })
    const error = await request('/notifications/channels/1', { method: 'PATCH' }).catch(e => e)
    expect(error).toBeInstanceOf(FieldError)
    expect(error).toMatchObject({ code: 'destination_changed', field: 'headers.Authorization', message })
  })

  it('still carries the sentence when no field is named', async () => {
    respond(422, { data: null, error: { code: 'invalid_config', message: 'This configuration is too large' }, detail: 'This configuration is too large' })
    await expect(request('/notifications/channels', { method: 'POST' })).rejects.toMatchObject({ code: 'invalid_config', field: null })
  })

  it("leaves FastAPI's own validation errors as they were", async () => {
    respond(422, { detail: 'Invalid target' })
    const error = await request('/slos', { method: 'POST' }).catch(e => e)
    expect(error).not.toBeInstanceOf(FieldError)
    expect(error.message).toBe('Invalid target')
  })
})

describe('any other failure', () => {
  afterEach(() => vi.restoreAllMocks())

  it('keeps the status and the server’s words', async () => {
    respond(413, { data: null, error: { code: 'too_large', message: 'This request’s body is too large' } })
    const big = await request('/x', { method: 'POST' }).catch(e => e)
    expect(big).toBeInstanceOf(ResponseError)
    expect(big).toMatchObject({ status: 413, message: 'This request’s body is too large' })

    respond(422, { detail: [{ msg: 'Value error, each recipient must be one plain email address, like team@example.com' }] })
    const bad = await request('/x', { method: 'POST' }).catch(e => e)
    expect(bad.message).toBe('Value error, each recipient must be one plain email address, like team@example.com')
  })
})

describe('who is signed in', () => {
  afterEach(() => vi.restoreAllMocks())

  it('reads the profile as the server sends it, not in the envelope', async () => {
    respond(200, { id: 'u1', username: 'sam', role: 'admin', tenant_id: 'default', is_platform_admin: true })
    await expect(api.getMe()).resolves.toMatchObject({ username: 'sam', is_platform_admin: true })
  })
})

describe('trying again', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.useRealTimers()
  })

  it('tries a read again after a 5xx', async () => {
    vi.useFakeTimers()
    const fetched = vi.spyOn(globalThis, 'fetch')
      .mockResolvedValueOnce(new Response('{}', { status: 502 }))
      .mockResolvedValue(new Response(JSON.stringify({ data: 'ok', error: null }), { status: 200 }))
    const result = request('/slos')
    await vi.advanceTimersByTimeAsync(2_000)
    await expect(result).resolves.toBe('ok')
    expect(fetched).toHaveBeenCalledTimes(2)
  })

  it.each(['POST', 'PATCH', 'PUT', 'DELETE'])('sends a %s once on a 5xx or a network failure', async method => {
    const fetched = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response('{}', { status: 502 }))
    await expect(request('/approvals/1', { method })).rejects.toMatchObject({ status: 502 })
    expect(fetched).toHaveBeenCalledTimes(1)

    fetched.mockClear()
    fetched.mockRejectedValue(new TypeError('Failed to fetch'))
    await expect(request('/approvals/1', { method })).rejects.toThrow('Failed to fetch')
    expect(fetched).toHaveBeenCalledTimes(1)
  })
})

describe('a proxy that gave up', () => {
  afterEach(() => vi.restoreAllMocks())

  it.each([502, 504])('reads a %i with no sentence in words, and keeps the status', async status => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('<html>Gateway Time-out</html>', { status }))
    const error = await request('/settings/llm', { method: 'PUT' }).catch(e => e)
    expect(error).toBeInstanceOf(ResponseError)
    expect(error).toMatchObject({ status, message: 'The server didn’t answer in time. It may still be working on this.' })
  })

  it('keeps the server’s own sentence on a 504, and the plain code on anything else', async () => {
    respond(504, { detail: 'The upstream said no' })
    await expect(request('/x', { method: 'POST' })).rejects.toMatchObject({ message: 'The upstream said no' })
    vi.restoreAllMocks()
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response('nope', { status: 500 }))
    await expect(request('/x', { method: 'POST' })).rejects.toMatchObject({ status: 500, message: 'API error: 500' })
  })

  it("reads the telemetry store's refusal, whose error is a sentence", async () => {
    respond(422, { data: null, error: 'Query too expensive' })
    await expect(request('/x')).rejects.toMatchObject({ status: 422, message: 'Query too expensive' })
  })
})

describe('a long request', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    vi.useRealTimers()
  })

  /** A server that never answers, until the request's own timeout gives up on it. */
  function neverAnswers() {
    vi.spyOn(globalThis, 'fetch').mockImplementation((_url, init) => new Promise((_resolve, reject) => {
      init?.signal?.addEventListener('abort', () => reject(new DOMException('signal is aborted without reason', 'AbortError')))
    }))
  }

  it('gives an ordinary request up at 15 s, in words', async () => {
    vi.useFakeTimers()
    neverAnswers()
    const result = request('/slos').catch(e => e)
    await vi.advanceTimersByTimeAsync(15_000)
    expect((await result).message).toBe('The server didn’t answer in time. It may still be working on this.')
  })

  it.each([
    ['a channel test', () => api.testNotificationChannel('c1')],
    ['an LLM test', () => api.testLlmConnection()],
    ['an LLM save', () => api.updateLLMConfig({ model: 'x' })],
    ['a digest', () => api.sendDigest()],
  ])('waits past 15 s for %s, and sends it once on a 5xx', async (_what, call) => {
    vi.useFakeTimers()
    let answer: (r: Response) => void = () => {}
    const fetched = vi.spyOn(globalThis, 'fetch').mockImplementation(() => new Promise(resolve => { answer = resolve }))
    const result = (call as () => Promise<unknown>)().catch(e => e)
    await vi.advanceTimersByTimeAsync(60_000)
    answer(new Response('{}', { status: 504 }))
    expect(await result).toMatchObject({ status: 504 })
    expect(fetched).toHaveBeenCalledTimes(1)
  })
})
