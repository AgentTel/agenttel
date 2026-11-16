import { describe, it, expect, vi, afterEach } from 'vitest'
import { act, render } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { useContext } from 'react'

vi.mock('../../components/decisions/held', () => ({ sendHeld: () => Promise.resolve([]) }))

import { AuthContext, AuthProvider, type AuthContextValue } from '../AuthContext'

const FALLBACK = "Couldn't create your account. Try again."
const STATUS = new Response(JSON.stringify({ data: { auth_enabled: true, signup_enabled: true } }))

afterEach(() => {
  vi.restoreAllMocks()
  localStorage.clear()
})

/** The provider's signup, with /api/auth/signup answered by ``answer``. */
async function signupAnswered(answer: () => Promise<Response>): Promise<AuthContextValue['signup']> {
  vi.spyOn(globalThis, 'fetch').mockImplementation(input =>
    String(input).endsWith('/api/auth/signup') ? answer() : Promise.resolve(STATUS.clone()),
  )
  let signup: AuthContextValue['signup'] = async () => {}
  function Grab() {
    signup = useContext(AuthContext)!.signup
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
  return signup
}

const json = (status: number, body: unknown) =>
  () => Promise.resolve(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }))

describe('signing up', () => {
  it("passes on the server's own sentence", async () => {
    const signup = await signupAnswered(json(409, { detail: 'That team name is taken. Pick another.' }))
    await expect(signup('Jane Smith', 'jane@example.com', 'a-long-password', 'Payments'))
      .rejects.toThrow('That team name is taken. Pick another.')
  })

  it('sends the team name as company_name', async () => {
    const signup = await signupAnswered(json(201, { access_token: 'header.e30.sig' }))
    await act(() => signup('Jane Smith', 'jane@example.com', 'a-long-password', 'Payments'))
    const call = vi.mocked(globalThis.fetch).mock.calls.find(([url]) => String(url).endsWith('/api/auth/signup'))!
    expect(JSON.parse(String(call[1]!.body))).toEqual({
      name: 'Jane Smith', email: 'jane@example.com', password: 'a-long-password', company_name: 'Payments',
    })
  })

  it.each([
    // A 422 lists what failed validation: never "[object Object]"
    ['a list of field errors', json(422, { detail: [{ loc: ['body', 'name'], msg: 'String should have at least 2 characters' }] })],
    ['an object', json(400, { detail: { reason: 'x' } })],
    ['no detail', json(429, { error: 'Rate limit exceeded' })],
    ['a body that is not JSON', () => Promise.resolve(new Response('Internal Server Error', { status: 500 }))],
    ['null', json(500, null)],
    ['no answer at all', () => Promise.reject(new TypeError('Failed to fetch'))],
  ])("says it couldn't create the account for %s", async (_, answer) => {
    const signup = await signupAnswered(answer)
    await expect(signup('Jane Smith', 'jane@example.com', 'a-long-password', 'Payments')).rejects.toThrow(FALLBACK)
  })

  it.each([
    // A proxy answering for the server with the app's own page
    ['a page that is not JSON', () => Promise.resolve(new Response('<!doctype html><html></html>', { status: 200 }))],
    ['no token', json(201, { token_type: 'bearer' })],
    ['a token that is not a string', json(201, { access_token: { value: 'x' } })],
  ])('says it couldn\'t create the account, and keeps no token, for a success with %s', async (_, answer) => {
    const signup = await signupAnswered(answer)
    await expect(signup('Jane Smith', 'jane@example.com', 'a-long-password', 'Payments')).rejects.toThrow(FALLBACK)
    expect(localStorage.getItem('agenttel_token')).toBeNull()
  })
})
