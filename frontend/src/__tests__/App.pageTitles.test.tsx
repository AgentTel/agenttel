import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, render, screen, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useNavigate, type NavigateFunction } from 'react-router-dom'
import { ok, stubApi, type StubResponse } from '@/test/apiStub'

// Each tab's title (WCAG 2.4.2 Page Titled): the page's own heading, then "AgentTel", on every signed-in page; a Settings
// section's heading, then "Settings · AgentTel", as its breadcrumb names it; "Sign in · AgentTel" and "Sign up · AgentTel"
// on the sign-in and sign-up pages; and index.html's "AgentTel" while a page has no heading yet. The pages are the real
// ones, the API answered in the test; the layout's chrome is stubbed, as it names nothing here.

// The title index.html gives, before any page has set one: read from the file itself
const BASE = await vi.hoisted(async () => {
  const { default: html } = await import('../../index.html?raw')
  document.title = new DOMParser().parseFromString(html, 'text/html').title
  return document.title
})

// Signed in, unless a test signs out; sign-up off, unless a test turns it on
const auth = vi.hoisted(() => ({ signedIn: true, signupEnabled: false }))
vi.mock('../auth/AuthContext', () => ({
  AuthProvider: ({ children }: { children: ReactNode }) => children,
}))
vi.mock('../auth/useAuth', () => ({
  useAuth: () => ({
    isAuthenticated: auth.signedIn,
    authEnabled: true,
    readOnlyDemo: false,
    quickstartUrl: null,
    firstRun: false,
    signupEnabled: auth.signupEnabled,
    user: auth.signedIn ? { id: 'u1', username: 'admin', role: 'admin', tenant_id: 't1' } : null,
    login: vi.fn(),
    logout: vi.fn(),
  }),
}))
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
vi.mock('../hooks/useWebSocket', () => ({ useWebSocket: () => ({ connected: false, lastEvent: null, events: [] }) }))
vi.mock('echarts-for-react/lib/core', () => ({ default: () => null }))

import { App } from '../App'

const NOW = Date.now()

function slo(id: string, operation: string, type: 'availability' | 'latency') {
  return {
    id,
    name: `storefront-${type}`,
    service_name: 'storefront',
    operation_name: operation,
    slo_type: type,
    target: type === 'latency' ? 300 : 0.999,
    objective: type === 'latency' ? 0.99 : 0.999,
    threshold_ms: type === 'latency' ? 300 : null,
    statement: type === 'latency' ? '99% of requests under 300 ms' : '99.9% availability',
    statement_short: type === 'latency' ? '99% under 300 ms' : '99.9%',
    bad_noun: type === 'latency' ? 'slow requests' : 'failed requests',
    window_days: 30,
    created_by: 'slo-agent',
  }
}

const SLOS: Record<string, ReturnType<typeof slo>> = {
  'slo-1': slo('slo-1', 'GET /products', 'availability'),
  'slo-2': slo('slo-2', 'POST /checkout', 'latency'),
}

function service(name: string) {
  return {
    name,
    tier: 'critical',
    first_seen: new Date(NOW - 86_400_000).toISOString(),
    last_seen: new Date(NOW).toISOString(),
    status: 'no_slo',
    status_since: null,
    requests_per_second: 1,
    error_rate: 0,
    p50_ms: 10,
    p99_ms: 20,
    health_score: null,
    health_components: {},
    slo_counts: {},
    pending_proposals: 0,
    health: { status: 'healthy', operations: 0, avg_error_rate: 0, max_p99_ms: 20 },
    operations: [],
    dependencies: [],
  }
}

function agent(id: string, name: string) {
  return {
    id,
    name,
    description: '',
    status: 'running',
    config: { loop_interval_seconds: 60, policy: 'ask', enabled: true },
    last_run: null,
    last_heartbeat: null,
    actions_today: 0,
    execution_summary: null,
    recent_actions: [],
  }
}

/** Answers that never come: a page that reads them stays loading. */
const never = () => new Promise<StubResponse>(() => {})
const notFound = (detail: string, body: Record<string, unknown> = {}): StubResponse => ({ status: 404, body: { detail, ...body } })

let navigate: NavigateFunction = () => {}
function Navigator() {
  navigate = useNavigate()
  return null
}

function renderApp(path: string) {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[path]}>
        <App />
        <Navigator />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

// A page's code comes in lazily, slower the first time and on a busy machine
const LOADS = { timeout: 5_000 }
vi.setConfig({ testTimeout: 20_000 })

/** The title says the page's heading: the h1 shown is the one it names (a Settings section's, before "Settings"). */
async function titled(title: string) {
  await waitFor(() => expect(document.title).toBe(title), LOADS)
  const heading = title.replace(/( · Settings)? · AgentTel$/, '')
  expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent(heading)
}

