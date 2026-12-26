import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import type { AgentInfo, AuditEntryInfo, SloInfo, SloProposalInfo, TelemetryVerification } from '@/api/client'
import { WriteAccessProvider } from '@/ui'
import { ONE_ASK_THREE_WAYS, STORED_AS_THE_AGENTS } from './auditRows'
import { furthest, setupStage } from '@/hooks/useFirstRun'

const now = Date.now()
const ago = (ms: number) => new Date(now - ms).toISOString()
const later = (ms: number) => new Date(now + ms).toISOString()
const RAW = 'at_fake5a90d24f6b8e13c7a2f9d04e6b51c8a3f7e2d9e0b52d'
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
  getErrorBudgetAgentInsights: vi.fn(), getAuditSummary: vi.fn(),
}))
vi.mock('@/api/client', async importOriginal => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, api: { ...actual.api, ...api } }
})
const auth = vi.hoisted(() => ({ value: { authEnabled: true as boolean | null, user: { id: 'u1', role: 'admin' } as { id: string; role: string } | null, readOnlyDemo: false } }))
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

function renderHome(route = '/', queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  const { readOnlyDemo, user } = auth.value
  const view = render(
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
  return { ...view, queryClient }
}

const strip = () => screen.getByRole('region', { name: 'Status' })
const card = (name: string) => screen.findByRole('region', { name })
const never = () => new Promise<never>(() => {})
/** Fetch again and let the answer reach the page: React Query tells React a tick after the fetch resolves. */
async function refetchVerify(queryClient: QueryClient) {
  await act(async () => {
    await queryClient.refetchQueries({ queryKey: ['onboarding', 'verify-telemetry'] })
    await new Promise(resolve => setTimeout(resolve, 10))
  })
}
const page = (data: AuditEntryInfo[]) => ({ data, meta: { total: data.length, limit: 20, offset: 0, has_more: false, next_cursor: null } })

beforeEach(() => {
  auth.value = { authEnabled: true, user: { id: 'u1', role: 'admin' }, readOnlyDemo: false }
  llm.mode = 'rules'
  localStorage.clear()
  api.verifyTelemetry.mockResolvedValue(WAITING)
  api.listSlos.mockResolvedValue([])
  api.listAgents.mockResolvedValue([agent('slo-agent', 'SLO Agent'), agent('error-budget-agent', 'Error Budget Agent')])
  api.listServices.mockResolvedValue([])
  api.listApprovals.mockResolvedValue([])
  api.listProposals.mockResolvedValue([])
  api.listProposalsByStatus.mockResolvedValue([])
  api.listAuditPage.mockResolvedValue(page(AUDIT))
  api.getHealthScores.mockResolvedValue([])
  api.getErrorBudgetAgentInsights.mockResolvedValue({ service_budgets: [], warming_up_services: [] })
  api.getAuditSummary.mockResolvedValue({ data: [] })
  api.createFirstAppKey.mockResolvedValue({
    id: 'k', name: 'first-app', key_prefix: 'at_7c1e5a90d', raw_key: RAW, revealable_until: later(3_600_000),
    last_used_at: null, otlp_endpoint: ENDPOINT, created: true,
  })
  copyWithToast.mockResolvedValue(true)
})
afterEach(() => vi.clearAllMocks())

describe('setupStage', () => {
  it('walks from waiting to done as the server sees data, proposals and a measured budget', () => {
    expect(setupStage(WAITING, [])).toBe('waiting')
    expect(setupStage(ARRIVING, [])).toBe('arriving')
    expect(setupStage(PROPOSED, [])).toBe('proposed')
    expect(setupStage(SET_UP, WARMING_SLOS)).toBe('warming')
    expect(setupStage(SET_UP, SLOS)).toBe('done')
  })

  it('stays done when a new SLO starts warming up on a set-up install', () => {
    expect(setupStage(SET_UP, [...SLOS, slo({ id: 'new', budget_warming_up: true, budget_status: 'warming_up' })])).toBe('done')
  })

  it('stays in warming, not done, while no budget has been measured', () => {
    expect(setupStage(SET_UP, SLOS.map(s => ({ ...s, budget_computed_at: null })))).toBe('warming')
  })

  it('never goes back to waiting when SLOs exist, whatever the first span says', () => {
    expect(setupStage({ ...SET_UP, first_span_at: null }, SLOS)).toBe('done')
    expect(furthest('waiting', 'arriving')).toBe('arriving')
    expect(furthest('done', 'warming')).toBe('done')
  })
})

describe('Home on first run', () => {
  it('asks for data, never says "All clear", and hands out the endpoint and a masked key', async () => {
    renderHome()
    expect(await screen.findByText('Set up AgentTel')).toBeInTheDocument()
    expect(within(strip()).getByRole('status')).toHaveTextContent('Waiting for data')
    expect(within(strip()).getByText('2 agents running')).toBeInTheDocument()
    expect(screen.getByText('0 of 4 done')).toBeInTheDocument()
    expect(screen.queryByText(/All clear/)).not.toBeInTheDocument()
    expect(await screen.findByText('Waiting for data.')).toBeInTheDocument()
    expect(await screen.findByText('No budgets yet.')).toBeInTheDocument()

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
    expect(screen.getByText('Optional: add an LLM key for written reasoning and answers to any question in chat. The agents and chat work without one.')).toBeInTheDocument()
  })

  it('never shows a viewer a key, or makes one', async () => {
    auth.value = { authEnabled: true, user: { id: 'u2', role: 'viewer' }, readOnlyDemo: false }
    renderHome()
    expect(await screen.findByText('Shown to admins only. Ask an admin for a key.')).toBeInTheDocument()
    expect(api.createFirstAppKey).not.toHaveBeenCalled()
  })

  it('ticks off the first span and the services, then studies the traffic', async () => {
    api.verifyTelemetry.mockResolvedValue(ARRIVING)
    renderHome()
    expect(await screen.findByText('Services found: 3')).toBeInTheDocument()
    expect(within(strip()).getByRole('status')).toHaveTextContent('Receiving data')
    expect(screen.getByText(/First span .* from storefront/)).toBeInTheDocument()
    expect(screen.getByText('2 of 4 done')).toBeInTheDocument()
    expect(await screen.findByText('Studying the traffic from 3 services.')).toBeInTheDocument()
  })

  it('does not fall back to waiting, or make a key, when an answer drops the first span', async () => {
    api.verifyTelemetry.mockResolvedValue(ARRIVING)
    const { queryClient } = renderHome()
    expect(await screen.findByText('Services found: 3')).toBeInTheDocument()
    // an answer that looks earlier than what Home has already seen
    api.verifyTelemetry.mockResolvedValue({ ...WAITING })
    await refetchVerify(queryClient)
    expect(queryClient.getQueryData<TelemetryVerification>(['onboarding', 'verify-telemetry'])?.first_span_at).toBeNull()
    expect(screen.getByText('2 of 4 done')).toBeInTheDocument()
    expect(screen.queryByText('Send telemetry', { selector: 'b' })).toBeInTheDocument()
    expect(screen.queryByLabelText('Ingest key')).not.toBeInTheDocument()
    expect(api.createFirstAppKey).not.toHaveBeenCalled()
  })

  it('counts services from the server\'s total, not its capped list of names', async () => {
    const names = Array.from({ length: 10 }, (_, i) => `svc-${i}`)
    api.verifyTelemetry.mockResolvedValue({ ...SET_UP, service_names: names, services_found: 15 })
    api.listSlos.mockResolvedValue([slo({ service_name: 'svc-0' })])
    renderHome()
    const sloCard = await card('SLO Agent')
    expect(await within(sloCard).findByText('1 of 15')).toBeInTheDocument()
    // 14 have none: three named, "and 11 more"
    expect(within(sloCard).getByText('svc-1, svc-2, svc-3 and 11 more have none yet')).toBeInTheDocument()
  })

  it('points proposals at the decision queue, split by service, once the pending list is in', async () => {
    api.verifyTelemetry.mockResolvedValue({ ...PROPOSED, pending_proposals: 4 })
    api.listProposalsByStatus.mockResolvedValue([...[0, 1, 2].map(i => proposal('checkout', i)), proposal('accounts', 0)])
    renderHome()
    const step = (await screen.findByText('4 SLOs proposed for 2 services')).closest('li')!
    expect(within(step).getByRole('list', { name: 'Proposals by service' })).toHaveTextContent('3checkout')
    fireEvent.click(within(step).getByRole('button', { name: 'Review' }))
    expect(screen.getByTestId('where')).toHaveTextContent('/decisions')
  })

  it('says only the total while the pending list loads, or when it holds fewer than the total', async () => {
    api.verifyTelemetry.mockResolvedValue({ ...PROPOSED, pending_proposals: 60 })
    api.listProposalsByStatus.mockReturnValue(never())
    const first = renderHome()
    expect(await screen.findByText('60 SLOs proposed')).toBeInTheDocument()
    expect(screen.queryByRole('list', { name: 'Proposals by service' })).not.toBeInTheDocument()
    first.unmount()

    api.listProposalsByStatus.mockResolvedValue(Array.from({ length: 50 }, (_, i) => proposal('checkout', i)))
    renderHome()
    expect(await screen.findByText('60 SLOs proposed')).toBeInTheDocument()
    expect(screen.queryByText(/Targets for/)).not.toBeInTheDocument()
  })

  it('shows the warm-up with its hours of history, in the strip and the checklist', async () => {
    api.verifyTelemetry.mockResolvedValue(SET_UP)
    api.listSlos.mockResolvedValue(WARMING_SLOS)
    renderHome()
    expect(await screen.findByText('3 of 4 done')).toBeInTheDocument()
    expect(within(strip()).getByText(/budgets warming up \(2 of 24 h\)/)).toBeInTheDocument()
    expect(screen.getByRole('progressbar', { name: 'Hours of history' })).toHaveAttribute('aria-valuenow', '2')
    expect(await screen.findByText(/No zones, warnings or deploy advice until/)).toBeInTheDocument()
  })

  it('says budgets haven\'t been measured, with the SLO Agent\'s state, instead of waiting quietly', async () => {
    api.verifyTelemetry.mockResolvedValue(SET_UP)
    api.listSlos.mockResolvedValue(SLOS.map(s => ({ ...s, budget_computed_at: null, budget_status: 'no_data' as const })))
    api.listAgents.mockResolvedValue([{ ...agent('slo-agent', 'SLO Agent'), status: 'error' }, agent('error-budget-agent', 'Error Budget Agent')])
    renderHome()
    expect(await screen.findByText('Budgets not measured yet')).toBeInTheDocument()
    expect(await screen.findByText(/The SLO Agent measures them; it's stopped on an error/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open the SLO Agent' })).toHaveAttribute('href', '/agents/slo-agent')
    expect(within(strip()).queryByText(/budgets warming up/)).not.toBeInTheDocument()
  })

  it('says so when the setup state cannot load', async () => {
    api.verifyTelemetry.mockRejectedValue(new Error('502'))
    renderHome()
    expect(await screen.findByText("Part of Home couldn't load.")).toBeInTheDocument()
  })
})

