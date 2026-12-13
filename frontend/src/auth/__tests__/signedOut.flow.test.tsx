import { describe, it, expect, vi, afterEach } from 'vitest'
import { act, render } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { useContext } from 'react'

vi.mock('../../components/decisions/held', () => ({ sendHeld: () => Promise.resolve([]) }))

import { AuthContext, AuthProvider, type AuthContextValue } from '../AuthContext'
import { api, sendToSignIn } from '../../api/client'
import { readSignedOutAfter, takeReturnPath } from '../signedOut'
import { goodToken, ranOutToken } from './tokens'

const NOTE_KEY = 'agenttel_signed_out_after'
const RETURN_KEY = 'agenttel_return_to'

afterEach(() => {
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
  localStorage.clear()
  sessionStorage.clear()
})

const answer = (status: number, body: unknown) =>
  Promise.resolve(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }))

/** The provider at `path`, with auth on and /api/auth/login answered with a fresh token. */
async function openAt(path: string) {
  vi.spyOn(globalThis, 'fetch').mockImplementation(input =>
    String(input).endsWith('/api/auth/login')
      ? answer(200, { access_token: goodToken(), token_type: 'bearer', expires_in: 3600 })
      : answer(200, { data: { auth_enabled: true, signup_enabled: false } }),
  )
  const app = { where: '', auth: null as AuthContextValue | null }
  function Grab() {
    const location = useLocation()
    app.where = location.pathname + location.search + location.hash
    app.auth = useContext(AuthContext)
    return null
  }
  render(
    <MemoryRouter initialEntries={[path]}>
      <AuthProvider>
        <Grab />
      </AuthProvider>
    </MemoryRouter>,
  )
  await act(async () => {}) // the provider's /api/auth/status read lands
  return app
}

describe('a sign-in that ran out before the app opened', () => {
  it('goes to sign in, tells the lifetime, and goes back to the deep link after signing in', async () => {
    localStorage.setItem('agenttel_token', ranOutToken(60))
    const app = await openAt('/slos/checkout-latency?window=7d&tab=burn#history')
    expect(app.where).toBe('/login')
    expect(localStorage.getItem('agenttel_token')).toBeNull()
    expect(readSignedOutAfter()).toBe(60)

    await act(() => app.auth!.login('admin', 'a-password'))
    expect(app.where).toBe('/slos/checkout-latency?window=7d&tab=burn#history')
    // Told once: nothing is kept for the next sign-in
    expect(sessionStorage.getItem(NOTE_KEY)).toBeNull()
    expect(sessionStorage.getItem(RETURN_KEY)).toBeNull()
  })

  it('keeps an eight-hour lifetime as 480 minutes', async () => {
    localStorage.setItem('agenttel_token', ranOutToken(480))
    await openAt('/slos')
    expect(readSignedOutAfter()).toBe(480)
  })
})

describe('no sign-in ran out', () => {
  it('tells nothing on a plain first visit, and signing in lands on the default page', async () => {
    const app = await openAt('/slos/checkout-latency')
    expect(app.where).toBe('/login')
    expect(readSignedOutAfter()).toBeNull()
    await act(() => app.auth!.login('admin', 'a-password'))
    expect(app.where).toBe('/')
  })

  it('tells nothing after a self sign-out, and keeps no page', async () => {
    localStorage.setItem('agenttel_token', goodToken())
    // Left from an earlier sign-in that ran out in this tab
    sessionStorage.setItem(NOTE_KEY, '60')
    sessionStorage.setItem(RETURN_KEY, '/slos')
    const app = await openAt('/slos/checkout-latency?window=7d')
    expect(app.where).toBe('/slos/checkout-latency?window=7d')

    await act(async () => app.auth!.logout())
    // It ends on the sign-in page, which says nothing
    expect(app.where).toBe('/login')
    expect(readSignedOutAfter()).toBeNull()
    expect(takeReturnPath()).toBeNull()

    await act(() => app.auth!.login('admin', 'a-password'))
    expect(app.where).toBe('/')
  })
})

describe('signing in goes back only to a page of this app', () => {
  it.each([
    ['https://evil.example/slos'],
    ['//evil.example'],
    ['/\\evil.example'],
    ['javascript:alert(1)'],
    ['/%2F%2Fevil.example'],
    ['/%5Cevil.example'],
    ['%2F%2Fevil.example'],
    ['/%252F%252Fevil.example'],
    ['/login'],
  ])('lands on the default page for a kept %j', async kept => {
    sessionStorage.setItem(RETURN_KEY, kept)
    const app = await openAt('/login')
    await act(() => app.auth!.login('admin', 'a-password'))
    expect(app.where).toBe('/')
  })
})

