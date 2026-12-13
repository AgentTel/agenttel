import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { BrowserRouter } from 'react-router-dom'

// The whole sign-in path as the app runs it: the real router, the real AuthProvider with its redirects, the real
// /login route and its guard, and the real sign-in page. Only the layout's chrome and the page signed in to are stubbed.
vi.mock('@extensions', () => ({ extensions: { routes: [], landing: null } }))
vi.mock('../components/layout', () => ({
  SidebarProvider: ({ children }: { children: ReactNode }) => children,
  PageTitleProvider: ({ children }: { children: ReactNode }) => children,
  Sidebar: () => null,
  TopBar: () => null,
  UnderDrawer: ({ children }: { children: ReactNode }) => children,
  useSidebar: () => ({ collapsed: false }),
}))
vi.mock('../components/CommandPalette', () => ({ CommandPalette: () => null }))
vi.mock('../components/ChatPanelWrapper', () => ({ ChatPanelWrapper: () => null }))
vi.mock('../contexts/LLMStatusContext', () => ({
  LLMStatusProvider: ({ children }: { children: ReactNode }) => children,
}))
vi.mock('../contexts/FeedContext', () => ({
  FeedProvider: ({ children }: { children: ReactNode }) => children,
}))
vi.mock('../components/decisions/held', () => ({ sendHeld: () => Promise.resolve([]) }))
vi.mock('../pages/AgentHome', () => ({ AgentHome: () => <p>home page</p> }))
vi.mock('../pages/SloDetail', () => ({ SloDetail: () => <p>slo page</p> }))
vi.mock('../pages/NotFound', () => ({ NotFound: () => <p>not found page</p> }))

import { App } from '../App'
import { goodToken, ranOutToken } from '../auth/__tests__/tokens'

const DEEP_LINK = '/slos/checkout-latency?window=7d&tab=burn#history'
const NOTE = 'You were signed out after 60 minutes. Sign in again to go back to where you were.'

const answer = (status: number, body: unknown) =>
  Promise.resolve(new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } }))

afterEach(() => {
  vi.restoreAllMocks()
  localStorage.clear()
  sessionStorage.clear()
  window.history.replaceState(null, '', '/')
})

const where = () => window.location.pathname + window.location.search + window.location.hash

/** The app opened at `path` in the browser, with sign-in on and /api/auth/login answered with a fresh token. */
function openAt(path: string) {
  window.history.replaceState(null, '', path)
  vi.spyOn(globalThis, 'fetch').mockImplementation(input =>
    String(input).endsWith('/api/auth/login')
      ? answer(200, { access_token: goodToken(), token_type: 'bearer', expires_in: 3600 })
      : answer(200, { data: { auth_enabled: true, signup_enabled: false, first_run: false } }),
  )
  render(
    <BrowserRouter>
      <App />
    </BrowserRouter>,
  )
}

async function signIn() {
  const user = userEvent.setup()
  await user.type(await screen.findByLabelText('Email or username'), 'admin')
  await user.type(screen.getByLabelText('Password'), 'a-password')
  await user.click(screen.getByRole('button', { name: 'Sign in' }))
}

/** The note's whole text, as a person reads it. */
function noteText(): string | null {
  return screen.queryByText(/^You were signed out after /)?.closest('p')?.textContent ?? null
}

describe('a sign-in that ran out, through the whole app', () => {
  it('shows the note on the sign-in page, and signing in goes back to the deep link', async () => {
    localStorage.setItem('agenttel_token', ranOutToken(60))
    openAt(DEEP_LINK)
    await screen.findByLabelText('Email or username')
    expect(window.location.pathname).toBe('/login')
    expect(noteText()).toBe(NOTE)

    await signIn()
    expect(await screen.findByText('slo page')).toBeInTheDocument()
    expect(where()).toBe(DEEP_LINK)
  })

  it('a plain first visit shows no note, and signing in lands on the default page', async () => {
    openAt('/slos/checkout-latency')
    await screen.findByLabelText('Email or username')
    expect(screen.queryByText(/signed out/)).not.toBeInTheDocument()

    await signIn()
    expect(await screen.findByText('home page')).toBeInTheDocument()
    await waitFor(() => expect(where()).toBe('/'))
  })

  it('a kept page that is not one of this app\'s lands on the default page', async () => {
    sessionStorage.setItem('agenttel_return_to', '/.//evil.example')
    openAt('/login')
    await signIn()
    expect(await screen.findByText('home page')).toBeInTheDocument()
    expect(window.location.origin).toBe('http://localhost:3000')
    await waitFor(() => expect(where()).toBe('/'))
  })
})