describe('when Home says the first SLOs come', () => {
  // An availability SLO waits for its requests to show a target, a latency one for 5 hours with requests
  const ABOUT_MINUTES = /about 2 minutes|within 2 minutes/

  it('says it in the checklist and on the SLO Agent card while Home waits for data', async () => {
    renderHome()
    const step = (await screen.findByText('SLOs proposed')).closest('li')!
    expect(step).toHaveTextContent(
      "The SLO Agent proposes an availability SLO once an operation's requests show what target they support, and a latency SLO once it has 5 hours with requests.",
    )
    const sloCard = await card('SLO Agent')
    expect(
      await within(sloCard).findByText(
        "Once spans arrive, this agent measures each operation's errors and p99 latency, then proposes a starting SLO for it. Availability SLOs come once an operation's requests show what target they support, latency ones after 5 hours with requests.",
      ),
    ).toBeInTheDocument()
    expect(document.body).not.toHaveTextContent(ABOUT_MINUTES)
  })

  it('says it in the checklist and on the SLO Agent card while the agent studies the traffic', async () => {
    api.verifyTelemetry.mockResolvedValue(ARRIVING)
    renderHome()
    const step = (await screen.findByText('SLOs proposed')).closest('li')!
    expect(step).toHaveTextContent('The SLO Agent is studying the traffic. First proposals come once the requests show what targets they support.')
    const sloCard = await card('SLO Agent')
    expect(await within(sloCard).findByText('Studying the traffic from 3 services.')).toBeInTheDocument()
    expect(within(sloCard).getByText('First proposals come once the requests show what targets they support.')).toBeInTheDocument()
    expect(document.body).not.toHaveTextContent(ABOUT_MINUTES)
  })
})

