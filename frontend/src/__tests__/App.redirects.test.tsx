import { describe, it, expect, vi } from 'vitest'
import { act, render, screen, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { MemoryRouter, useLocation, useNavigate, type NavigateFunction } from 'react-router-dom'

// A signed-in user, with the layout's chrome and the destination pages stubbed: this is
// only about where an old URL ends up
vi.mock('../auth/AuthContext', () => ({
  AuthProvider: ({ children }: { children: ReactNode }) => children,
}))
vi.mock('../auth/useAuth', () => ({
  useAuth: () => ({
    isAuthenticated: true,
    authEnabled: true,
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
vi.mock('../pages/AgentHome', () => ({ AgentHome: () => <p>home page</p> }))
vi.mock('../pages/ServicesViews', () => ({ ServicesViews: () => <p>services page</p> }))
vi.mock('../pages/Decisions', () => ({ Decisions: () => <p>decisions page</p> }))
vi.mock('../pages/Settings', () => ({ Settings: () => <p>settings page</p> }))
vi.mock('../pages/NotFound', () => ({ NotFound: () => <p>not found page</p> }))

import { App } from '../App'

function CurrentUrl() {
  const { pathname, search } = useLocation()
  return <output data-testid="url">{pathname + search}</output>
}

describe('old URLs kept for bookmarks', () => {
  it.each([
    ['/metrics', '/services', 'services page'],
    ['/approvals', '/decisions', 'decisions page'],
    ['/topology', '/services?view=map', 'services page'],
    ['/data-sources', '/settings/connect', 'settings page'],
    ['/llm-usage', '/settings/usage', 'settings page'],
    ['/dashboard', '/', 'home page'],
    ['/feed', '/', 'home page'],
    ['/onboarding', '/', 'home page'],
  ])('%s goes to %s', async (from, to, page) => {
    render(
      <MemoryRouter initialEntries={[from]}>
        <App />
        <CurrentUrl />
      </MemoryRouter>,
    )

    expect(await screen.findByText(page)).toBeInTheDocument()
    await waitFor(() => expect(screen.getByTestId('url').textContent).toBe(to))
  })

  it('an unknown URL still reaches the not found page, so the cases above mean something', async () => {
    render(
      <MemoryRouter initialEntries={['/no-such-place']}>
        <App />
        <CurrentUrl />
      </MemoryRouter>,
    )

    expect(await screen.findByText('not found page')).toBeInTheDocument()
    expect(screen.getByTestId('url').textContent).toBe('/no-such-place')
  })
})

describe('a link to another page', () => {
  it('opens it at its top, however far down the page before it was', async () => {
    // jsdom never scrolls: the window's scroll is a number here
    let scrolled = 0
    Object.defineProperty(window, 'scrollY', { configurable: true, get: () => scrolled })
    const scrollTo = vi.fn((_x: number, y: number) => { scrolled = y })
    Object.defineProperty(window, 'scrollTo', { configurable: true, writable: true, value: scrollTo })
    let navigate: NavigateFunction = () => {}
    function Navigator() {
      navigate = useNavigate()
      return null
    }
    render(
      <MemoryRouter initialEntries={['/']}>
        <App />
        <Navigator />
      </MemoryRouter>,
    )
    expect(await screen.findByText('home page')).toBeInTheDocument()
    scrolled = 900

    act(() => {
      navigate('/services')
    })

    expect(await screen.findByText('services page')).toBeInTheDocument()
    expect(scrollTo).toHaveBeenCalledWith(0, 0)
    expect(window.scrollY).toBe(0)
  })
})
