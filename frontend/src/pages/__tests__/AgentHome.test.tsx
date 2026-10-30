import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import type { AgentInfo, AuditEntryInfo, SloInfo, SloProposalInfo, TelemetryVerification } from '@/api/client'
import { WriteAccessProvider } from '@/ui'
import { setupStage } from '@/hooks/useFirstRun'

const now = Date.now()
const ago = (ms: number) => new Date(now - ms).toISOString()
const later = (ms: number) => new Date(now + ms).toISOString()
const RAW = 'at_7c1e5a90d24f6b8e13c7a2f9d04e6b51c8a3f7e2d9e0b52d'
const ENDPOINT = 'http://agenttel.internal:4318'

const WAITING: TelemetryVerification = {
  checklist: { api_key_created: true, telemetry_received: false, services_discovered: false, slos_proposed: false },
  services_count: 0, service_names: [], ingestion: { spans_total: 0, metrics_total: 0, logs_total: 0 },
  all_steps_complete: false, tenant_id: 'default', otlp_endpoint: ENDPOINT,
  first_span_at: null, first_span_service: null, last_span_at: null, spans_per_second: null, services_sending: [],
  services_found: 0, pending_proposals: 0, slo_count: 0, budgets_warming_until: null,
  rejected_recent: { count: 0, window_minutes: 5, key_prefixes: [] },
}
const ARRIVING: TelemetryVerification = {
  ...WAITING,
  checklist: { ...WAITING.checklist, telemetry_received: true, services_discovered: true },
  first_span_at: ago(60_000), first_span_service: 'storefront', last_span_at: ago(2_000), spans_per_second: 12,
  services_sending: ['checkout', 'accounts', 'storefront'], service_names: ['checkout', 'accounts', 'storefront'], services_found: 3,
}
const PROPOSED: TelemetryVerification = { ...ARRIVING, checklist: { ...ARRIVING.checklist, slos_proposed: true }, pending_proposals: 16 }
const SET_UP: TelemetryVerification = { ...PROPOSED, first_span_at: ago(2 * 86_400_000), pending_proposals: 14, slo_count: 2 }

const slo = (over: Partial<SloInfo>): SloInfo => ({
  id: 'slo-1', name: 'checkout availability', service_name: 'checkout', operation_name: 'POST /checkout',
  slo_type: 'availability', target: 0.995, window_days: 30, budget_remaining: 0.96, burn_rate: 0.2,
  budget_has_data: true, budget_computed_at: ago(60_000), budget_status: 'healthy', budget_warming_up: false, ...over,
})
const SLOS = [
  slo({}),
  slo({ id: 'slo-2', operation_name: 'POST /payments', budget_status: 'breached', budget_remaining: 0 }),
]
const WARMING_SLOS = SLOS.map(s => ({ ...s, budget_status: 'warming_up' as const, budget_warming_up: true, budget_warming_up_until: later(22 * 3_600_000) }))

const agent = (id: string, name: string): AgentInfo => ({
  id, name, description: '', status: 'running', config: { loop_interval_seconds: 30, policy: 'auto', enabled: true },
  last_run: null, last_heartbeat: null, actions_today: 0, execution_summary: null, recent_actions: [],
})
const proposal = (service: string, i: number): SloProposalInfo => ({
  id: `p-${service}-${i}`, agent_id: 'slo-agent', service_name: service, operation_name: `GET /op${i}`, slo_type: 'availability',
  proposed_target: 0.99, reasoning: '', observed_baseline: 0.995, headroom_pct: 1, created_at: ago(30_000), status: 'pending',
})
const AUDIT: AuditEntryInfo[] = [
  { id: 'a1', agent_id: 'slo-agent', action_type: 'propose_slo', description: 'Proposed 16 SLOs for 3 services', status: 'executed',
    timestamp: ago(3_600_000), actor_label: 'SLO agent', action_label: 'Proposed an SLO', service: 'checkout' },
]

const api = vi.hoisted(() => ({
  verifyTelemetry: vi.fn(), listSlos: vi.fn(), listAgents: vi.fn(), listServices: vi.fn(), listApprovals: vi.fn(),
  listProposals: vi.fn(), listProposalsByStatus: vi.fn(), listAuditPage: vi.fn(), createFirstAppKey: vi.fn(), getHealthScores: vi.fn(),
}))
vi.mock('@/api/client', async importOriginal => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, api: { ...actual.api, ...api } }
})
const auth = vi.hoisted(() => ({ value: { authEnabled: true as boolean | null, user: { role: 'admin' } as { role: string } | null, readOnlyDemo: false } }))
vi.mock('@/auth/useAuth', () => ({ useAuth: () => auth.value }))
const llm = vi.hoisted(() => ({ mode: 'rules' as 'rules' | null }))
vi.mock('@/contexts/LLMStatusContext', () => ({ useLLMStatus: () => ({ mode: llm.mode }) }))
const { copyWithToast } = vi.hoisted(() => ({ copyWithToast: vi.fn() }))
vi.mock('@/lib/clipboard', () => ({ copyWithToast }))
import { AgentHome } from '../AgentHome'