describe('the operations waiting for an availability SLO, on Home', () => {
  /** GET /api/audit/summary's group of the SLO agent's availability waits: 3 operations, said in 4 rows. */
  const waits = (subjects_total: number) => ({
    data: [{
      actor_kind: 'agent', actor: 'slo-agent', actor_label: 'SLO agent', action_label: 'Waiting to propose an availability SLO',
      action_types: ['skip_slo_proposal'], availability_wait: true, count: 4, outcomes: { executed: 4, failed: 0, denied: 0 },
      subjects: [], subjects_total, last_at: ago(60_000),
    }],
  })

  it('says how many wait, and links to what each needs, while the agent studies the traffic', async () => {
    api.verifyTelemetry.mockResolvedValue(ARRIVING)
    api.getAuditSummary.mockResolvedValue(waits(3))
    renderHome()
    const step = (await screen.findByText('SLOs proposed')).closest('li')!
    await waitFor(() =>
      expect(step).toHaveTextContent('The SLO Agent is studying the traffic. 3 operations are waiting for enough requests to set a target. See what each needs'),
    )
    const sloCard = await card('SLO Agent')
    expect(within(sloCard).getByText(/3 operations are waiting for enough requests to set a target/)).toBeInTheDocument()
    expect(within(sloCard).queryByText('First proposals come once the requests show what targets they support.')).not.toBeInTheDocument()
    fireEvent.click(within(step).getByRole('link', { name: 'See what each needs' }))
    expect(screen.getByTestId('where')).toHaveTextContent('/agents/slo-agent?tab=activity')
  })

  it('says the ones still waiting once some are proposed, one in the singular', async () => {
    api.verifyTelemetry.mockResolvedValue({ ...PROPOSED, pending_proposals: 1 })
    api.getAuditSummary.mockResolvedValue(waits(1))
    renderHome()
    const step = (await screen.findByText('1 SLO proposed')).closest('li')!
    await waitFor(() => expect(step).toHaveTextContent('1 more operation is waiting for enough requests to set a target. See what it needs'))
  })

  it('keeps the old line when none waits', async () => {
    api.verifyTelemetry.mockResolvedValue(ARRIVING)
    renderHome()
    const step = (await screen.findByText('SLOs proposed')).closest('li')!
    await waitFor(() => expect(step).toHaveTextContent('First proposals come once the requests show what targets they support.'))
    expect(step).not.toHaveTextContent('waiting for enough requests')
  })
})

describe("the setup panel's line under its heading", () => {
  // The same line in every state, with no time to set up given while Home waits for data
  it.each([
    ['while Home waits for data', WAITING, [] as SloInfo[], '0 of 4 done'],
    ['as spans arrive', ARRIVING, [], '2 of 4 done'],
    ['once SLOs are proposed', PROPOSED, [], '2 of 4 done'],
    ['while budgets warm up', SET_UP, WARMING_SLOS, '3 of 4 done'],
  ])('reads "This list updates by itself." %s', async (_, verify, slos, done) => {
    api.verifyTelemetry.mockResolvedValue(verify)
    api.listSlos.mockResolvedValue(slos)
    renderHome()
    const panel = await card('Set up AgentTel')
    expect(await within(panel).findByText(done)).toBeInTheDocument()
    const line = within(panel).getByText(/updates by itself/)
    expect(line.tagName).toBe('P')
    expect(line.textContent).toBe('This list updates by itself.')
    expect(panel).not.toHaveTextContent('About 5 minutes')
  })
})