describe('a login that ends while the app is open', () => {
  const at = (path: string, search = '', hash = '') => {
    const location = {
      origin: 'http://localhost:3000',
      pathname: path,
      search,
      hash,
      href: `http://localhost:3000${path}${search}${hash}`,
    }
    vi.stubGlobal('location', location)
    return location
  }

  it('ran out: keeps the lifetime and the page, and goes to sign in', () => {
    const location = at('/slos/checkout-latency', '?window=7d', '#history')
    localStorage.setItem('agenttel_token', ranOutToken(60))
    sendToSignIn()
    expect(location.href).toBe('/login')
    expect(localStorage.getItem('agenttel_token')).toBeNull()
    expect(readSignedOutAfter()).toBe(60)
    expect(takeReturnPath()).toBe('/slos/checkout-latency?window=7d#history')
  })

  it("refused for another reason (a changed signing key, a removed account): keeps the page, tells nothing", () => {
    const location = at('/slos/checkout-latency')
    localStorage.setItem('agenttel_token', goodToken())
    sendToSignIn()
    expect(location.href).toBe('/login')
    expect(readSignedOutAfter()).toBeNull()
    expect(takeReturnPath()).toBe('/slos/checkout-latency')
  })

  it('with no sign-in held, keeps nothing', () => {
    at('/slos')
    sendToSignIn()
    expect(readSignedOutAfter()).toBeNull()
    expect(takeReturnPath()).toBeNull()
  })

  it('a 401 from a route that answers without the envelope does the same', async () => {
    const location = at('/settings', '?section=account')
    localStorage.setItem('agenttel_token', ranOutToken(60))
    vi.spyOn(globalThis, 'fetch').mockImplementation(() => answer(401, { detail: 'Invalid or expired token' }))
    await expect(api.getMe()).rejects.toThrow()
    expect(location.href).toBe('/login')
    expect(readSignedOutAfter()).toBe(60)
    expect(takeReturnPath()).toBe('/settings?section=account')
  })
})

describe('another tab drops the shared token', () => {
  const dropIn = (key: string | null) => {
    localStorage.removeItem('agenttel_token')
    window.dispatchEvent(new StorageEvent('storage', { key, newValue: null, storageArea: localStorage }))
  }

  it("after this tab's sign-in ran out: this tab keeps the lifetime and its page", async () => {
    const token = ranOutToken(60)
    vi.spyOn(Date, 'now').mockReturnValue(Date.now() - 5000) // still good when the app opens
    localStorage.setItem('agenttel_token', token)
    window.history.replaceState(null, '', '/services/checkout?window=7d#errors')
    await openAt('/services/checkout?window=7d#errors')
    vi.mocked(Date.now).mockRestore() // then it runs out
    act(() => dropIn('agenttel_token'))
    expect(readSignedOutAfter()).toBe(60)
    // This tab's own 401 then finds no token, and keeps what it has
    sendToSignIn()
    expect(readSignedOutAfter()).toBe(60)
    expect(takeReturnPath()).toBe('/services/checkout?window=7d#errors')
    window.history.replaceState(null, '', '/')
  })

  it('by signing out, while the sign-in is still good: this tab tells nothing and keeps nothing', async () => {
    localStorage.setItem('agenttel_token', goodToken())
    window.history.replaceState(null, '', '/services/checkout')
    await openAt('/services/checkout')
    act(() => dropIn('agenttel_token'))
    expect(readSignedOutAfter()).toBeNull()
    expect(takeReturnPath()).toBeNull()
    window.history.replaceState(null, '', '/')
  })

  it('a sign-in in another tab forgets what this tab kept', async () => {
    const token = goodToken()
    localStorage.setItem('agenttel_token', token)
    await openAt('/services')
    sessionStorage.setItem(NOTE_KEY, '60')
    sessionStorage.setItem(RETURN_KEY, '/services')
    localStorage.setItem('agenttel_token', `${token}x`)
    act(() => {
      window.dispatchEvent(new StorageEvent('storage', { key: 'agenttel_token', newValue: `${token}x`, storageArea: localStorage }))
    })
    expect(readSignedOutAfter()).toBeNull()
    expect(takeReturnPath()).toBeNull()
  })
})