function Where() {
  const l = useLocation()
  return <span data-testid="where">{l.pathname + l.search}</span>
}

function renderHome(route = '/') {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const { readOnlyDemo, user } = auth.value
  return render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[route]}>
        <WriteAccessProvider readOnlyDemo={readOnlyDemo} role={user?.role ?? null}>
          <Routes>
            <Route path="/" element={<AgentHome />} />
            <Route path="*" element={null} />
          </Routes>
          <Where />
        </WriteAccessProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const strip = () => screen.getByRole('status', { name: 'Status' })

beforeEach(() => {
  auth.value = { authEnabled: true, user: { role: 'admin' }, readOnlyDemo: false }
  llm.mode = 'rules'
  localStorage.clear()
  api.verifyTelemetry.mockResolvedValue(WAITING)
  api.listSlos.mockResolvedValue([])
  api.listAgents.mockResolvedValue([agent('slo-agent', 'SLO Agent'), agent('error-budget-agent', 'Error Budget Agent')])
  api.listServices.mockResolvedValue([])
  api.listApprovals.mockResolvedValue([])
  api.listProposals.mockResolvedValue([])
  api.listProposalsByStatus.mockResolvedValue([])
  api.listAuditPage.mockResolvedValue({ data: AUDIT, meta: { total: 1, limit: 20, offset: 0, has_more: false, next_cursor: null } })
  api.getHealthScores.mockResolvedValue([])
  api.createFirstAppKey.mockResolvedValue({
    id: 'k', name: 'first-app', key_prefix: 'at_7c1e5a90d', raw_key: RAW, revealable_until: later(3_600_000),
    last_used_at: null, otlp_endpoint: ENDPOINT, created: true,
  })
  copyWithToast.mockResolvedValue(true)
})
afterEach(() => vi.clearAllMocks())

describe('setupStage', () => {
  it('walks from waiting to done as the server sees data, proposals and 24 h of budgets', () => {
    expect(setupStage(WAITING, [])).toBe('waiting')
    expect(setupStage(ARRIVING, [])).toBe('arriving')
    expect(setupStage(PROPOSED, [])).toBe('proposed')
    expect(setupStage(SET_UP, WARMING_SLOS)).toBe('warming')
    expect(setupStage(SET_UP, SLOS.map(s => ({ ...s, budget_computed_at: null })))).toBe('warming')
    expect(setupStage(SET_UP, SLOS)).toBe('done')
  })
})

describe('Home on first run', () => {
  it('asks for data, never says "All clear", and hands out the endpoint and a masked key', async () => {
    renderHome()
    expect(await screen.findByText('Set up AgentTel')).toBeInTheDocument()
    expect(within(strip()).getByText('Waiting for data')).toBeInTheDocument()
    expect(within(strip()).getByText('2 agents running')).toBeInTheDocument()
    expect(screen.getByText('0 of 4 done')).toBeInTheDocument()
    expect(screen.queryByText(/All clear/)).not.toBeInTheDocument()
    expect(screen.getByText('Waiting for data.')).toBeInTheDocument()
    expect(screen.getByText('No budgets yet.')).toBeInTheDocument()

    const key = await screen.findByLabelText('Ingest key')
    expect(key).not.toHaveTextContent(RAW)
    expect(screen.getByLabelText('environment snippet')).not.toHaveTextContent(RAW)
    fireEvent.click(screen.getByRole('button', { name: 'Show' }))
    expect(key).toHaveTextContent(RAW)

    fireEvent.click(screen.getByRole('button', { name: 'Copy the environment snippet' }))
    expect(copyWithToast).toHaveBeenLastCalledWith(expect.stringContaining(`X-AgentTel-API-Key=${RAW}`), 'environment snippet')
    fireEvent.click(screen.getByRole('button', { name: 'Copy the OTLP endpoint' }))
    expect(copyWithToast).toHaveBeenLastCalledWith(ENDPOINT, 'OTLP endpoint')
    expect(api.createFirstAppKey).toHaveBeenCalledTimes(1)
    expect(screen.getByText(/Optional: add an LLM key/)).toBeInTheDocument()
  })

  it('never shows a viewer a key, or makes one', async () => {
    auth.value = { authEnabled: true, user: { role: 'viewer' }, readOnlyDemo: false }
    renderHome()
    expect(await screen.findByText('Shown to admins only. Ask an admin for a key.')).toBeInTheDocument()
    expect(api.createFirstAppKey).not.toHaveBeenCalled()
  })

  it('ticks off the first span and the services, then studies the traffic', async () => {
    api.verifyTelemetry.mockResolvedValue(ARRIVING)
    renderHome()
    expect(await screen.findByText('Services found: 3')).toBeInTheDocument()
    expect(within(strip()).getByText('Receiving data')).toBeInTheDocument()
    expect(screen.getByText(/First span .* from storefront/)).toBeInTheDocument()
    expect(screen.getByText('2 of 4 done')).toBeInTheDocument()
    expect(screen.getByText('Studying the traffic from 3 services.')).toBeInTheDocument()
  })

  it('points proposals at the decision queue, split by service', async () => {
    api.verifyTelemetry.mockResolvedValue(PROPOSED)
    api.listProposals.mockResolvedValue([...[0, 1, 2].map(i => proposal('checkout', i)), proposal('accounts', 0)])
    renderHome()
    const step = (await screen.findByText(/SLOs proposed for 2 services/)).closest('li')!
    expect(within(step).getByRole('list', { name: 'Proposals by service' })).toHaveTextContent('3checkout')
    fireEvent.click(within(step).getByRole('button', { name: 'Review' }))
    expect(screen.getByTestId('where')).toHaveTextContent('/decisions')
  })

  it('shows the warm-up with its hours of history, in the strip and the checklist', async () => {
    api.verifyTelemetry.mockResolvedValue(SET_UP)
    api.listSlos.mockResolvedValue(WARMING_SLOS)
    renderHome()
    expect(await screen.findByText('3 of 4 done')).toBeInTheDocument()
    expect(within(strip()).getByText(/budgets warming up \(2 of 24 h\)/)).toBeInTheDocument()
    expect(screen.getByRole('progressbar', { name: 'Hours of history' })).toHaveAttribute('aria-valuenow', '2')
    expect(screen.getByText(/No zones, warnings or deploy advice until/)).toBeInTheDocument()
  })

  it('says so when the setup state cannot load', async () => {
    api.verifyTelemetry.mockRejectedValue(new Error('502'))
    renderHome()
    expect(await screen.findByText("Part of Home couldn't load.")).toBeInTheDocument()
  })
})

