import { describe, it, expect, vi, afterEach } from 'vitest'
import { act, render } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { useContext } from 'react'

const sent: string[] = []
vi.mock('../../components/decisions/held', () => ({
  // What the token is when held decisions are sent: they must go before it's cleared
  sendHeld: () => {
    sent.push(localStorage.getItem('agenttel_token') ?? 'no token')
    return Promise.resolve([])
  },
}))

import { AuthContext, AuthProvider } from '../AuthContext'

afterEach(() => {
  vi.restoreAllMocks()
  localStorage.clear()
  sent.length = 0
})

describe('signing out', () => {
  it('sends decisions still waiting for Undo while the token still works', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ data: { auth_enabled: true } })))
    localStorage.setItem('agenttel_token', 'header.e30.sig')
    let logout = () => {}
    function Grab() {
      logout = useContext(AuthContext)!.logout
      return null
    }
    render(
      <MemoryRouter>
        <AuthProvider>
          <Grab />
        </AuthProvider>
      </MemoryRouter>,
    )
    await act(async () => logout())
    expect(sent).toEqual(['header.e30.sig'])
    expect(localStorage.getItem('agenttel_token')).toBeNull()
  })
})
