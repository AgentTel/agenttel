import { describe, it, expect, vi, afterEach } from 'vitest'
import { request, sendToSignIn } from '../client'

const OLD = 'header.old.sig'
const NEW = 'header.new.sig'

afterEach(() => {
  vi.restoreAllMocks()
  localStorage.clear()
  sessionStorage.clear()
})

describe('a 401 for a token that has since been replaced', () => {
  it('leaves the new token, and the page, alone', async () => {
    // A request sent with the old token, answered 401 after a password change has stored the new one
    localStorage.setItem('agenttel_token', OLD)
    let answer: (r: Response) => void = () => {}
    vi.spyOn(globalThis, 'fetch').mockReturnValue(new Promise<Response>(r => { answer = r }))
    const asking = request('/services').catch(e => e)
    localStorage.setItem('agenttel_token', NEW)
    answer(new Response(JSON.stringify({ detail: 'Token is no longer valid' }), { status: 401 }))
    await asking
    expect(localStorage.getItem('agenttel_token')).toBe(NEW)
  })

  it('still signs out when the token that failed is the one held', async () => {
    localStorage.setItem('agenttel_token', OLD)
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ detail: 'expired' }), { status: 401 }))
    await request('/services').catch(e => e)
    expect(localStorage.getItem('agenttel_token')).toBeNull()
  })

  it('names the token it failed with, or signs out with none named', () => {
    localStorage.setItem('agenttel_token', NEW)
    sendToSignIn(OLD)
    expect(localStorage.getItem('agenttel_token')).toBe(NEW)
    sendToSignIn(NEW)
    expect(localStorage.getItem('agenttel_token')).toBeNull()
    localStorage.setItem('agenttel_token', NEW)
    sendToSignIn()
    expect(localStorage.getItem('agenttel_token')).toBeNull()
  })
})