describe('Home once set up', () => {
  beforeEach(() => {
    api.verifyTelemetry.mockResolvedValue(SET_UP)
    api.listSlos.mockResolvedValue(SLOS)
  })

  it('folds setup into one line you can hide, and links what waits', async () => {
    api.listProposalsByStatus.mockResolvedValue([0, 1, 2].map(i => proposal('checkout', i)))
    renderHome()
    expect(await screen.findByText('Setup complete · 3 services · 2 SLOs')).toBeInTheDocument()
    expect(await within(strip()).findByRole('link', { name: '3 decisions waiting' })).toHaveAttribute('href', '/decisions')
    fireEvent.click(screen.getByRole('button', { name: 'Hide the setup line' }))
    expect(screen.queryByText(/Setup complete/)).not.toBeInTheDocument()
    expect(within(strip()).getByText('3 services')).toBeInTheDocument()
    expect(localStorage.getItem('agenttel.home.setupLineHidden')).toBe('1')
  })

  it('opens on Decide when something waits, with its count, and ?tab= wins', async () => {
    api.listProposalsByStatus.mockResolvedValue([proposal('checkout', 0), proposal('accounts', 1)])
    const view = renderHome()
    const decide = await screen.findByRole('tab', { name: /Decide/ })
    await waitFor(() => expect(decide).toHaveAttribute('aria-selected', 'true'))
    expect(decide).toHaveTextContent('2')
    expect(await within(screen.getByRole('tabpanel')).findByText(/GET \/op0/)).toBeInTheDocument()
    view.unmount()

    renderHome('/?tab=observe')
    expect(await screen.findByRole('tab', { name: 'Observe' })).toHaveAttribute('aria-selected', 'true')
  })

  it('opens on Observe with SLOs worst first when nothing waits, and keeps Action in the URL', async () => {
    renderHome()
    const observe = await screen.findByRole('tab', { name: 'Observe' })
    expect(observe).toHaveAttribute('aria-selected', 'true')
    const panel = screen.getByRole('tabpanel')
    const rows = within(panel).getAllByRole('listitem')
    expect(rows[0]).toHaveTextContent('POST /payments')
    expect(rows[1]).toHaveTextContent('POST /checkout')

    fireEvent.keyDown(observe, { key: 'ArrowRight' })
    expect(screen.getByTestId('where')).toHaveTextContent('/?tab=action')
    expect(await screen.findByText('Proposed 16 SLOs for 3 services')).toBeInTheDocument()
    expect(api.listAuditPage).toHaveBeenCalledWith({ limit: 20 })
  })

  it('says what fills an empty changelog', async () => {
    api.listAuditPage.mockResolvedValue({ data: [], meta: { total: 0, limit: 20, offset: 0, has_more: false, next_cursor: null } })
    renderHome('/?tab=action')
    expect(await screen.findByText('Nothing has happened yet')).toBeInTheDocument()
  })

  it('lists budgets with the status the API gives them', async () => {
    renderHome()
    const card = await screen.findByRole('region', { name: 'Error Budget Agent' })
    await waitFor(() => expect(within(card).getByText('Tracking 2 budgets on checkout.')).toBeInTheDocument())
    expect(within(card).getAllByRole('listitem')[0]).toHaveTextContent('breached')
  })
})
