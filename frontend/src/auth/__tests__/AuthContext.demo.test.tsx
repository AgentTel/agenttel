import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { AuthProvider } from '../AuthContext'
import { useAuth } from '../useAuth'

function Where() {
  const { readOnlyDemo, authEnabled, quickstartUrl, firstRun } = useAuth()
  return (
    <output data-testid="where">
      {`${useLocation().pathname} demo=${readOnlyDemo} auth=${authEnabled} start=${quickstartUrl} first=${firstRun}`}
    </output>
  )
}

function serve(status: object) {
  vi.spyOn(globalThis, 'fetch').mockResolvedValue(new Response(JSON.stringify({ data: status, error: null })))
}

function renderAt(path: string) {
  render(
    <MemoryRouter initialEntries={[path]}>
      <AuthProvider>
        <Where />
      </AuthProvider>
    </MemoryRouter>,
  )
}

describe('signing in, and the read-only demo (#242)', () => {
  afterEach(() => vi.restoreAllMocks())

  it('lets a demo visitor read without an account', async () => {
    serve({ auth_enabled: true, signup_enabled: false, read_only_demo: true, quickstart_url: 'https://example.test/start' })
    renderAt('/slos')
    expect(await screen.findByText('/slos demo=true auth=true start=https://example.test/start first=false')).toBeInTheDocument()
  })

  it('still sends someone without a token to sign in on an ordinary install', async () => {
    serve({ auth_enabled: true, signup_enabled: false, read_only_demo: false, quickstart_url: null })
    renderAt('/slos')
    expect(await screen.findByText(/^\/login demo=false/)).toBeInTheDocument()
  })

  it('reads first_run from the status, and takes a server without it as false', async () => {
    serve({ auth_enabled: true, signup_enabled: false, read_only_demo: false, quickstart_url: null, first_run: true })
    renderAt('/login')
    expect(await screen.findByText(/first=true$/)).toBeInTheDocument()
  })
})