describe('Home\'s agent cards, before and without their data', () => {
  it('show a skeleton while loading, never "none" or zero', async () => {
    api.verifyTelemetry.mockReturnValue(never())
    api.listSlos.mockReturnValue(never())
    renderHome()
    expect(await screen.findByLabelText('Loading what the SLO Agent is doing')).toBeInTheDocument()
    expect(screen.getByLabelText('Loading the budgets')).toBeInTheDocument()
    expect(screen.queryByText('No budgets yet.')).not.toBeInTheDocument()
    expect(screen.queryByText('Waiting for data.')).not.toBeInTheDocument()
  })

  it('say they couldn\'t load on a 502, never "No budgets yet" or "Waiting for data"', async () => {
    api.verifyTelemetry.mockRejectedValue(new Error('502'))
    api.listSlos.mockRejectedValue(new Error('502'))
    renderHome()
    const sloCard = await card('SLO Agent')
    expect(await within(sloCard).findByText(/Couldn't load what this agent is doing/)).toBeInTheDocument()
    expect(within(sloCard).queryByText('Waiting for data.')).not.toBeInTheDocument()
    const ebCard = await card('Error Budget Agent')
    expect(await within(ebCard).findByText(/Couldn't load the budgets/)).toBeInTheDocument()
    expect(within(ebCard).queryByText('No budgets yet.')).not.toBeInTheDocument()
  })

  it('name an agent stopped on an error in words, in a neutral tone', async () => {
    api.listAgents.mockResolvedValue([{ ...agent('slo-agent', 'SLO Agent'), status: 'error' }, agent('error-budget-agent', 'Error Budget Agent')])
    renderHome()
    const line = await within(await screen.findByRole('region', { name: 'Status' })).findByText(/1 agent stopped on an error/)
    expect(line.className).not.toMatch(/bad/)
    expect(within(await card('SLO Agent')).getByText('Stopped on an error')).toBeInTheDocument()
  })
})

describe('Home once set up', () => {
  beforeEach(() => {
    api.verifyTelemetry.mockResolvedValue(SET_UP)
    api.listSlos.mockResolvedValue(SLOS)
  })

  it('folds setup into one line you can hide, per person, and links what waits', async () => {
    api.listProposalsByStatus.mockResolvedValue([0, 1, 2].map(i => proposal('checkout', i)))
    renderHome()
    expect(await screen.findByText('Setup complete · 3 services · 2 SLOs')).toBeInTheDocument()
    expect(await within(strip()).findByRole('link', { name: '3 decisions waiting' })).toHaveAttribute('href', '/decisions')
    fireEvent.click(screen.getByRole('button', { name: 'Hide the setup line' }))
    expect(screen.queryByText(/Setup complete/)).not.toBeInTheDocument()
    expect(within(strip()).getByText('3 services')).toBeInTheDocument()
    expect(localStorage.getItem('agenttel.home.setupLineHidden.u1')).toBe('1')
  })

  it('opens on Decide when something waits, with its count, and ?tab= wins', async () => {
    api.listProposalsByStatus.mockResolvedValue([proposal('checkout', 0), proposal('accounts', 1)])
    const view = renderHome()
    const decide = await screen.findByRole('tab', { name: /Decide/ })
    expect(decide).toHaveAttribute('aria-selected', 'true')
    expect(decide).toHaveTextContent('2')
    expect(await within(screen.getByRole('tabpanel')).findByText(/GET \/op0/)).toBeInTheDocument()
    view.unmount()

    renderHome('/?tab=observe')
    expect(await screen.findByRole('tab', { name: 'Observe' })).toHaveAttribute('aria-selected', 'true')
  })

  it("heads each card on Decide with an h2, so it doesn't read as part of the last agent's card", async () => {
    api.listProposalsByStatus.mockResolvedValue([proposal('checkout', 0)])
    renderHome()
    const panel = await screen.findByRole('tabpanel')
    expect((await within(panel).findByRole('heading', { name: 'checkout · GET /op0' })).tagName).toBe('H2')
  })

  it('offers no tab to click until the queue has answered, so no click is lost', async () => {
    api.listProposalsByStatus.mockReturnValue(never())
    api.listApprovals.mockReturnValue(never())
    renderHome()
    expect(await screen.findByText('Setup complete · 3 services · 2 SLOs')).toBeInTheDocument()
    expect(screen.queryByRole('tab')).not.toBeInTheDocument()
    expect(screen.getAllByLabelText('Loading').length).toBeGreaterThan(0)
  })

  it('opens on Decide when the queue fails, and the strip says decisions couldn\'t load', async () => {
    api.listProposalsByStatus.mockRejectedValue(new Error('502'))
    api.listApprovals.mockRejectedValue(new Error('502'))
    renderHome()
    expect(await screen.findByRole('tab', { name: /Decide/ })).toHaveAttribute('aria-selected', 'true')
    expect(await within(strip()).findByRole('link', { name: "decisions couldn't load" })).toHaveAttribute('href', '/decisions')
  })

  it('says decisions couldn\'t load when only the proposals fail, rather than nothing waiting', async () => {
    api.listProposalsByStatus.mockRejectedValue(new Error('502'))
    renderHome()
    expect(await screen.findByRole('tab', { name: /Decide/ })).toHaveAttribute('aria-selected', 'true')
    expect(await within(strip()).findByRole('link', { name: "decisions couldn't load" })).toBeInTheDocument()
  })

  it('stays on Decide when the last decision leaves the queue', async () => {
    api.listProposalsByStatus.mockResolvedValue([proposal('checkout', 0)])
    const { queryClient } = renderHome()
    const decide = await screen.findByRole('tab', { name: /Decide/ })
    expect(decide).toHaveAttribute('aria-selected', 'true')
    api.listProposalsByStatus.mockResolvedValue([])
    await act(() => queryClient.refetchQueries({ queryKey: ['proposals', 'pending'] }))
    await waitFor(() => expect(screen.getByRole('tab', { name: /Decide/ })).not.toHaveTextContent('1'))
    expect(screen.getByRole('tab', { name: /Decide/ })).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByTestId('where')).toHaveTextContent(/^\/$/)
  })

  it('opens on Observe with SLOs worst first when nothing waits, and keeps Action in the URL', async () => {
    renderHome()
    const observe = await screen.findByRole('tab', { name: 'Observe' })
    expect(observe).toHaveAttribute('aria-selected', 'true')
    const panel = screen.getByRole('tabpanel')
    expect(within(panel).getByRole('heading', { level: 2, name: 'SLOs, worst first' })).toBeInTheDocument()
    const rows = within(panel).getAllByRole('listitem')
    expect(rows[0]).toHaveTextContent('POST /payments')
    expect(rows[1]).toHaveTextContent('POST /checkout')

    fireEvent.keyDown(observe, { key: 'ArrowRight' })
    expect(screen.getByTestId('where')).toHaveTextContent('/?tab=action')
    expect(await screen.findByText('Proposed 16 SLOs for 3 services')).toBeInTheDocument()
    expect(api.listAuditPage).toHaveBeenCalledWith({ limit: 20 })
  })

  // Observe's rows say their span as the Error Budget card's do, with the SLO page's explanation on it
  it.each([
    ['1.1 of 30 days', 26.4, 'measured over 1.1 of 30 d'],
    ['the whole window', null, null],
  ])("says what each SLO's budget covers on Observe: %s", async (_, hours, span) => {
    api.listSlos.mockResolvedValue([slo({ budget_remaining: 0.177, budget_covered_from: hours === null ? null : ago(hours * 3_600_000) })])
    renderHome('/?tab=observe')
    const panel = await screen.findByRole('tabpanel')
    const [row] = await within(panel).findAllByRole('listitem')
    expect(row).toHaveTextContent('POST /checkout')
    if (span === null) {
      expect(within(row).getByText(/^of 30 d/)).toBeInTheDocument()
      expect(row).not.toHaveTextContent('measured over')
    } else {
      const text = within(row).getByText(span)
      expect(text).toHaveClass('cursor-help', 'border-dotted')
      expect(text).toHaveAttribute('title', expect.stringMatching(/^The telemetry store holds .+ of history for this SLO\. Older requests aren't counted\.$/))
    }
  })

  it('says what fills an empty changelog', async () => {
    api.listAuditPage.mockResolvedValue(page([]))
    renderHome('/?tab=action')
    expect(await screen.findByText('Nothing has happened yet')).toBeInTheDocument()
  })

  it("gives a person's decision by its label alone in the changelog; other rows keep what's under them", async () => {
    api.listAuditPage.mockResolvedValue(page([...ONE_ASK_THREE_WAYS, ...STORED_AS_THE_AGENTS]))
    renderHome('/?tab=action')
    const list = await screen.findByRole('list', { name: 'Recent actions' })
    expect(within(list).getAllByRole('listitem').map(li => [...li.querySelectorAll('p')].map(p => p.textContent))).toEqual([
      ['priya: Rejected a request to lift a freeze · checkout'],
      ['priya: Approved a request to lift a freeze · checkout'],
      [
        'Error Budget agent: Tried to lift a freeze · checkout',
        'Lift the deployment freeze on checkout?',
        'Nothing lifted: the freeze on checkout had already ended.',
      ],
      ['Error Budget agent: Asked to lift a freeze · checkout', 'Lift the deployment freeze on checkout?', 'Waiting for approval'],
      // Stored before a decision row was the person's: a rejection stays the agent's
      ['Error Budget agent: Rejected a request to lift a freeze · checkout'],
      ['priya: Approved a request to lift a freeze · checkout'],
    ])
  })

  it.each([
    ['its reason', { budget_status_reason: 'needs_operation' as const }],
    ['its definition, before the first measure', { unmeasurable_reason: 'needs_operation' as const, budget_status_reason: 'no_requests' as const }],
  ])('says a saved service-wide SLO needs an operation, from %s, and links to its page without a Remove', async (_, why) => {
    api.listSlos.mockResolvedValue([
      slo({ id: 'wide', operation_name: null, slo_type: 'latency', statement: '99% of requests under 300 ms', budget_status: 'no_data', budget_remaining: null, budget_has_data: false, ...why }),
    ])
    renderHome('/?tab=observe')
    const panel = await screen.findByRole('tabpanel')
    const link = await within(panel).findByRole('link', { name: 'checkout · all operations' })
    expect(link).toHaveAttribute('href', '/slos/wide')
    const row = within(link.closest('li')!)
    expect(row.getByText('No data')).toBeInTheDocument()
    expect(row.getByText('needs an operation')).toBeInTheDocument()
    expect(screen.queryByText(/no requests in the window/)).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Remove/ })).not.toBeInTheDocument()
  })

  it('says an SLO whose operation stopped serving served no requests, in its budget row and on the agent card', async () => {
    // Its outgoing calls go on, so "no requests in the window" would be wrong beside its charts
    const stopped = slo({ id: 'stopped', operation_name: 'POST /refund', budget_status: 'no_data', budget_remaining: null, budget_has_data: false, budget_status_reason: 'stopped_serving' })
    api.listSlos.mockResolvedValue([stopped])
    const { unmount } = renderHome('/?tab=observe')
    const panel = await screen.findByRole('tabpanel')
    const row = within((await within(panel).findByRole('link', { name: 'checkout · POST /refund' })).closest('li')!)
    expect(row.getByText('No data')).toBeInTheDocument()
    expect(row.getByText('no requests served in the window')).toBeInTheDocument()
    expect(within(panel).queryByText('no requests in the window')).not.toBeInTheDocument()
    unmount()

    renderHome()
    const ebCard = await card('Error Budget Agent')
    const cardRow = within((await within(ebCard).findByRole('link', { name: 'POST /refund' })).closest('li')!)
    expect(cardRow.getByText('No data')).toBeInTheDocument()
    expect(cardRow.getByText('no requests served in the window')).toBeInTheDocument()
    expect(within(ebCard).queryByText('no requests in the window')).not.toBeInTheDocument()
  })

  it("doesn't count an SLO that needs an operation as a budget, and still lists it", async () => {
    const wide = slo({ id: 'wide', service_name: 'search', operation_name: null, slo_type: 'latency', budget_status: 'no_data', budget_remaining: null, budget_has_data: false, unmeasurable_reason: 'needs_operation' })
    api.listSlos.mockResolvedValue([slo({}), wide])
    const { unmount } = renderHome()
    expect(await screen.findByText(/Tracking 1 budget on checkout\./)).toBeInTheDocument()
    expect(screen.getAllByText('needs an operation').length).toBeGreaterThan(0)
    unmount()

    api.listSlos.mockResolvedValue([wide])
    renderHome()
    expect(await screen.findByText('No budgets yet.')).toBeInTheDocument()
    expect(screen.queryByText(/Tracking/)).not.toBeInTheDocument()
    expect(screen.getAllByText('needs an operation').length).toBeGreaterThan(0)
  })

  it("gives an agent's own newest action on its card, not a person's decision filed under it", async () => {
    const approval: AuditEntryInfo = {
      id: 'd1', agent_id: 'error-budget-agent', actor_kind: 'person', actor: 'priya', actor_label: 'priya',
      action_type: 'lift_deploy_freeze', action_label: 'Approved a request to lift a freeze', status: 'approved', outcome: 'executed',
      description: 'Approved by priya: Lift the deployment freeze on checkout?', timestamp: ago(60_000), service: 'checkout', approved_by: 'priya',
    }
    const lift: AuditEntryInfo = {
      id: 'l1', agent_id: 'error-budget-agent', actor_kind: 'agent', actor: 'error-budget-agent', actor_label: 'Error Budget agent',
      action_type: 'lift_deploy_freeze', action_label: 'Lifted a freeze', status: 'executed', outcome: 'executed',
      description: 'Lifted the deployment freeze on checkout: approved by priya.', timestamp: ago(61_000), service: 'checkout', approved_by: 'priya',
    }
    // As GET /api/audit filters them: by agent, by who acted, newest first
    api.listAuditPage.mockImplementation(async ({ agent, actor, limit }: { agent?: string; actor?: string; limit?: number }) =>
      page([approval, lift].filter(e => (!agent || e.agent_id === agent) && (!actor || e.actor_kind === actor)).slice(0, limit)),
    )
    renderHome()
    const ebCard = await card('Error Budget Agent')
    expect(await within(ebCard).findByText('Lifted a freeze · checkout')).toBeInTheDocument()
    expect(within(ebCard).queryByText(/Approved a request/)).not.toBeInTheDocument()
  })

  it('lists budgets with the status the API gives them, under h2 card headings', async () => {
    renderHome()
    const ebCard = await card('Error Budget Agent')
    expect(within(ebCard).getByRole('heading', { level: 2, name: 'Error Budget Agent' })).toBeInTheDocument()
    await waitFor(() => expect(within(ebCard).getByText('Tracking 2 budgets on checkout.')).toBeInTheDocument())
    expect(within(ebCard).getAllByRole('listitem')[0]).toHaveTextContent('breached')
  })
})

describe('Home when the server can only partly answer', () => {
  // keys or SLO tables unreadable: those fields are null, which is no answer
  const SLOS_UNREADABLE = {
    checklist: { ...ARRIVING.checklist, slos_proposed: null },
    pending_proposals: null,
    slo_count: null,
    all_steps_complete: null,
    unreadable: ['slos' as const],
  }

  it('shows a failed check at once: the query does not retry', async () => {
    api.verifyTelemetry.mockRejectedValue(new Error('503 telemetry_check_unavailable'))
    // The app's default: three retries, about 19 s before the failed state. The first
    // retry alone would wait a second, longer than findByText does
    const queryClient = new QueryClient()
    renderHome('/', queryClient)
    expect(await screen.findByText("Part of Home couldn't load.")).toBeInTheDocument()
    expect(queryClient.getQueryCache().find({ queryKey: ['onboarding', 'verify-telemetry'] })?.options.retry).toBe(false)
    expect(api.createFirstAppKey).not.toHaveBeenCalled()
    queryClient.clear()
  })

  it('keeps the last stage, and makes no key, when a later check fails', async () => {
    api.verifyTelemetry.mockResolvedValue(ARRIVING)
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    renderHome('/', queryClient)
    expect(await screen.findByText('Services found: 3')).toBeInTheDocument()
    api.verifyTelemetry.mockRejectedValue(new Error('503 telemetry_check_unavailable'))
    await refetchVerify(queryClient)
    expect(queryClient.getQueryState(['onboarding', 'verify-telemetry'])?.status).toBe('error')
    expect(screen.getByText('2 of 4 done')).toBeInTheDocument()
    expect(screen.getByText('Services found: 3')).toBeInTheDocument()
    expect(api.createFirstAppKey).not.toHaveBeenCalled()
  })

  it('does not take a null for an answer when working out the stage', () => {
    expect(setupStage({ ...ARRIVING, ...SLOS_UNREADABLE }, [])).toBe('arriving')
    expect(setupStage({ ...SET_UP, ...SLOS_UNREADABLE }, SLOS)).toBe('done')
    expect(setupStage({ ...SET_UP, ...SLOS_UNREADABLE }, WARMING_SLOS)).toBe('warming')
  })

  it('says it can\'t tell about proposals, rather than "studying" or none, on first load', async () => {
    api.verifyTelemetry.mockResolvedValue({ ...ARRIVING, ...SLOS_UNREADABLE })
    api.listProposalsByStatus.mockRejectedValue(new Error('502'))
    renderHome()
    expect(await screen.findByText(/Couldn't load whether any are proposed/)).toBeInTheDocument()
    expect(screen.queryByText(/The SLO Agent is studying the traffic/)).not.toBeInTheDocument()
    expect(screen.getByText('2 of 4 done')).toBeInTheDocument()
    expect(await screen.findByText(/Couldn't load whether it has proposed any yet/)).toBeInTheDocument()
    expect(screen.queryByText('First proposals come once the requests show what targets they support.')).not.toBeInTheDocument()
  })

  it('stays on proposed when the count goes null, using the queue\'s list if it has one', async () => {
    api.verifyTelemetry.mockResolvedValue({ ...PROPOSED, pending_proposals: 2 })
    api.listProposalsByStatus.mockResolvedValue([proposal('checkout', 0), proposal('checkout', 1)])
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    renderHome('/', queryClient)
    expect(await screen.findByText(/SLOs proposed for 1 service/)).toBeInTheDocument()
    api.verifyTelemetry.mockResolvedValue({ ...PROPOSED, ...SLOS_UNREADABLE })
    await refetchVerify(queryClient)
    expect(queryClient.getQueryData<TelemetryVerification>(['onboarding', 'verify-telemetry'])?.pending_proposals).toBeNull()
    expect(screen.getByText('2 SLOs proposed for 1 service')).toBeInTheDocument()
    expect(within(await card('SLO Agent')).getByText(/2 proposals are waiting for you/)).toBeInTheDocument()
  })

  it('says couldn\'t load, never zero, when neither the count nor the list can be read', async () => {
    api.verifyTelemetry.mockResolvedValue(PROPOSED)
    api.listProposalsByStatus.mockRejectedValue(new Error('502'))
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    renderHome('/', queryClient)
    expect(await screen.findByText('16 SLOs proposed')).toBeInTheDocument()
    api.verifyTelemetry.mockResolvedValue({ ...PROPOSED, ...SLOS_UNREADABLE })
    await refetchVerify(queryClient)
    const step = screen.getByText("Couldn't load how many.").closest('li')!
    expect(step).toHaveTextContent('SLOs proposed')
    expect(step).not.toHaveTextContent('0 SLOs')
    expect(step).toHaveAttribute('aria-current', 'step')
    const sloCard = await card('SLO Agent')
    expect(within(sloCard).getByText(/Couldn't load the proposals/)).toBeInTheDocument()
    expect(within(sloCard).queryByText(/0 proposals/)).not.toBeInTheDocument()
    expect(within(sloCard).queryByText(/The proposals waiting cover them/)).not.toBeInTheDocument()
  })

  it('never reads "none waiting" from a null once SLOs exist', async () => {
    api.verifyTelemetry.mockResolvedValue({ ...SET_UP, ...SLOS_UNREADABLE })
    api.listSlos.mockResolvedValue(WARMING_SLOS)
    api.listProposalsByStatus.mockRejectedValue(new Error('502'))
    renderHome()
    expect(await screen.findByText(/couldn't load how many still wait/)).toBeInTheDocument()
    expect(within(await card('SLO Agent')).getByText(/couldn't load the proposals/)).toBeInTheDocument()
  })
})

describe("Home's deploy advice, the agent page's answer", () => {
  // Each service's answer as the API words it (the server's policy.deploy_headline), a frozen one's to hold.
  const HEADLINE: Record<string, (service: string) => string> = {
    green: s => `Safe to deploy ${s}`,
    yellow: s => `Deploy ${s} with care`,
    orange: s => `Deploy fixes only to ${s}`,
    red: s => `Hold deploys to ${s}`,
  }
  const budget = (over: { service?: string; zone?: string; is_frozen?: boolean; min_budget_remaining?: number } = {}) => {
    const b = {
      service: 'checkout', slo_count: 1, min_budget_remaining: 96, avg_budget_remaining: 96, max_burn_rate: 0.2,
      zone: 'green', is_frozen: false, ...over,
    }
    return { headline: HEADLINE[b.is_frozen ? 'red' : b.zone]!(b.service), ...b }
  }
  const insights = (service_budgets: object[], warming_up_services: string[] = [], warming_up_holds: object[] = []) =>
    api.getErrorBudgetAgentInsights.mockResolvedValue({ service_budgets, warming_up_services, warming_up_holds })

  beforeEach(() => {
    api.verifyTelemetry.mockResolvedValue(SET_UP)
    api.listSlos.mockResolvedValue([slo({ budget_exhaustion_hours: null })])
  })

  it('says it is safe to deploy, with the budget left and when it runs out', async () => {
    insights([budget()])
    renderHome()
    const ebCard = await card('Error Budget Agent')
    const answer = await within(ebCard).findByText('Safe to deploy checkout')
    expect(answer.className).toContain('text-ok-text')
    expect(answer.parentElement).toHaveTextContent("96.0% of budget left · won't run out this window")
  })

  it('says to hold deploys from the agent\'s zone, or from a recorded freeze', async () => {
    insights([budget({ zone: 'red', min_budget_remaining: 4 })])
    const first = renderHome()
    const answer = await within(await card('Error Budget Agent')).findByText('Hold deploys to checkout')
    expect(answer.className).toContain('text-bad-text')
    first.unmount()

    insights([budget({ zone: 'green', is_frozen: true })])
    renderHome()
    expect(await within(await card('Error Budget Agent')).findByText('Hold deploys to checkout')).toBeInTheDocument()
  })

  it('answers for the worst service when they differ', async () => {
    insights([budget({ service: 'accounts' }), budget({ zone: 'orange' })])
    renderHome()
    expect(await within(await card('Error Budget Agent')).findByText('Deploy fixes only to checkout')).toBeInTheDocument()
  })

  it('names the tightest service when all are safe, not the first by name', async () => {
    api.listSlos.mockResolvedValue([
      slo({ id: 'a', service_name: 'accounts', budget_remaining: 0.9 }),
      slo({ id: 'c', service_name: 'checkout', budget_remaining: 0.4, budget_exhaustion_hours: null }),
      slo({ id: 's', service_name: 'storefront', budget_remaining: 0.7 }),
    ])
    insights([
      budget({ service: 'accounts', min_budget_remaining: 90 }),
      budget({ service: 'checkout', min_budget_remaining: 40 }),
      budget({ service: 'storefront', min_budget_remaining: 70 }),
    ])
    renderHome()
    const answer = await within(await card('Error Budget Agent')).findByText('Safe to deploy all 3 services')
    expect(answer.parentElement).toHaveTextContent("tightest is checkout: 40.0% of budget left · won't run out this window")
  })

  // The figure says what it covers while its SLO's history is shorter than its window, as the agent's messages do
  it.each([
    ['1.1 of 30 days', 26.4, '17.7% of budget left (measured over 1.1 of 30 days)'],
    ['18 hours of 30 days', 18.2, '17.7% of budget left (measured over 18 hours of 30 days)'],
    ['the whole window', null, '17.7% of budget left'],
  ])('says what the budget left covers: %s', async (_, hours, fact) => {
    api.listSlos.mockResolvedValue([slo({ budget_remaining: 0.177, budget_covered_from: hours === null ? null : ago(hours * 3_600_000) })])
    insights([budget({ zone: 'orange', min_budget_remaining: 17.7 })])
    renderHome()
    const answer = await within(await card('Error Budget Agent')).findByText('Deploy fixes only to checkout')
    expect(answer.parentElement).toHaveTextContent(`${fact} · won't run out this window`)
    if (hours === null) expect(answer.parentElement).not.toHaveTextContent('measured over')
  })

  // Each SLO row's budget cell says its span in short units, with the SLO page's explanation on it
  it.each([
    ['1.1 of 30 days', 26.4, 'measured over 1.1 of 30 d'],
    ['18 hours of 30 days', 18.2, 'measured over 18 h of 30 d'],
    ['the whole window', null, null],
  ])('says what each row\'s budget covers: %s', async (_, hours, span) => {
    api.listSlos.mockResolvedValue([slo({ budget_remaining: 0.177, budget_covered_from: hours === null ? null : ago(hours * 3_600_000) })])
    insights([budget({ zone: 'orange', min_budget_remaining: 17.7 })])
    renderHome()
    const home = await card('Error Budget Agent')
    await within(home).findByText('Deploy fixes only to checkout')
    if (span === null) {
      expect(within(home).getByText(/^of 30 d/)).toBeInTheDocument()
      expect(within(home).queryByText(/^measured over/)).toBeNull()
    } else {
      const text = within(home).getByText(span)
      expect(text).toHaveClass('cursor-help', 'border-dotted')
      expect(text).toHaveAttribute('title', expect.stringMatching(/^The telemetry store holds .+ of history for this SLO\. Older requests aren't counted\.$/))
    }
  })

  it('answers for the service with the least left when several share the worst zone', async () => {
    insights([
      budget({ service: 'accounts', zone: 'orange', min_budget_remaining: 20 }),
      budget({ service: 'storefront', zone: 'orange', min_budget_remaining: 12 }),
    ])
    renderHome()
    expect(await within(await card('Error Budget Agent')).findByText('Deploy fixes only to storefront')).toBeInTheDocument()
  })

  it('gives no advice while every budget warms up', async () => {
    api.listSlos.mockResolvedValue(WARMING_SLOS)
    insights([], ['checkout'])
    renderHome()
    const ebCard = await card('Error Budget Agent')
    expect(await within(ebCard).findByText(/No zones, warnings or deploy advice until/)).toBeInTheDocument()
    expect(within(ebCard).queryByText(/deploy checkout/i)).not.toBeInTheDocument()
  })

  // A budget still warming up with a critical burn alert firing holds its service's deploys (warming_up_holds)
  const HELD = { service: 'checkout', slo_id: 'slo-1', headline: 'Hold deploys to checkout', min_budget_remaining: 0 }
  const heldSlo = () =>
    slo({
      budget_status: 'warming_up', budget_warming_up: true, budget_warming_up_until: later(23 * 3_600_000), budget_remaining: 0,
      budget_status_reason: 'budget_spent', budget_exhaustion_hours: 0, burn_rate: 158, budget_covered_from: new Date(Date.now() - 40 * 60_000).toISOString(),
    })

  it('says to hold deploys to a service a warming budget holds, with its budget, in place of "No zones"', async () => {
    api.listSlos.mockResolvedValue([heldSlo()])
    insights([], ['checkout'], [HELD])
    renderHome()
    const ebCard = await card('Error Budget Agent')
    const answer = await within(ebCard).findByText('Hold deploys to checkout')
    expect(answer.className).toContain('text-bad-text')
    expect(answer.parentElement).toHaveTextContent('0% of budget left (measured over 40 minutes of 30 days) · budget spent')
    expect(ebCard).not.toHaveTextContent(/No zones, warnings or deploy advice until|warming up, no advice yet|runs out/)
  })

  it('says to hold a held service over a safe one, and counts only those warming up with nothing held', async () => {
    api.listSlos.mockResolvedValue([heldSlo(), slo({ id: 's', service_name: 'storefront', budget_exhaustion_hours: null })])
    insights([budget({ service: 'storefront' })], ['checkout', 'search'], [HELD])
    renderHome()
    const answer = await within(await card('Error Budget Agent')).findByText('Hold deploys to checkout')
    expect(answer.parentElement).toHaveTextContent('0% of budget left (measured over 40 minutes of 30 days) · budget spent · 1 warming up, no advice yet')
  })

  it('says which services have no advice yet when only some warm up', async () => {
    api.listSlos.mockResolvedValue([slo({ budget_exhaustion_hours: null }), slo({ id: 'new', service_name: 'search', budget_warming_up: true, budget_status: 'warming_up', budget_warming_up_until: later(3_600_000) })])
    insights([budget()], ['search'])
    renderHome()
    const ebCard = await card('Error Budget Agent')
    const answer = await within(ebCard).findByText('Safe to deploy checkout')
    expect(answer.parentElement).toHaveTextContent('1 warming up, no advice yet')
    expect(within(ebCard).queryByText(/No zones, warnings or deploy advice until/)).not.toBeInTheDocument()
  })

  it('gives no advice from a stopped agent, or when the agent\'s answer can\'t load', async () => {
    insights([budget()])
    api.listAgents.mockResolvedValue([agent('slo-agent', 'SLO Agent'), { ...agent('error-budget-agent', 'Error Budget Agent'), status: 'stopped' }])
    const first = renderHome()
    const stopped = await card('Error Budget Agent')
    await within(stopped).findByText('Tracking 1 budget on checkout.')
    await waitFor(() => expect(api.getErrorBudgetAgentInsights).toHaveBeenCalled())
    expect(within(stopped).queryByText(/Safe to deploy/)).not.toBeInTheDocument()
    first.unmount()

    api.listAgents.mockResolvedValue([agent('slo-agent', 'SLO Agent'), agent('error-budget-agent', 'Error Budget Agent')])
    api.getErrorBudgetAgentInsights.mockRejectedValue(new Error('502'))
    renderHome()
    const failed = await card('Error Budget Agent')
    expect(await within(failed).findByText('Tracking 1 budget on checkout.')).toBeInTheDocument()
    expect(within(failed).queryByText(/Safe to deploy|Hold deploys/)).not.toBeInTheDocument()
  })
})
