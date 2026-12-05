import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { buttonClassName } from '@/ui/Button'
import { ok, refused, stubApi, type ApiStub } from '@/test/apiStub'

// Skip to content (WCAG 2.4.1 Bypass Blocks), in the app's own layout: the top bar, the sidebar and the chat's layer
// are the real ones, so Tab meets them in the order a person does. A signed-in user; the API is answered in the test.
vi.mock('../auth/AuthContext', () => ({
  AuthProvider: ({ children }: { children: ReactNode }) => children,
}))
vi.mock('../auth/useAuth', () => ({
  useAuth: () => ({
    isAuthenticated: true,
    authEnabled: true,
    readOnlyDemo: false,
    quickstartUrl: null,
    firstRun: false,
    signupEnabled: false,
    user: { id: 'u1', username: 'admin', role: 'admin', tenant_id: 't1' },
    logout: vi.fn(),
  }),
}))
vi.mock('../hooks/useWebSocket', () => ({ useWebSocket: () => ({ connected: false, lastEvent: null, events: [] }) }))
vi.mock('echarts-for-react/lib/core', () => ({ default: () => null }))

import { App } from '../App'

const SLO = {
  id: 'slo-1',
  name: 'storefront-products-availability',
  service_name: 'storefront',
  operation_name: 'GET /products',
  slo_type: 'availability',
  target: 0.999,
  objective: 0.999,
  threshold_ms: null,
  statement: '99.9% availability',
  statement_short: '99.9%',
  bad_noun: 'failed requests',
  window_days: 30,
  created_by: 'slo-agent',
}

/** Answers that never come: a page that reads them stays loading. */
const never = () => new Promise<never>(() => {})

function Where() {
  const { pathname, search, hash } = useLocation()
  return <output data-testid="where">{pathname + search + hash}</output>
}

function renderApp(path: string) {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[path]}>
        <App />
        <Where />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const skipLink = () => screen.getByRole('link', { name: 'Skip to content' })

// A page's code comes in lazily, slower the first time and on a busy machine
const LOADS = { timeout: 5_000 }
vi.setConfig({ testTimeout: 20_000 })

let api: ApiStub

