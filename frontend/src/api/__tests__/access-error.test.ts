import { describe, it, expect, vi, afterEach } from 'vitest'
import { AccessError, FieldError, request } from '../client'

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
