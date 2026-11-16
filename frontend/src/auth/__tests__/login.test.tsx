import { describe, it, expect, vi, afterEach } from 'vitest'
import { act, render } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { useContext } from 'react'

vi.mock('../../components/decisions/held', () => ({ sendHeld: () => Promise.resolve([]) }))

import { AuthContext, AuthProvider, type AuthContextValue } from '../AuthContext'

const STATUS = new Response(JSON.stringify({ data: { auth_enabled: true, signup_enabled: false } }))

afterEach(() => {
  vi.restoreAllMocks()
  localStorage.clear()
})

/** The provider's login, with /api/auth/login answered by ``answer``. */
async function loginAnswered(answer: () => Promise<Response>): Promise<AuthContextValue['login']> {
  vi.spyOn(globalThis, 'fetch').mockImplementation(input =>
    String(input).endsWith('/api/auth/login') ? answer() : Promise.resolve(STATUS.clone()),
  )
  let login: AuthContextValue['login'] = async () => {}
  function Grab() {
    login = useContext(AuthContext)!.login
    return null
  }
  render(
    <MemoryRouter>
      <AuthProvider>
        <Grab />
      </AuthProvider>
    </MemoryRouter>,
  )
  await act(async () => {}) // the provider's /api/auth/status read lands
  return login
}

const json = (status: number, body: unknown) =>
  () => Promise.resolve(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }))

describe('signing in', () => {
  it("passes on the server's own sentence", async () => {
    const login = await loginAnswered(json(401, { detail: 'Invalid username or password' }))
    await expect(login('jane@example.com', 'a-password')).rejects.toThrow('Invalid username or password')
  })

  it('keeps the token of a sign-in', async () => {
    const login = await loginAnswered(json(200, { access_token: 'header.e30.sig', token_type: 'bearer', expires_in: 3600 }))
    await act(() => login('jane@example.com', 'a-password'))
    expect(localStorage.getItem('agenttel_token')).toBe('header.e30.sig')
  })

  it.each([
    // A name longer than the server takes is a 422 listing what failed: never "[object Object]"
    ['a list of field errors', json(422, { detail: [{ loc: ['body', 'username'], msg: 'String should have at most 254 characters' }] })],
    ['an object', json(400, { detail: { reason: 'x' } })],
    ['no detail', json(429, { error: 'Rate limit exceeded' })],
    ['a body that is not JSON', () => Promise.resolve(new Response('Internal Server Error', { status: 500 }))],
    // A proxy answering for the server with the app's own page, or a success with no token
    ['a success that is not JSON', () => Promise.resolve(new Response('<!doctype html><html></html>', { status: 200 }))],
    ['a success with no token', json(200, { token_type: 'bearer' })],
  ])('says "Login failed" for %s, and keeps no token', async (_, answer) => {
    const login = await loginAnswered(answer)
    await expect(login('jane@example.com', 'a-password')).rejects.toThrow('Login failed')
    expect(localStorage.getItem('agenttel_token')).toBeNull()
  })
})