beforeEach(() => {
  auth.signedIn = true
  auth.signupEnabled = false
  stubApi({
    'GET /api/agents': () => ok([agent('slo-agent', 'SLO Agent'), agent('error-budget-agent', 'Error Budget Agent')]),
    'GET /api/slos': () => ok(Object.values(SLOS)),
    'GET /api/slos/:id/budget': ({ params }) => {
      if (params.id === 'held') return never()
      if (params.id === 'gone') {
        return notFound('This SLO was removed', { removed_at: new Date(NOW - 3_600_000).toISOString(), removed_by: 'admin', name: 'GET /cart availability' })
      }
      const found = SLOS[params.id!]
      if (!found) return notFound('SLO not found')
      return ok({ slo: found, service_frozen: false, budget: { budget_remaining: 0.7, burn_rate: 0.4, sli: 0.9995, status: 'healthy', status_reason: 'within_target', exhaustion_hours: null } })
    },
    'GET /api/services/:name': ({ params }) => (params.name === 'held' ? never() : params.name === 'nope' ? notFound('Service not found') : ok(service(params.name!))),
  })
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('each signed-in page’s tab title is its heading, then AgentTel', () => {
  it.each([
    ['/', 'Home · AgentTel'],
    ['/report', 'Reliability report · AgentTel'],
    ['/services', 'Services · AgentTel'],
    ['/services/checkout', 'checkout · AgentTel'],
    ['/slos', 'SLOs · AgentTel'],
    ['/slos/slo-1', 'GET /products availability · AgentTel'],
    ['/decisions', 'Decisions · AgentTel'],
    ['/agents/slo-agent', 'SLO Agent · AgentTel'],
    ['/agents/error-budget-agent', 'Error Budget Agent · AgentTel'],
    ['/traces', 'Traces · AgentTel'],
    ['/traces/4bf92f3577b34da6a3ce929d0e0e4736', 'Trace Detail · AgentTel'],
    ['/notifications', 'Notifications · AgentTel'],
  ])('%s is "%s"', async (path, title) => {
    renderApp(path)
    await titled(title)
  })

  // As the breadcrumb names them, "Settings / General": not "General · AgentTel" alone, and not the same title as
  // /notifications
  it.each([
    ['/settings/general', 'General · Settings · AgentTel'],
    ['/settings/team', 'Team · Settings · AgentTel'],
    ['/settings/connect', 'Connect your app · Settings · AgentTel'],
    ['/settings/policies', 'Agent policies · Settings · AgentTel'],
    ['/settings/llm', 'LLM · Settings · AgentTel'],
    ['/settings/usage', 'LLM usage · Settings · AgentTel'],
    ['/settings/notifications', 'Notifications · Settings · AgentTel'],
    ['/settings/audit', 'Audit log · Settings · AgentTel'],
  ])('a Settings section, %s, is "%s"', async (path, title) => {
    renderApp(path)
    await titled(title)
  })

  it.each([
    ['an unknown page', '/no-such-page', '404 · AgentTel'],
    ['an unknown agent', '/agents/no-such-agent', '404 · AgentTel'],
    ['an unknown SLO', '/slos/no-such-slo', 'SLO not found · AgentTel'],
    ['a removed SLO', '/slos/gone', 'This SLO was removed · AgentTel'],
    ['an unknown service', '/services/nope', 'Service not found · AgentTel'],
  ])('%s takes the heading it shows: "%s"', async (_what, path, title) => {
    renderApp(path)
    await titled(title)
  })

  it('an SLO’s page takes the next SLO’s heading as it moves to it, and a service’s page the next service’s', async () => {
    renderApp('/slos/slo-1')
    await titled('GET /products availability · AgentTel')

    act(() => void navigate('/slos/slo-2'))
    await titled('POST /checkout latency · AgentTel')

    act(() => void navigate('/services/checkout'))
    await titled('checkout · AgentTel')

    act(() => void navigate('/services/payments'))
    await titled('payments · AgentTel')
  })

  it('a heading that changes in place retitles the tab: Settings moving from one section to the next', async () => {
    renderApp('/settings/general')
    await titled('General · Settings · AgentTel')
    const h1 = screen.getByRole('heading', { level: 1 })

    act(() => void navigate('/settings/team'))
    await titled('Team · Settings · AgentTel')
    // The same h1, its words changed: no page of its own came and went
    expect(screen.getByRole('heading', { level: 1 })).toBe(h1)

    act(() => void navigate('/settings/audit'))
    await titled('Audit log · Settings · AgentTel')
    expect(screen.getByRole('heading', { level: 1 })).toBe(h1)
  })

  it('an SLO’s page retitles the tab in place, Back to an SLO it has already loaded', async () => {
    renderApp('/slos/slo-1')
    await titled('GET /products availability · AgentTel')
    act(() => void navigate('/slos/slo-2'))
    await titled('POST /checkout latency · AgentTel')
    const h1 = screen.getByRole('heading', { level: 1 })

    // slo-1 is still in the query cache, so its heading comes straight in, with no loading between
    act(() => void navigate(-1))
    await titled('GET /products availability · AgentTel')
    expect(screen.getByRole('heading', { level: 1 })).toBe(h1)
  })

  it('a page still loading, with no heading yet, keeps no other page’s title: index.html’s, "AgentTel"', async () => {
    // The title the tab has before the app runs, the name every page's title ends in
    expect(BASE).toBe('AgentTel')
    renderApp('/slos')
    await titled('SLOs · AgentTel')

    act(() => void navigate('/slos/held'))
    await screen.findByLabelText('Loading the SLO', {}, LOADS)
    expect(document.title).toBe('AgentTel')

    act(() => void navigate('/services/held'))
    await screen.findByLabelText('Loading the service', {}, LOADS)
    expect(document.title).toBe('AgentTel')
  })
})

describe('the sign-in page', () => {
  it('is "Sign in · AgentTel"', async () => {
    auth.signedIn = false
    renderApp('/login')
    await screen.findByRole('heading', { level: 1, name: 'Sign in to AgentTel' }, LOADS)
    await waitFor(() => expect(document.title).toBe('Sign in · AgentTel'), LOADS)
  })
})

describe('the sign-up page', () => {
  it.each([
    ['off', 'Sign-up is off', false],
    ['on', 'Create your account', true],
  ])('is "Sign up · AgentTel" with sign-up %s, its heading "%s"', async (_state, heading, enabled) => {
    auth.signedIn = false
    auth.signupEnabled = enabled
    renderApp('/signup')
    await screen.findByRole('heading', { level: 1, name: heading }, LOADS)
    await waitFor(() => expect(document.title).toBe('Sign up · AgentTel'), LOADS)
  })
})