beforeEach(() => {
  // cmdk and the chat scroll their lists; jsdom has no layout to scroll
  Element.prototype.scrollIntoView = () => {}
  api = stubApi({
    'GET /api/slos': () => ok([SLO]),
    'GET /api/slos/:id/budget': () => never(),
  })
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('Skip to content', () => {
  it('is the first Tab stop on a signed-in page, before the chat panel, the top bar and the sidebar', async () => {
    const user = userEvent.setup()
    renderApp('/decisions')
    await screen.findByRole('heading', { level: 1, name: 'Decisions' }, LOADS)

    await user.tab()
    expect(document.activeElement).toBe(skipLink())
    const after = (el: Element) => (skipLink().compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING) !== 0
    expect(after(screen.getByRole('banner'))).toBe(true)
    expect(after(screen.getByRole('complementary', { name: 'Main navigation' }))).toBe(true)

    // Then on to the top bar, as before. The closed chat panel ahead of it is inert, which jsdom tabs into all the same
    // and a browser doesn't
    do await user.tab()
    while (document.activeElement?.closest('[inert]'))
    expect(screen.getByRole('banner')).toContainElement(document.activeElement as HTMLElement)
  })

  it('is hidden until it has focus, then shows as the design system’s secondary button with its ring', async () => {
    renderApp('/decisions')
    await screen.findByRole('heading', { level: 1, name: 'Decisions' }, LOADS)

    // Visually hidden while it hasn't focus, and still read out (sr-only, not display: none): the browser spec
    // (e2e/skip-link.spec.ts) checks how it draws
    expect(skipLink()).toHaveClass('[&:not(:focus)]:sr-only')
    expect(skipLink()).toBeVisible()
    expect(skipLink().className).toContain(buttonClassName('secondary'))
  })

  it.each([
    ['/', 'Home', 'hidden'],
    ['/decisions', 'Decisions', 'fits'],
    ['/slos', 'SLOs', 'fits'],
    ['/services', 'Services', 'fits'],
    ['/report', 'Reliability report', 'fits'],
    ['/settings/general', 'General', 'fits'],
    ['/traces', 'Traces', 'fits'],
  ])('on %s, Enter on it moves focus to the page’s heading, %s, and leaves the URL as it was', async (path, heading, box) => {
    const user = userEvent.setup()
    renderApp(path)
    const h1 = await screen.findByRole('heading', { level: 1, name: heading }, LOADS)

    await user.tab()
    expect(document.activeElement).toBe(skipLink())
    await user.keyboard('{Enter}')

    expect(document.activeElement).toBe(h1)
    // Its ring fits its words: as wide as they are, not the column (w-fit), and never wider than the column (max-w-full).
    // Home's heading is visually hidden, its 1 px box (sr-only) as it was. The browser spec measures the ring
    if (box === 'fits') expect(h1).toHaveClass('w-fit', 'max-w-full')
    else {
      expect(h1).toHaveClass('sr-only')
      expect(h1).not.toHaveClass('w-fit')
    }
    // Focus from a script only: never a Tab stop of its own, and focusable only while it has focus
    expect(h1).toHaveAttribute('tabindex', '-1')
    expect(screen.getByTestId('where').textContent).toBe(path)
    act(() => h1.blur())
    expect(h1).not.toHaveAttribute('tabindex')
  })

  it.each([
    ['an unknown page', '/no-such-page', '404'],
    ['an unknown SLO', '/slos/no-such-slo', 'SLO not found'],
  ])('on %s, the heading centred on the page stays centred as its ring fits its words', async (_what, path, heading) => {
    api.use({ 'GET /api/slos/:id/budget': () => refused(404, 'SLO not found') })
    const user = userEvent.setup()
    renderApp(path)
    const h1 = await screen.findByRole('heading', { level: 1, name: heading }, LOADS)

    await user.tab()
    await user.keyboard('{Enter}')
    expect(document.activeElement).toBe(h1)
    // As wide as its words, then centred in the line as its words were: the browser spec measures where it lands
    expect(h1).toHaveClass('w-fit', 'max-w-full', 'mx-auto')
  })

  it('a click on the page’s heading leaves focus where it was: the heading takes focus from Skip to content only', async () => {
    const user = userEvent.setup()
    renderApp('/decisions')
    const h1 = await screen.findByRole('heading', { level: 1, name: 'Decisions' }, LOADS)
    expect(h1).not.toHaveAttribute('tabindex')

    await user.click(h1)
    expect(document.activeElement).toBe(document.body)

    // After Skip to content and away again, the same
    await user.tab()
    await user.keyboard('{Enter}')
    expect(document.activeElement).toBe(h1)
    await user.tab()
    expect(h1).not.toHaveAttribute('tabindex')
    await user.click(h1)
    expect(document.activeElement).not.toBe(h1)
  })

  it('on a phone with the menu open, is out of reach with the page it goes to (inert under the drawer)', async () => {
    const width = window.innerWidth
    Object.defineProperty(window, 'innerWidth', { configurable: true, value: 390 })
    try {
      const user = userEvent.setup()
      renderApp('/decisions')
      await screen.findByRole('heading', { level: 1, name: 'Decisions' }, LOADS)
      expect(skipLink().closest('[inert]')).toBeNull()

      await user.click(screen.getByRole('button', { name: 'Main navigation' }))

      expect(skipLink().closest('[inert]')).not.toBeNull()
      expect(screen.getByRole('main').closest('[inert]')).not.toBeNull()
    } finally {
      Object.defineProperty(window, 'innerWidth', { configurable: true, value: width })
    }
  })

  it('with the page still loading and no heading yet, Enter moves focus to the page itself', async () => {
    const user = userEvent.setup()
    renderApp('/slos/slo-1')
    await screen.findByLabelText('Loading the SLO', {}, LOADS)
    expect(screen.queryByRole('heading', { level: 1 })).toBeNull()

    await user.tab()
    expect(document.activeElement).toBe(skipLink())
    await user.keyboard('{Enter}')

    const main = screen.getByRole('main')
    expect(document.activeElement).toBe(main)
    // Focusable for as long as it has focus: never a Tab stop
    act(() => main.blur())
    expect(main).not.toHaveAttribute('tabindex')
  })
})
