import { afterEach, describe, it, expect, vi } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { MemoryRouter, useLocation, useNavigate, useNavigationType } from 'react-router-dom'

// The app as it holds a drill-down the URL names before the page has the panel: a signed-in user, the layout's chrome
// stubbed, the chat's way in through its context as the sidebar's Ask Agent goes, and the SLO page still loading
vi.mock('../auth/AuthContext', () => ({
  AuthProvider: ({ children }: { children: ReactNode }) => children,
}))
// The sign-in check answered (authEnabled true), or still on its way (null)
const auth = vi.hoisted(() => ({ enabled: true as boolean | null }))
vi.mock('../auth/useAuth', () => ({
  useAuth: () => ({
    isAuthenticated: true,
    authEnabled: auth.enabled,
    readOnlyDemo: false,
    quickstartUrl: null,
    user: { username: 'admin', role: 'admin' },
  }),
}))
vi.mock('@extensions', () => ({ extensions: { routes: [], landing: null } }))
vi.mock('../components/layout', () => ({
  SidebarProvider: ({ children }: { children: ReactNode }) => children,
  PageTitleProvider: ({ children }: { children: ReactNode }) => children,
  Sidebar: () => null,
  TopBar: () => null,
  useSidebar: () => ({ collapsed: false }),
}))
vi.mock('../components/CommandPalette', () => ({ CommandPalette: () => null }))
vi.mock('../components/ChatPanelWrapper', async () => {
  const { useChatPanel } = await import('../contexts/ChatPanelContext')
  return {
    ChatPanelWrapper: () => {
      const { isOpen, open } = useChatPanel()
      return (
        <button type="button" aria-pressed={isOpen} onClick={() => open()}>
          Ask Agent
        </button>
      )
    },
  }
})
vi.mock('../contexts/LLMStatusContext', () => ({
  LLMStatusProvider: ({ children }: { children: ReactNode }) => children,
}))
vi.mock('../contexts/FeedContext', () => ({
  FeedProvider: ({ children }: { children: ReactNode }) => children,
}))
vi.mock('../pages/SloDetail', () => ({ SloDetail: () => <p>Loading the SLO</p> }))
vi.mock('../pages/Slos', () => ({ Slos: () => <p>SLO list</p> }))
vi.mock('../pages/ServicesViews', () => ({ ServicesViews: () => <p>services page</p> }))

import { App } from '../App'

const DRILL = 'drill=errors&dfrom=2026-11-12T15%3A00%3A00Z&dto=2026-11-12T15%3A15%3A00Z'

let back = () => {}
function CurrentUrl() {
  const { pathname, search } = useLocation()
  const navigate = useNavigate()
  back = () => navigate(-1)
  return (
    <output data-testid="url" data-action={useNavigationType()}>
      {pathname + search}
    </output>
  )
}
const url = () => screen.getByTestId('url')
const askAgent = () => screen.getByRole('button', { name: 'Ask Agent' })

afterEach(() => {
  localStorage.clear()
  auth.enabled = true
})

describe('a drill-down the URL names, held by the app before its page has the panel', () => {
  it('a link to an SLO’s, the page still loading: the chat opening takes drill= out of the link’s entry in place, and opens', async () => {
    const user = userEvent.setup()
    render(
      <MemoryRouter initialEntries={['/slos', `/slos/slo-1?from=now-24h&${DRILL}`]} initialIndex={1}>
        <App />
        <CurrentUrl />
      </MemoryRouter>,
    )
    expect(await screen.findByText('Loading the SLO')).toBeInTheDocument()
    await user.click(askAgent())
    expect(url().textContent).toBe('/slos/slo-1?from=now-24h')
    expect(url()).toHaveAttribute('data-action', 'REPLACE')
    expect(askAgent()).toHaveAttribute('aria-pressed', 'true')
    expect(localStorage.getItem('agenttel_chat_open')).toBe('true')
    // No entry pushed, none gone back
    await act(async () => back())
    expect(url().textContent).toBe('/slos')
  })

  it('a link to an SLO’s, the sign-in check still on its way: Escape takes drill= out of the link’s entry in place, and Back goes to the entry before', async () => {
    auth.enabled = null
    render(
      <MemoryRouter initialEntries={['/slos', `/slos/slo-1?from=now-24h&${DRILL}`]} initialIndex={1}>
        <App />
        <CurrentUrl />
      </MemoryRouter>,
    )
    expect(await screen.findByText('Loading...')).toBeInTheDocument()
    expect(screen.queryByText('Loading the SLO')).not.toBeInTheDocument()
    fireEvent.keyDown(document.body, { key: 'Escape', code: 'Escape' })
    expect(url().textContent).toBe('/slos/slo-1?from=now-24h')
    expect(url()).toHaveAttribute('data-action', 'REPLACE')
    await act(async () => back())
    expect(url().textContent).toBe('/slos')
  })

  it('a page that keeps none, drill= in its URL all the same: the chat opens, and the URL stays as it is', async () => {
    const user = userEvent.setup()
    render(
      <MemoryRouter initialEntries={[`/services?${DRILL}`]}>
        <App />
        <CurrentUrl />
      </MemoryRouter>,
    )
    expect(await screen.findByText('services page')).toBeInTheDocument()
    await user.click(askAgent())
    expect(askAgent()).toHaveAttribute('aria-pressed', 'true')
    expect(url().textContent).toBe(`/services?${DRILL}`)
    expect(url()).toHaveAttribute('data-action', 'POP')
  })
})
