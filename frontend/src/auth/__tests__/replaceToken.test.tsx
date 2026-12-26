import { describe, it, expect, vi, afterEach } from 'vitest'
import { act, render } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { useContext } from 'react'

import { AuthContext, AuthProvider } from '../AuthContext'
import { goodToken } from './tokens'

afterEach(() => {
  vi.restoreAllMocks()
  localStorage.clear()
})

describe('replacing the token after a password change', () => {
  it('stores the new token, so the next request and a reload use it', async () => {
    vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ data: { auth_enabled: true } })))
    localStorage.setItem('agenttel_token', 'header.e30.sig')
    const fresh = goodToken()
    let auth: { replaceToken: (t: string) => void; token: string | null } | null = null
    function Grab() {
      auth = useContext(AuthContext)!
      return null
    }
    render(
      <MemoryRouter>
        <AuthProvider>
          <Grab />
        </AuthProvider>
      </MemoryRouter>,
    )
    await act(async () => auth!.replaceToken(fresh))
    expect(localStorage.getItem('agenttel_token')).toBe(fresh)
    expect(auth!.token).toBe(fresh)
  })
})
