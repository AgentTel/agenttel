import { describe, it, expect, vi, afterEach } from 'vitest'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { Toaster } from 'sonner'
import { extensions } from '@extensions'
import type { ReactNode } from 'react'
import {
  api,
  type AgentInfo,
  type ApprovalInfo,
  type AuditEntryInfo,
  type ErrorBudgetAgentInsights,
  type ErrorBudgetServiceStatus,
  type ServiceInfo,
  type SloAgentInsights,
  type SloInfo,
  type SloProposalInfo,
  type WarmingUpHold,
} from '../../api/client'
import { WriteAccessProvider } from '@/ui/WriteAccess'
import { UNDO_MS } from '../../components/decisions/held'
import { headingJumps, headingLevels } from '../../test/headings'
import { AgentDetail } from '../AgentDetail'
import { ErrorBudgetAgentDetail } from '../ErrorBudgetAgentDetail'
import { SloAgentDetail } from '../SloAgentDetail'
import { LIFTED, ONE_ASK_THREE_WAYS, OTHER_ENDINGS, POLICY_REFUSED, ROWS_WRITTEN_AT } from './auditRows'

const NOW = new Date().toISOString()

function agent(over: Partial<AgentInfo>): AgentInfo {
  return {
    id: 'slo-agent',
    name: 'SLO Agent',
    description: 'From the API',
    status: 'running',
    config: { loop_interval_seconds: 30, policy: 'require-approval', enabled: true, params: {} },
    last_run: NOW,
    last_heartbeat: null,
    actions_today: 0,
    execution_summary: null,
    recent_actions: [],
    ...over,
  }
}

const AGENTS = [
  agent({}),
  agent({ id: 'error-budget-agent', name: 'Error Budget Agent' }),
  agent({ id: 'plain-agent', name: 'Plain Agent', description: 'Does one thing' }),
]

function slo(over: Partial<SloInfo>): SloInfo {
  return {
    id: 'slo-1',
    name: 'checkout-availability',
    service_name: 'checkout',
    operation_name: 'POST /checkout',
    slo_type: 'availability',
    target: 0.9789,
    objective: 0.9789,
    threshold_ms: null,
    statement: '97.89% availability',
    statement_short: '97.89%',
    bad_noun: 'failed requests',
    window_days: 30,
    burn_rate: 0.197,
    budget_remaining: 0.7614,
    budget_status: 'healthy',
    budget_exhaustion_hours: null,
    budget_covered_from: null,
    ...over,
  }
}

const SLOS = [slo({}), slo({ id: 'slo-2', operation_name: 'GET /never', target: 0.99, budget_status: 'no_data', budget_remaining: null, burn_rate: null, budget_exhaustion_hours: null })]

// The explainer when a freeze doesn't lift by itself: when the agent leaves one to a person, and when it asks first.
const HELD_EXPLAINED =
  "It lifts by itself once the budget is back above 15%, if this agent recorded it and none of the service's SLOs was removed. You can lift it sooner."
const ASKS_EXPLAINED =
  "It lifts by itself once the budget is back above 15%, if this agent recorded it and none of the service's SLOs was removed. If what those SLOs count has changed since it froze, the agent asks in Decisions before lifting it. You can lift it sooner."

// Each service's answer as the API words it (the server's policy.deploy_headline), a frozen one's to hold.
const HEADLINE: Record<ErrorBudgetServiceStatus['zone'], (service: string) => string> = {
  green: s => `Safe to deploy ${s}`,
  yellow: s => `Deploy ${s} with care`,
  orange: s => `Deploy fixes only to ${s}`,
  red: s => `Hold deploys to ${s}`,
}

function budget(over: Partial<ErrorBudgetServiceStatus>): ErrorBudgetServiceStatus {
  const b = { service: 'checkout', slo_count: 2, min_budget_remaining: 76.14, avg_budget_remaining: 76.14, max_burn_rate: 0.197, zone: 'green' as const, is_frozen: false, ...over }
  return { headline: HEADLINE[b.is_frozen ? 'red' : b.zone](b.service), ...b }
}

function ebInsights(over: Partial<ErrorBudgetAgentInsights> = {}): ErrorBudgetAgentInsights {
  return {
    agent: AGENTS[1]!,
    summary: { total_services: 1, zone_counts: {}, frozen_services: 0, services_at_risk: 0, total_actions: 0 },
    service_budgets: [budget({})],
    warming_up_services: [],
    recent_actions: [],
    budget_snapshots: [],
    burn_rate_trends: {},
    freeze_history: {},
    deploy_correlations: [],
    incident_correlations: [],
    ...over,
  }
}

const sloInsights = {
  agent: AGENTS[0]!,
  summary: { total_services: 4, total_operations: 9, covered_operations: 1, uncovered_operations: 8, coverage_pct: 11.1, active_slos: 2, pending_proposals: 2, budgets_at_risk: 0 },
  coverage: [
    { service_name: 'checkout', tier: 'standard', coverage_pct: 33, operations: [{ name: 'POST /checkout', metrics: {}, slos: { availability: {}, latency: null } }, { name: 'POST /payments', metrics: {}, slos: { availability: null, latency: null } }] },
  ],
  proposals: [],
  budgets: [],
  benchmarks: { burn_rate_alert_windows: [{ severity: 'page', burn_rate: 14.4, description: 'over 1 hour and 5 minutes' }] },
  alerts: [],
  burn_sparklines: {},
  recommendations: [],
  incident_correlations: [],
  latest_report: null,
  report_history: [],
} as unknown as SloAgentInsights

const proposal = (over: Partial<SloProposalInfo>): SloProposalInfo => ({
  id: 'p1', agent_id: 'slo-agent', service_name: 'checkout', operation_name: 'POST /payments', slo_type: 'availability',
  proposed_target: 0.999, reasoning: '', observed_baseline: 0.9998, headroom_pct: 0, created_at: NOW, status: 'pending', risk: 'roomy', ...over,
})

const FREEZE: ApprovalInfo = {
  id: 'ap-1', agent_id: 'error-budget-agent', action_type: 'enforce_deployment_freeze', description: 'Freeze deploys to checkout',
  reasoning: '', risk_level: 'high', status: 'pending', approver_role: 'operator', created_at: NOW, params: { service: 'checkout' },
}

function entry(over: Partial<AuditEntryInfo>): AuditEntryInfo {
  return {
    id: 'a1', agent_id: 'slo-agent', action_type: 'accept_slo_proposal', description: 'Accepted the proposed availability SLO for checkout POST /checkout',
    action_label: 'Accepted an SLO proposal', service: 'checkout', operation: 'POST /checkout',
    status: 'executed', timestamp: NOW, actor_kind: 'person', actor_label: 'admin', input_data: { slo_id: 'slo-1' }, ...over,
  }
}

function setup({
  agents = AGENTS,
  eb = ebInsights(),
  approvals = [] as ApprovalInfo[],
  proposals = [
    proposal({}),
    proposal({ id: 'p2', slo_type: 'latency', proposed_target: 725, observed_baseline: 659 }),
    // POST /checkout already has an SLO: its latency proposal covers nothing new
    proposal({ id: 'p3', operation_name: 'POST /checkout', slo_type: 'latency', proposed_target: 700, observed_baseline: 558 }),
  ],
  services = [{ name: 'accounts', tier: 'standard', first_seen: '', last_seen: '', status: 'no_slo', pending_proposals: 4 }] as ServiceInfo[],
  audit = [] as AuditEntryInfo[],
  slos = SLOS,
  slo = sloInsights,
} = {}) {
  return {
    agents: vi.spyOn(api, 'listAgents').mockResolvedValue(agents),
    eb: vi.spyOn(api, 'getErrorBudgetAgentInsights').mockResolvedValue(eb),
    slo: vi.spyOn(api, 'getAgentInsights').mockResolvedValue(slo),
    slos: vi.spyOn(api, 'listSlos').mockResolvedValue(slos),
    budget: vi.spyOn(api, 'getSlobudget').mockImplementation(async id => ({ slo: SLOS[0]!, budget: { budget_remaining: 0.08, burn_rate: 7, firing_alert: id === 'slo-1' ? FIRING : null, status_since: NOW } })),
    services: vi.spyOn(api, 'listServices').mockResolvedValue(services),
    proposals: vi.spyOn(api, 'listProposalsByStatus').mockResolvedValue(proposals),
    approvals: vi.spyOn(api, 'listApprovals').mockResolvedValue(approvals),
    audit: vi.spyOn(api, 'listAuditPage').mockResolvedValue({ data: audit, meta: { total: audit.length, limit: 100, offset: 0, has_more: false, next_cursor: null } }),
    stop: vi.spyOn(api, 'stopAgent').mockResolvedValue({} as never),
    unfreeze: vi.spyOn(api, 'unfreezeService').mockResolvedValue({ service: 'checkout', frozen: false }),
    resolve: vi.spyOn(api, 'resolveApproval').mockResolvedValue({ ...FREEZE, status: 'approved', execution_status: 'executed' }),
  }
}

function renderAt(path: string, page: ReactNode, role = 'operator') {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <WriteAccessProvider readOnlyDemo={false} role={role}>
          <Routes>
            <Route path="/agents/:agentId" element={page} />
          </Routes>
          <Toaster />
        </WriteAccessProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const answer = () => screen.findByRole('region', { name: "The agent's answer" })

const FIRING = { severity: 'page', long_window_hours: 6, short_window_minutes: 30, threshold: 6, long_burn_rate: 6.2, short_burn_rate: 7 }

/** An override lets deploys through: the opposite of a freeze. */
const OVERRIDE: ApprovalInfo = { ...FREEZE, id: 'ap-o', action_type: 'override_deployment_freeze', description: 'Override the freeze on checkout' }

afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('agent pages: the shell', () => {
  it('has four tabs, with tabs another build registers before Settings, and a blue Decisions count', async () => {
    setup()
    renderAt('/agents/slo-agent', <SloAgentDetail />)
    expect(await screen.findByRole('heading', { level: 1, name: 'SLO Agent' })).toBeInTheDocument()
    await waitFor(() => expect(screen.getByRole('tab', { name: /Decisions/ })).toHaveTextContent('3'))
    expect(screen.getAllByRole('tab').map(t => t.textContent?.replace(/\d+$/, ''))).toEqual([
      'Overview',
      'Decisions',
      'Activity',
      ...extensions.agentDetailTabs.map(t => t.label),
      'Settings',
    ])
    expect(within(screen.getByRole('tab', { name: /Decisions/ })).getByText('3')).toHaveClass('bg-accent-soft', 'text-accent-text')
  })

  // The tabs' row scrolls by itself; a column as wide as its content made the page scroll with it at 320px
  it('lets its column be narrower than its tabs, as it loads and once it has', async () => {
    setup()
    const { container } = renderAt('/agents/slo-agent', <SloAgentDetail />)
    expect(screen.getByRole('status', { name: 'Loading the agent' })).toHaveClass('grid-cols-[minmax(0,1fr)]')
    await screen.findByRole('heading', { level: 1, name: 'SLO Agent' })
    expect(container.firstElementChild).toHaveClass('grid', 'grid-cols-[minmax(0,1fr)]')
  })

  it('says it is running, when it last checked and what it watches', async () => {
    setup()
    renderAt('/agents/slo-agent', <SloAgentDetail />)
    expect(await screen.findByText(/^Running$/)).toBeInTheDocument()
    expect(screen.getByText(/^last check just now/)).toBeInTheDocument()
    expect(await screen.findByText('watching 2 SLOs')).toBeInTheDocument()
  })

  it.each([
    ['SLO', '/agents/slo-agent', <SloAgentDetail />],
    ['Error Budget', '/agents/error-budget-agent', <ErrorBudgetAgentDetail />],
  ])('ends the %s agent status line on its last part when there are no SLOs to watch', async (_name, path, page) => {
    const mocks = setup({ slos: [] })
    renderAt(path, page)
    const line = (await screen.findByText(/^Running$/)).closest('p')!
    await waitFor(() => expect(mocks.slos).toHaveBeenCalled())
    await act(async () => {})
    expect(line).toHaveTextContent(/^Running·last check just now/)
    expect(within(line).getAllByText('·')).toHaveLength(1)
    expect(line.textContent).not.toMatch(/·$/)
  })

  it('greys the last answer while the agent is stopped', async () => {
    setup({ agents: [agent({ status: 'stopped' }), ...AGENTS.slice(1)] })
    renderAt('/agents/slo-agent', <SloAgentDetail />)
    expect(await answer()).toHaveTextContent('Stopped. This is the answer from its last check')
  })

  it("shows the agent's slice of the decision queue", async () => {
    setup()
    renderAt('/agents/slo-agent?tab=decisions', <SloAgentDetail />)
    expect(await screen.findByRole('article', { name: 'checkout · POST /payments' })).toBeInTheDocument()
  })

  it.each([
    ["an SLO proposal's card", '/agents/slo-agent?tab=decisions', <SloAgentDetail />, 'checkout · POST /payments'],
    ["an agent's request", '/agents/error-budget-agent?tab=decisions', <ErrorBudgetAgentDetail />, 'Freeze deploys to checkout'],
  ])('has no jump in its heading levels down to %s', async (_name, path, page, title) => {
    setup({ approvals: [FREEZE] })
    renderAt(path, page)
    await screen.findByRole('article', { name: title })
    expect(headingJumps(headingLevels())).toEqual([])
    expect(screen.getByRole('heading', { name: title }).tagName).toBe('H2')
  })

  it.each(['budget recovered', 'SLO changed'])('words a closed freeze request from its reason: %s', async reason => {
    setup({ audit: [entry({ action_type: 'close_freeze_request', action_label: 'Closed a freeze request', input_data: { service: 'checkout', approval_id: 'a1' }, output_data: { approval_id: 'a1', closed_reason: reason } })] })
    renderAt('/agents/slo-agent?tab=activity', <SloAgentDetail />)
    const day = await screen.findByRole('region', { name: /^Today · / })
    expect(day).toHaveTextContent(`Closed the freeze request: ${reason}`)
  })

  it.each(['budget fell to 10% or less', 'freeze already ended'])('words a closed request to lift a freeze from its reason: %s', async reason => {
    setup({
      audit: [
        entry({
          action_type: 'close_lift_request', action_label: 'Closed a request to lift a freeze', service: 'checkout',
          input_data: { service: 'checkout', approval_id: 'a1' }, output_data: { approval_id: 'a1', closed_reason: reason },
        }),
      ],
    })
    renderAt('/agents/slo-agent?tab=activity', <SloAgentDetail />)
    const day = await screen.findByRole('region', { name: /^Today · / })
    expect(day).toHaveTextContent(`Closed the request to lift the freeze on checkout: ${reason}`)
    expect(day).not.toHaveTextContent('Closed a request to lift a freeze')
  })

  it('words a lift the Error Budget agent asked about from who approved it', async () => {
    setup({
      audit: [
        entry({
          id: 'a1', agent_id: 'error-budget-agent', actor_kind: 'agent', actor_label: 'Error Budget agent',
          action_type: 'lift_deploy_freeze', action_label: 'Lifted a freeze', service: 'checkout', operation: null, approved_by: 'sam',
          description: 'Lifted the deployment freeze on checkout: approved by sam.', input_data: { service: 'checkout', freeze_id: 'f1' },
        }),
      ],
    })
    renderAt('/agents/slo-agent?tab=activity', <SloAgentDetail />)
    const day = await screen.findByRole('region', { name: /^Today · / })
    expect(day).toHaveTextContent('Lifted the deployment freeze on checkout: approved by sam.')
    expect(day).not.toHaveTextContent('Lifted a freeze')
  })

  it('keeps the label for a lift no one approved, and for the decision on one', async () => {
    setup({
      audit: [
        // Run through the chat tool's action gate: the row names no approver.
        entry({
          id: 'a1', agent_id: 'error-budget-agent', action_type: 'lift_deploy_freeze', action_label: 'Lifted a freeze', service: 'checkout',
          operation: null, description: 'Lift deploy freeze on checkout: please', input_data: { service: 'checkout' },
        }),
        // The decision's own row, the person's: approved, and the run's row says what was done.
        entry({
          id: 'a2', agent_id: 'error-budget-agent', actor_kind: 'person', actor: 'sam', actor_label: 'sam',
          action_type: 'lift_deploy_freeze', action_label: 'Approved a request to lift a freeze', service: 'checkout',
          operation: null, status: 'approved', outcome: 'executed', approved_by: 'sam', description: 'Approved by sam: Lift the deployment freeze on checkout?',
          input_data: { service: 'checkout', freeze_id: 'f1' }, output_data: { approval_id: 'p1', run_logged: true },
        }),
      ],
    })
    renderAt('/agents/slo-agent?tab=activity', <SloAgentDetail />)
    const day = await screen.findByRole('region', { name: /^Today · / })
    expect(within(day).getAllByText('Lifted a freeze')).toHaveLength(1)
    expect(within(day).getByText('Approved a request to lift a freeze')).toBeInTheDocument()
    expect(day).not.toHaveTextContent('approved by sam.')
  })

  /** Each row's lines: who acted, the label, then what's under it. */
  async function activityLines(audit: AuditEntryInfo[]) {
    // The shared rows carry a fixed time: read them on that day, so they file under Today.
    // Only Date is faked: the queries and waitFor keep real timers. afterEach puts the clock back.
    vi.useFakeTimers({ toFake: ['Date'], now: new Date(ROWS_WRITTEN_AT) })
    setup({ audit })
    renderAt('/agents/error-budget-agent?tab=activity', <ErrorBudgetAgentDetail />)
    const day = await screen.findByRole('region', { name: /^Today · / })
    return within(day).getAllByRole('listitem').map(li => {
      // The line above the label: an avatar (hidden from readers), then the name
      const who = [...li.querySelector('[aria-hidden="true"]')!.parentElement!.childNodes].filter(n => n.nodeType === Node.TEXT_NODE)
      return [who.map(n => n.textContent).join(''), ...[...li.querySelectorAll('p')].map(p => p.textContent)]
    })
  }

  it('says a lift that lifted nothing was tried, and why, without "Failed:" or red', async () => {
    expect(await activityLines(ONE_ASK_THREE_WAYS)).toEqual([
      ['priya', 'Rejected a request to lift a freeze', 'checkout'],
      ['priya', 'Approved a request to lift a freeze', 'checkout'],
      ['Error Budget agent', 'Tried to lift a freeze', 'checkout', 'Nothing lifted: the freeze on checkout had already ended.'],
      ['Error Budget agent', 'Asked to lift a freeze', 'checkout'],
    ])
    const why = screen.getByText('Nothing lifted: the freeze on checkout had already ended.')
    expect(why).toHaveClass('font-medium', 'text-text')
    expect(why.className).not.toMatch(/bad|warn|ok-/)
    expect(screen.queryByText(/^Failed: /)).not.toBeInTheDocument()
  })

  it('keeps its own sentence for a lift a person approved, under the approval', async () => {
    expect(await activityLines(LIFTED)).toEqual([
      ['priya', 'Approved a request to lift a freeze', 'checkout'],
      ['Error Budget agent', 'Lifted the deployment freeze on checkout: approved by priya.', 'checkout'],
    ])
  })

  it('reads a run that errored, an approval with no run row, record-only and an unlabelled action', async () => {
    expect(await activityLines(OTHER_ENDINGS)).toEqual([
      ['Error Budget agent', 'Tried to lift a freeze', 'checkout', 'The action failed'],
      ['priya', 'Approved a request to create an SLO', 'checkout', "stopped-agent isn't running, so the action wasn't carried out"],
      ['Error Budget agent', 'Would have lifted a freeze', 'checkout'],
      ['Quiet agent', 'Tried to: scale service', 'Service not found'],
    ])
  })

  it('says why a row policy refused was only tried, at the weight the audit log gives it', async () => {
    expect(await activityLines(POLICY_REFUSED)).toEqual([
      ['SLO agent', 'Tried to: delete service', 'checkout', 'Denied by policy'],
      ['Error Budget agent', 'Tried to lift a freeze', 'checkout', 'Denied by policy'],
    ])
    for (const why of screen.getAllByText('Denied by policy')) {
      expect(why).toHaveClass('text-text-3')
      expect(why).not.toHaveClass('font-medium')
    }
  })

  it('reads a record-only close of a request to lift as what would have happened', async () => {
    setup({
      audit: [
        entry({
          action_type: 'close_lift_request', status: 'skipped', outcome: 'skipped', action_label: 'Would have closed a request to lift a freeze',
          service: 'checkout', input_data: { service: 'checkout', closed_reason: 'freeze already ended' }, output_data: { action_id: 'a1', result: null },
        }),
      ],
    })
    renderAt('/agents/slo-agent?tab=activity', <SloAgentDetail />)
    const day = await screen.findByRole('region', { name: /^Today · / })
    expect(day).toHaveTextContent('Would have closed a request to lift a freeze')
    expect(day).not.toHaveTextContent('Closed the request to lift')
  })

  it('reads a record-only freeze close as what would have happened', async () => {
    setup({ audit: [entry({ action_type: 'close_freeze_request', status: 'skipped', outcome: 'skipped', action_label: 'Would have closed a freeze request', input_data: { service: 'checkout', closed_reason: 'budget recovered' }, output_data: { action_id: 'a1', result: null } })] })
    renderAt('/agents/slo-agent?tab=activity', <SloAgentDetail />)
    const day = await screen.findByRole('region', { name: /^Today · / })
    expect(day).toHaveTextContent('Would have closed a freeze request')
    expect(day).not.toHaveTextContent('Closed the freeze request')
  })

  it('lists what changed by day, for this agent or every agent', async () => {
    const calls = setup({ audit: [entry({})] })
    renderAt('/agents/slo-agent?tab=activity', <SloAgentDetail />)
    const day = await screen.findByRole('region', { name: /^Today · / })
    expect(day).toHaveTextContent('admin')
    expect(day).toHaveTextContent('Accepted an SLO proposal')
    expect(day).toHaveTextContent('checkout · POST /checkout')
    expect(within(day).getByRole('link', { name: 'Open SLO' })).toHaveAttribute('href', '/slos/slo-1')
    expect(screen.getByText('1 change in the last 7 days')).toBeInTheDocument()
    expect(calls.audit).toHaveBeenLastCalledWith(expect.objectContaining({ agent: 'slo-agent', from: 'now-7d' }))
    await userEvent.click(screen.getByRole('button', { name: 'Every agent' }))
    await waitFor(() => expect(calls.audit).toHaveBeenLastCalledWith(expect.objectContaining({ agent: undefined })))
    await userEvent.click(screen.getByRole('button', { name: '30 days' }))
    await waitFor(() => expect(calls.audit).toHaveBeenLastCalledWith(expect.objectContaining({ from: 'now-30d' })))
  })

  it('links a freeze, its closes, lifts and override, and a budget warning to their service, though they name an SLO', async () => {
    const budgets = { agent_id: 'error-budget-agent', actor_kind: 'agent', actor_label: 'Error Budget agent', operation: null, input_data: { service: 'checkout', slo_id: 'slo-1' } } as const
    setup({
      audit: [
        entry({ id: 'w', action_type: 'budget_warning', action_label: 'Raised a budget warning', ...budgets }),
        entry({ id: 'f', action_type: 'enforce_deployment_freeze', action_label: 'Recorded a freeze', ...budgets }),
        entry({ id: 'c', action_type: 'close_freeze_request', action_label: 'Closed a freeze request', ...budgets }),
        entry({ id: 'l', action_type: 'lift_deployment_freeze', action_label: 'Lifted a freeze', ...budgets }),
        // A lift asked for through a tool, run once a person approved it, naming the SLO its ask named, which its
        // request kept (platform/approval.py)
        entry({ id: 't', action_type: 'lift_deploy_freeze', action_label: 'Lifted a freeze', ...budgets }),
        // A person's ask to override a freeze, naming the SLO its request keeps, the freeze's (error_budget/agent.py, ask_slo)
        entry({ id: 'o', action_type: 'override_deployment_freeze', action_label: 'Asked to override a freeze', status: 'pending_approval', ...budgets }),
        // The close of the agent's own ask to lift, naming the SLO its request kept for the ask (platform/approval.py)
        entry({
          id: 'x', action_type: 'close_lift_request', action_label: 'Closed a request to lift a freeze', ...budgets,
          output_data: { approval_id: 'a1', closed_reason: 'freeze already ended' },
        }),
        entry({ id: 's' }),
      ],
    })
    renderAt('/agents/slo-agent?tab=activity', <SloAgentDetail />)
    const day = await screen.findByRole('region', { name: /^Today · / })
    const links = within(day).getAllByRole('link', { name: 'Open service' })
    expect(links.map(link => link.getAttribute('href'))).toEqual(Array(7).fill('/services/checkout'))
    // A row about the SLO itself still opens it
    expect(within(day).getByRole('link', { name: 'Open SLO' })).toHaveAttribute('href', '/slos/slo-1')
  })

  it('links to the full audit log from the Activity tab', async () => {
    setup({ audit: [entry({})] })
    renderAt('/agents/slo-agent?tab=activity', <SloAgentDetail />)
    expect(await screen.findByRole('link', { name: 'Full audit log' })).toHaveAttribute('href', '/settings/audit')
  })

  it('keeps the audit log link when nothing changed', async () => {
    setup()
    renderAt('/agents/plain-agent?tab=activity', <AgentDetail />)
    expect(await screen.findByText('Nothing changed')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Full audit log' })).toHaveAttribute('href', '/settings/audit')
  })

  it('says when nothing changed', async () => {
    setup()
    renderAt('/agents/slo-agent?tab=activity', <SloAgentDetail />)
    expect(await screen.findByText('Nothing changed')).toBeInTheDocument()
    expect(screen.getByText('No changes in the last 7 days')).toBeInTheDocument()
  })

  it.each([
    ['record-only', 'Off: record only'],
    ['disabled', 'Off: not running'],
  ] as const)('names the %s policy in its own words', async (policy, words) => {
    const base = AGENTS[0]!
    setup({ agents: [{ ...base, config: { ...base.config, policy } }] })
    renderAt('/agents/slo-agent?tab=settings', <SloAgentDetail />)
    expect(await screen.findByText(new RegExp(`^${words}`))).toBeInTheDocument()
  })

  it('says how it decides, and asks before it stops', async () => {
    const calls = setup()
    renderAt('/agents/slo-agent?tab=settings', <SloAgentDetail />)
    expect(await screen.findByText(/^Asks you first/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Change in Agent policies' })).toHaveAttribute('href', '/settings/policies')
    expect(screen.getByText('Every 30 s')).toBeInTheDocument()
    expect(
      screen.getByText(
        'An availability and a latency SLO for each entry operation with traffic. Under 24 hours of data a proposal is marked provisional. The agent re-checks waiting proposals daily, and availability ones under 24 hours of data hourly, unless you changed the target.',
      ),
    ).toBeInTheDocument()
    expect(await screen.findByText('Page at 14.4×: over 1 hour and 5 minutes')).toBeInTheDocument()
    // The old config editor, with its ungated Enabled switch, is gone
    expect(screen.queryByRole('switch')).not.toBeInTheDocument()
    expect(screen.queryByText('Agent Configuration')).not.toBeInTheDocument()
    const stop = screen.getByRole('button', { name: 'Stop agent…' })
    await userEvent.click(stop)
    const confirm = screen.getByRole('group', { name: 'Stop the SLO Agent?' })
    // The safe choice has focus; Cancel gives it back to Stop
    expect(within(confirm).getByRole('button', { name: 'Cancel' })).toHaveFocus()
    await userEvent.click(within(confirm).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(screen.getByRole('button', { name: 'Stop agent…' })).toHaveFocus())
    await userEvent.click(screen.getByRole('button', { name: 'Stop agent…' }))
    expect(calls.stop).not.toHaveBeenCalled()
    await userEvent.click(within(screen.getByRole('group', { name: 'Stop the SLO Agent?' })).getByRole('button', { name: 'Stop agent' }))
    await waitFor(() => expect(calls.stop).toHaveBeenCalledWith('slo-agent'))
  })

  it('pages back through older changes', async () => {
    const calls = setup({ audit: [entry({})] })
    calls.audit.mockResolvedValueOnce({ data: [entry({})], meta: { total: 2, limit: 100, offset: 0, has_more: true, next_cursor: 'c2' } })
    calls.audit.mockResolvedValueOnce({ data: [entry({ id: 'a2', action_label: 'Dismissed an SLO proposal' })], meta: { total: 2, limit: 100, offset: 0, has_more: false, next_cursor: null } })
    renderAt('/agents/slo-agent?tab=activity', <SloAgentDetail />)
    await userEvent.click(await screen.findByRole('button', { name: 'Show older changes' }))
    expect(await screen.findByText('Dismissed an SLO proposal')).toBeInTheDocument()
    expect(calls.audit).toHaveBeenLastCalledWith(expect.objectContaining({ cursor: 'c2' }))
    expect(screen.queryByRole('button', { name: 'Show older changes' })).not.toBeInTheDocument()
  })

  it('explains instead of stopping for a viewer', async () => {
    const calls = setup()
    renderAt('/agents/slo-agent?tab=settings', <SloAgentDetail />, 'viewer')
    await userEvent.click(await screen.findByRole('button', { name: 'Stop agent…' }))
    expect(screen.getByRole('status')).toHaveTextContent("Stop agent… isn't available. You have view-only access.")
    expect(screen.queryByRole('group', { name: /Stop the/ })).not.toBeInTheDocument()
    expect(calls.stop).not.toHaveBeenCalled()
  })
})

describe('SLO agent page', () => {
  it('says there is nothing to cover yet, with no chip for a service with no operations', async () => {
    setup({
      slo: {
        ...sloInsights,
        summary: { ...sloInsights.summary, total_services: 1, total_operations: 0, covered_operations: 0, uncovered_operations: 0 },
        coverage: [{ service_name: 'items-api', tier: 'standard', coverage_pct: 0, operations: [] }],
      } as unknown as SloAgentInsights,
    })
    renderAt('/agents/slo-agent', <SloAgentDetail />)
    const verdict = await answer()
    expect(verdict).toHaveTextContent('No operations to cover yet')
    expect(verdict).not.toHaveTextContent('0 of 0')
    expect(verdict).not.toHaveTextContent('items-api')
  })

  it('answers how much is covered, with what waits and the SLOs it watches', async () => {
    setup()
    renderAt('/agents/slo-agent', <SloAgentDetail />)
    const verdict = await answer()
    expect(verdict).toHaveTextContent('How much is covered?')
    expect(verdict).toHaveTextContent('1 of 9 operations have an SLO')
    await waitFor(() => expect(verdict).toHaveTextContent('3 proposals would cover 1 more'))
    expect(within(verdict).getByRole('list', { name: 'Coverage by service' })).toHaveTextContent('checkout 1 of 2')
    expect(within(verdict).getByRole('link', { name: 'Review' })).toHaveAttribute('href', '/agents/slo-agent?tab=decisions')
    const watching = await screen.findByRole('list', { name: 'SLOs' })
    expect(within(watching).getByRole('link', { name: 'checkout · POST /checkout' })).toHaveAttribute('href', '/slos/slo-1')
    expect(watching).toHaveTextContent('0.2× burn · last hour')
    expect(within(watching).getByText('No data')).toBeInTheDocument()
  })
})

describe('SLO agent page: alerts and failures', () => {
  it('shows only the burn alerts firing now, from the SLO API', async () => {
    const calls = setup({ slos: [slo({ budget_status: 'at_risk', budget_status_reason: 'alert_firing', budget_remaining: 0.08 }), SLOS[1]!] })
    // The agent's alert memory keeps old alerts: they aren't shown
    calls.slo.mockResolvedValue({ ...sloInsights, alerts: [{ slo_id: 'old', slo_name: 'old', service: 'checkout', operation: 'GET /old' } as never] })
    renderAt('/agents/slo-agent', <SloAgentDetail />)
    const alerts = await screen.findAllByRole('heading', { name: 'Burn alert' })
    expect(alerts).toHaveLength(1)
    const card = alerts[0]!.closest('div.rounded-token') as HTMLElement
    expect(card).toHaveTextContent('checkout · POST /checkout is burning 6.2× over 6 h and 7× over 30 min, with 8.0% of the budget left.')
    expect(screen.queryByText(/GET \/old/)).not.toBeInTheDocument()
  })

  // A budget left measured over less than its SLO's window says its span, as the agents' messages do
  it.each([
    ['1.1 of 30 days', 26.4, ' (measured over 1.1 of 30 days)'],
    ['18 hours of 30 days', 18.2, ' (measured over 18 hours of 30 days)'],
    ['the whole window', null, ''],
  ])("gives a burn alert's budget left its span: %s", async (_, hours, measured) => {
    const coveredFrom = hours === null ? null : new Date(Date.now() - hours * 3_600_000).toISOString()
    setup({ slos: [slo({ budget_status: 'at_risk', budget_status_reason: 'alert_firing', budget_remaining: 0.08, budget_covered_from: coveredFrom }), SLOS[1]!] })
    renderAt('/agents/slo-agent', <SloAgentDetail />)
    const [alert] = await screen.findAllByRole('heading', { name: 'Burn alert' })
    const card = alert!.closest('div.rounded-token') as HTMLElement
    expect(card).toHaveTextContent(`with 8.0% of the budget left${measured}.`)
    if (!measured) expect(card).not.toHaveTextContent('measured over')
  })

  it('says which provisional proposals the agent re-checks hourly and which daily', async () => {
    setup({ proposals: [proposal({ provisional: true, data_hours: 3 }), proposal({ id: 'p2', slo_type: 'latency', proposed_target: 725, observed_baseline: 659 })] })
    renderAt('/agents/slo-agent', <SloAgentDetail />)
    const verdict = await answer()
    await waitFor(() =>
      expect(verdict).toHaveTextContent(
        'Some proposals are provisional: they rest on under 24 hours of data. The agent re-checks availability ones hourly, unless you changed the target, and latency ones daily.',
      ),
    )
  })

  it("counts proposals, not an agent's requests, in what would be covered", async () => {
    setup({ approvals: [{ ...FREEZE, agent_id: 'slo-agent' }] })
    renderAt('/agents/slo-agent', <SloAgentDetail />)
    const verdict = await answer()
    await waitFor(() => expect(verdict).toHaveTextContent('3 proposals would cover 1 more'))
    expect(verdict).toHaveTextContent('3 proposals waiting for you')
  })

  it('says it could not load the SLOs, rather than "No SLOs yet"', async () => {
    const calls = setup()
    calls.slos.mockRejectedValue(new Error('down'))
    renderAt('/agents/slo-agent', <SloAgentDetail />)
    expect(await screen.findByText("Couldn't load the SLOs.")).toBeInTheDocument()
    expect(screen.queryByText(/No SLOs yet/)).not.toBeInTheDocument()
  })
})

describe('Error Budget agent page', () => {
  it('answers "Can I deploy?" from the agent\'s zone, with the budget and when it runs out', async () => {
    setup()
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    expect(verdict).toHaveTextContent('Can I deploy?')
    expect(verdict).toHaveTextContent('Safe to deploy checkout')
    // The same figure as the budget cell below
    expect(verdict).toHaveTextContent('76.1% of budget left')
    expect(verdict).toHaveTextContent("won't run out this window")
    const rows = await screen.findByRole('list', { name: 'Service budgets' })
    expect(rows).toHaveTextContent('2 SLOs · budget from POST /checkout, 97.89% availability')
    expect(await screen.findByText(/no SLO · 4 proposals waiting/)).toBeInTheDocument()
    expect(screen.getByText('No freezes recorded.')).toBeInTheDocument()
  })

  // The figure says what it covers while its SLO's history is shorter than its window, as the agent's messages do
  it.each([
    ['1.1 of 30 days', 26.4, '17.7% of budget left (measured over 1.1 of 30 days)'],
    ['18 hours of 30 days', 18.2, '17.7% of budget left (measured over 18 hours of 30 days)'],
    ['the whole window', null, '17.7% of budget left'],
  ])('says what the budget left in its answer covers: %s', async (_, hours, fact) => {
    const covered = hours === null ? null : new Date(Date.now() - hours * 3_600_000).toISOString()
    setup({
      slos: [slo({ budget_remaining: 0.177, budget_covered_from: covered })],
      eb: ebInsights({ service_budgets: [budget({ zone: 'orange', min_budget_remaining: 17.7 })] }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    await waitFor(() => expect(verdict).toHaveTextContent(fact))
    if (hours === null) expect(verdict).not.toHaveTextContent('measured over')
  })

  // Each row says its own span, so the page has no line of its own about the shortest history
  it.each([
    ['1.1 of 30 days', 26.4, 'measured over 1.1 of 30 d', 'The telemetry store holds 1.1 days of history for this SLO.'],
    ['18 hours of 30 days', 18.2, 'measured over 18 h of 30 d', 'The telemetry store holds 18 hours of history for this SLO.'],
  ])('says what each service row\'s budget covers, with the explanation on its span: %s', async (_, hours, span, explanation) => {
    const covered = new Date(Date.now() - hours * 3_600_000).toISOString()
    setup({
      slos: [slo({ budget_remaining: 0.177, budget_status: 'at_risk', budget_covered_from: covered })],
      eb: ebInsights({ service_budgets: [budget({ zone: 'orange', min_budget_remaining: 17.7, covered_from: covered })] }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const rows = await screen.findByRole('list', { name: 'Service budgets' })
    const text = await within(rows).findByText(span)
    expect(text).toHaveAttribute('title', expect.stringContaining(explanation))
    expect(text).toHaveClass('border-dotted')
    expect(text.parentElement).toHaveTextContent(`${span}. ${explanation} Older requests aren't counted. · at risk`)
    expect(document.body).not.toHaveTextContent(/shortest history|Budgets are measured|Measured over the last/i)
  })

  it('reads a row\'s budget over its whole window as before, with no line under the services', async () => {
    setup({ slos: [slo({ budget_covered_from: null })], eb: ebInsights({ service_budgets: [budget({ covered_from: null })] }) })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const rows = await screen.findByRole('list', { name: 'Service budgets' })
    expect(await within(rows).findByText('of 30 d')).toBeInTheDocument()
    expect(rows.parentElement).not.toHaveTextContent(/measured over/i)
  })

  it('says hold, and records the freeze the agent asked for, with Undo', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    const calls = setup({ eb: ebInsights({ service_budgets: [budget({ zone: 'red', min_budget_remaining: 8.2 })] }), approvals: [FREEZE] })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    expect(verdict).toHaveTextContent('Hold deploys to checkout')
    expect(verdict).toHaveTextContent('After Not now, it asks again in 6 h if the budget is still low.')
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
    await user.click(await within(verdict).findByRole('button', { name: 'Record freeze' }))
    await act(() => vi.advanceTimersByTimeAsync(UNDO_MS))
    expect(calls.resolve).toHaveBeenCalledWith('ap-1', true, undefined, { keepalive: true })
  })

  // A wait said roughly rounds; only spans of data round down (formatDataSpan)
  it('says when it asks again after Not now, rounded: 1.6 h is 2 h', async () => {
    setup({
      agents: [AGENTS[0]!, agent({ id: 'error-budget-agent', name: 'Error Budget Agent', config: { loop_interval_seconds: 30, policy: 'require-approval', enabled: true, params: { freeze_reask_hours: 1.6 } } })],
      eb: ebInsights({ service_budgets: [budget({ zone: 'red', min_budget_remaining: 8.2 })] }),
      approvals: [FREEZE],
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    await waitFor(() => expect(verdict).toHaveTextContent('After Not now, it asks again in 2 h if the budget is still low.'))
  })

  it("explains Record freeze to an operator when the request takes an admin, and sends nothing", async () => {
    const calls = setup({ eb: ebInsights({ service_budgets: [budget({ zone: 'red', min_budget_remaining: 8.2 })] }), approvals: [{ ...FREEZE, approver_role: 'admin' }] })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    await userEvent.click(await within(verdict).findByRole('button', { name: 'Record freeze' }))
    expect(await screen.findByText(/Only an admin can change this/)).toBeInTheDocument()
    expect(calls.resolve).not.toHaveBeenCalled()
  })

  it('lifts a recorded freeze, at the lift threshold from its params', async () => {
    const calls = setup({
      agents: [AGENTS[0]!, agent({ id: 'error-budget-agent', name: 'Error Budget Agent', config: { loop_interval_seconds: 30, policy: 'require-approval', enabled: true, params: { zone_orange_threshold: 0.2 } } })],
      eb: ebInsights({ service_budgets: [budget({ zone: 'orange', is_frozen: true, min_budget_remaining: 18 })] }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    expect(verdict).toHaveTextContent('Hold deploys to checkout')
    expect(verdict).toHaveTextContent('It lifts by itself once the budget is back above 25%.')
    expect(screen.getByText(/^It lifts by itself once the budget is back above 25%\. You can lift it sooner\.$/)).toBeInTheDocument()
    await userEvent.click(within(verdict).getByRole('button', { name: 'Lift freeze' }))
    await waitFor(() => expect(calls.unfreeze).toHaveBeenCalledWith('checkout'))
  })

  it("takes the answer's words from the API, the ones Ask Agent gives, and only its tone from the zone", async () => {
    setup({ eb: ebInsights({ service_budgets: [budget({ zone: 'green', headline: 'Deploy checkout with care' })] }) })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const heading = within(await answer()).getByRole('heading', { level: 2 })
    expect(heading).toHaveTextContent(/^Deploy checkout with care$/)
    expect(heading.className).toContain('text-ok-text')
  })

  it('gives no advice while budgets warm up', async () => {
    setup({ eb: ebInsights({ service_budgets: [], warming_up_services: ['checkout'] }) })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    expect(verdict).toHaveTextContent('Budgets warming up')
    expect(verdict).not.toHaveTextContent('Safe to deploy')
  })

  it('says when it could not load the budgets', async () => {
    const calls = setup()
    calls.eb.mockRejectedValue(new Error('down'))
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    expect(await screen.findByText("Couldn't load the budgets.")).toBeInTheDocument()
  })
})

describe('Error Budget agent page: the verdict, exactly', () => {
  it('never offers to approve an override as "Record freeze"', async () => {
    setup({ eb: ebInsights({ service_budgets: [budget({ zone: 'red', is_frozen: true, min_budget_remaining: 6 })] }), approvals: [OVERRIDE] })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    await waitFor(() => expect(within(verdict).getByRole('button', { name: 'Lift freeze' })).toBeInTheDocument())
    expect(within(verdict).queryByRole('button', { name: 'Record freeze' })).not.toBeInTheDocument()
  })

  it('refreshes the answer after a freeze decision', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true, now: Date.now() + 86_400_000 })
    const calls = setup({ eb: ebInsights({ service_budgets: [budget({ zone: 'red', min_budget_remaining: 8 })] }), approvals: [FREEZE] })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const before = calls.eb.mock.calls.length
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
    await user.click(await within(await answer()).findByRole('button', { name: 'Not now' }))
    await act(() => vi.advanceTimersByTimeAsync(UNDO_MS + 100))
    expect(calls.resolve).toHaveBeenCalledWith('ap-1', false, undefined, { keepalive: true })
    await waitFor(() => expect(calls.eb.mock.calls.length).toBeGreaterThan(before))
  })

  it('says a held freeze stays until someone lifts it', async () => {
    setup({ eb: ebInsights({ service_budgets: [budget({ is_frozen: true, zone: 'red', min_budget_remaining: 5, freeze_lifts_by_itself: false })] }) })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    await waitFor(() => expect(verdict).toHaveTextContent('This one stays until someone lifts it.'))
    expect(verdict).not.toHaveTextContent('It lifts by itself')
  })

  it('says a freeze a person started stays, on a healthy budget too', async () => {
    const calls = setup({ eb: ebInsights({ service_budgets: [budget({ is_frozen: true, zone: 'green', min_budget_remaining: 90, freeze_lifts_by_itself: false })] }) })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    await waitFor(() => expect(verdict).toHaveTextContent('This one stays until someone lifts it.'))
    expect(verdict).toHaveTextContent('Hold deploys to checkout')
    expect(verdict).not.toHaveTextContent('Safe to deploy')
    await userEvent.click(within(verdict).getByRole('button', { name: 'Lift freeze' }))
    await waitFor(() => expect(calls.unfreeze).toHaveBeenCalledWith('checkout'))
  })

  it('offers Lift freeze for a frozen service with no budget left', async () => {
    const calls = setup({
      slos: [],
      eb: ebInsights({
        service_budgets: [],
        active_freezes: [{ service: 'payments', reason: 'budget spent', started_at: NOW, started_by: 'alice', lifts_by_itself: false, has_budget: false }],
      }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const rows = await screen.findByRole('list', { name: 'Service budgets' })
    expect(rows).toHaveTextContent('payments')
    expect(rows).toHaveTextContent('Frozen')
    expect(rows).toHaveTextContent('by alice. This one stays until someone lifts it.')
    expect(screen.queryByText('No freezes recorded.')).not.toBeInTheDocument()
    expect(screen.getByText(/^It lifts by itself once the budget is back above/)).toHaveTextContent(HELD_EXPLAINED)
    await userEvent.click(within(rows).getByRole('button', { name: 'Lift freeze' }))
    await waitFor(() => expect(calls.unfreeze).toHaveBeenCalledWith('payments'))
  })

  it("says the agent asks before lifting its own freeze when what its SLOs count changed since it froze", async () => {
    setup({
      eb: ebInsights({
        service_budgets: [budget({ is_frozen: true, zone: 'green', min_budget_remaining: 100, freeze_lifts_by_itself: false })],
        active_freezes: [
          {
            service: 'checkout', reason: 'budget spent', started_at: NOW, started_by: 'error-budget-agent',
            lifts_by_itself: false, asks_before_lifting: true, has_budget: true,
          },
        ],
      }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    await waitFor(() =>
      expect(verdict).toHaveTextContent('The agent asks in Decisions before lifting this one: what its SLOs count has changed since it froze.'),
    )
    expect(verdict).not.toHaveTextContent('This one stays until someone lifts it.')
    expect(screen.getByText(/^It lifts by itself once the budget is back above/)).toHaveTextContent(ASKS_EXPLAINED)
  })

  it("keeps the words for a freeze the agent can't lift beside one it asks about", async () => {
    setup({
      eb: ebInsights({
        service_budgets: [budget({ is_frozen: true, zone: 'green', min_budget_remaining: 90, freeze_lifts_by_itself: false })],
        active_freezes: [
          { service: 'checkout', reason: 'release train', started_at: NOW, started_by: 'alice', lifts_by_itself: false, asks_before_lifting: false, has_budget: true },
          { service: 'payments', reason: 'budget spent', started_at: NOW, started_by: 'error-budget-agent', lifts_by_itself: false, asks_before_lifting: true, has_budget: false },
        ],
      }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    await waitFor(() => expect(verdict).toHaveTextContent('This one stays until someone lifts it.'))
    expect(verdict).not.toHaveTextContent('The agent asks in Decisions')
    expect(screen.getByText(/^It lifts by itself once the budget is back above/)).toHaveTextContent(ASKS_EXPLAINED)
  })

  it('says a latency budget in the same terms as availability', async () => {
    setup({
      slos: [slo({ slo_type: 'latency', target: 725, statement: '99% of requests under 725 ms', burn_rate: 2, budget_exhaustion_hours: 16, budget_remaining: 0.5 })],
      eb: ebInsights({ service_budgets: [budget({ zone: 'yellow', min_budget_remaining: 50 })] }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    expect(verdict).toHaveTextContent('runs out in about 16 h at this burn')
    expect(verdict).not.toHaveTextContent('p99')
  })

  it('says a burn over 1 with no alert firing only runs out if it lasts', async () => {
    setup({ slos: [slo({ burn_rate: 8, budget_exhaustion_hours: null })] })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    expect(verdict).toHaveTextContent('only runs out if this burn lasts')
    expect(verdict).not.toHaveTextContent("won't run out this window")
  })

  it('says why there is no answer when no budget can set a zone yet, with no percentage', async () => {
    setup({ eb: ebInsights({ service_budgets: [] }) })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    expect(verdict).toHaveTextContent('No budget can set a zone yet: too few slow or failed requests, or under 24 h of history.')
    expect(verdict).not.toHaveTextContent('%')
  })

  it('still lists a low-traffic SLO, which no zone reads', async () => {
    setup({
      slos: [slo({ service_name: 'quiet', operation_name: 'GET /q', statement: '99% of requests under 1 ms', budget_low_traffic: true, budget_status: 'at_risk', budget_status_reason: 'low_traffic', budget_remaining: 0 })],
      eb: ebInsights({ service_budgets: [] }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const rows = await screen.findByRole('list', { name: 'Service budgets' })
    expect(rows).toHaveTextContent('quiet · GET /q')
    expect(rows).toHaveTextContent('99% of requests under 1 ms')
    expect(screen.queryByText(/No service has a budget yet/)).not.toBeInTheDocument()
  })

  it('says a budget burning at 1× or under will not run out, and only a quiet hour is not burning', async () => {
    setup({ slos: [slo({ burn_rate: 0.5, budget_exhaustion_hours: null })] })
    const { unmount } = renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    expect(await answer()).toHaveTextContent("won't run out this window")
    unmount()
    setup({ slos: [slo({ burn_rate: null, budget_exhaustion_hours: null })] })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    expect(await answer()).toHaveTextContent("isn't burning")
  })

  it('keeps the run-out of a job between its runs, not that it isn\'t burning', async () => {
    setup({ slos: [slo({ burn_rate: null, budget_exhaustion_hours: 23 })] })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    expect(verdict).toHaveTextContent(/runs out in about .* at this burn/)
    expect(verdict).not.toHaveTextContent("isn't burning")
  })

  it('says a spent budget is spent, not that it runs out in a minute', async () => {
    setup({
      slos: [slo({ budget_remaining: 0, budget_status: 'breached', budget_status_reason: 'budget_spent', budget_exhaustion_hours: 0 })],
      eb: ebInsights({ service_budgets: [budget({ zone: 'red', min_budget_remaining: 0 })] }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    expect(verdict).toHaveTextContent('budget spent')
    expect(verdict).not.toHaveTextContent('runs out')
  })

  it("leaves a warming SLO out of a service's budget", async () => {
    setup({
      slos: [slo({}), slo({ id: 'slo-w', operation_name: 'POST /payments', budget_status: 'warming_up', budget_warming_up: true, budget_remaining: 0.2 })],
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    expect(verdict).toHaveTextContent('76.1% of budget left')
    const rows = await screen.findByRole('list', { name: 'Service budgets' })
    expect(rows).toHaveTextContent('budget from POST /checkout')
  })

  it('names the worst of several services, and counts only those with advice', async () => {
    setup({
      eb: ebInsights({
        service_budgets: [budget({}), budget({ service: 'storefront', zone: 'orange', min_budget_remaining: 18 })],
        warming_up_services: ['accounts'],
      }),
      slos: [slo({}), slo({ id: 'slo-s', service_name: 'storefront', operation_name: 'GET /products', budget_remaining: 0.18, budget_status: 'at_risk' })],
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    expect(verdict).toHaveTextContent('Deploy fixes only to storefront')
    expect(verdict).toHaveTextContent('1 other service safe')
    expect(verdict).toHaveTextContent('1 warming up, no advice yet')
  })

  it('says all services are safe without counting the warming ones', async () => {
    setup({
      eb: ebInsights({ service_budgets: [budget({}), budget({ service: 'storefront' })], warming_up_services: ['accounts'] }),
      slos: [slo({}), slo({ id: 'slo-s', service_name: 'storefront', operation_name: 'GET /products' })],
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    expect(await answer()).toHaveTextContent('Safe to deploy all 2 services')
  })

  it('names the tightest service when all are safe, not the first by name', async () => {
    setup({
      eb: ebInsights({
        service_budgets: [
          budget({ service: 'accounts', min_budget_remaining: 90 }),
          budget({ service: 'checkout', min_budget_remaining: 40 }),
          budget({ service: 'storefront', min_budget_remaining: 70 }),
        ],
      }),
      slos: [
        slo({ id: 'slo-a', service_name: 'accounts', budget_remaining: 0.9 }),
        slo({ id: 'slo-c', service_name: 'checkout', budget_remaining: 0.4 }),
        slo({ id: 'slo-s', service_name: 'storefront', budget_remaining: 0.7 }),
      ],
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    expect(verdict).toHaveTextContent('Safe to deploy all 3 services')
    expect(verdict).toHaveTextContent('tightest is checkout: 40.0% of budget left')
  })

  it('answers for the service with the least left when several share the worst zone', async () => {
    setup({
      eb: ebInsights({
        service_budgets: [
          budget({ service: 'accounts', zone: 'orange', min_budget_remaining: 20 }),
          budget({ service: 'storefront', zone: 'orange', min_budget_remaining: 12 }),
        ],
      }),
      slos: [
        slo({ id: 'slo-a', service_name: 'accounts', budget_remaining: 0.2 }),
        slo({ id: 'slo-s', service_name: 'storefront', budget_remaining: 0.12 }),
      ],
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    expect(await answer()).toHaveTextContent('Deploy fixes only to storefront')
  })

  it('says it could not load, rather than showing empty budgets, when the SLOs fail', async () => {
    const calls = setup()
    calls.slos.mockRejectedValue(new Error('down'))
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    expect(await screen.findByText("Couldn't load the budgets.")).toBeInTheDocument()
  })

  it('says it could not load the services with no budget', async () => {
    const calls = setup()
    calls.services.mockRejectedValue(new Error('down'))
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    expect(await screen.findByText("Couldn't load which services have no budget yet.")).toBeInTheDocument()
  })

  it('reads its thresholds from params given as numeric strings, with the sustained-checks rule', async () => {
    setup({
      agents: [AGENTS[0]!, agent({ id: 'error-budget-agent', name: 'Error Budget Agent', config: { loop_interval_seconds: 30, policy: 'require-approval', enabled: true, params: { zone_orange_threshold: '0.15', freeze_sustained_cycles: '3' } } })],
    })
    renderAt('/agents/error-budget-agent?tab=settings', <ErrorBudgetAgentDetail />)
    expect(await screen.findByText(/Under 15% for 3 checks in a row it asks you to record a freeze/)).toBeInTheDocument()
    expect(screen.getByText(/back above 20%/)).toBeInTheDocument()
    // A budget warming up still holds deploys in two cases, and its definition says so
    expect(
      screen.getByText(
        'Under 24 hours of data. The agent shows budgets but sets no zone and sends no warnings yet. It still says to hold deploys while a critical burn alert fires or the budget is spent.',
      ),
    ).toBeInTheDocument()
  })
})

// A budget still warming up with a critical burn alert firing holds its service's deploys (the API's warming_up_holds)
describe('Error Budget agent page: a service a warming budget holds', () => {
  const FORTY_MINUTES_AGO = () => new Date(Date.now() - 40 * 60_000).toISOString()
  const hold = (service: string, left: number, slo_id = `w-${service}`): WarmingUpHold => ({
    service,
    slo_id,
    headline: `Hold deploys to ${service}`,
    min_budget_remaining: left,
  })
  const warming = (service: string, left: number) =>
    slo({
      id: `w-${service}`,
      service_name: service,
      operation_name: 'POST /orders',
      budget_status: 'warming_up',
      budget_warming_up: true,
      budget_warming_up_until: new Date(Date.now() + 23 * 3_600_000).toISOString(),
      budget_remaining: left,
      budget_status_reason: left <= 0 ? 'budget_spent' : undefined,
      budget_exhaustion_hours: left <= 0 ? 0 : 0.2,
      budget_covered_from: FORTY_MINUTES_AGO(),
      burn_rate: 158,
    })

  it('says to hold, with the budget and that it is spent, in place of "Budgets warming up"', async () => {
    setup({
      slos: [warming('checkout', 0)],
      eb: ebInsights({ service_budgets: [], warming_up_services: ['checkout'], warming_up_holds: [hold('checkout', 0)] }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    const heading = within(verdict).getByRole('heading', { level: 2 })
    await waitFor(() => expect(heading).toHaveTextContent(/^Hold deploys to checkout$/))
    expect(heading.className).toContain('text-bad-text')
    expect(verdict).toHaveTextContent('0% of budget left (measured over 40 minutes of 30 days)')
    expect(verdict).toHaveTextContent('budget spent')
    expect(verdict).toHaveTextContent('Burn is 158× over the last hour on checkout · POST /orders, its tightest SLO.')
    expect(verdict).not.toHaveTextContent(/Budgets warming up|warming up, no advice yet|runs out/)
    // No freeze, no zone: nothing to record or lift
    expect(within(verdict).queryByRole('button', { name: /freeze/i })).not.toBeInTheDocument()
  })

  it('says to hold a frozen service with no row, where it said "Budgets warming up"', async () => {
    setup({
      slos: [warming('checkout', 0)],
      eb: ebInsights({
        service_budgets: [],
        warming_up_services: ['checkout'],
        warming_up_holds: [hold('checkout', 0)],
        active_freezes: [{ service: 'checkout', reason: 'release train', started_at: NOW, started_by: 'alice', lifts_by_itself: false, has_budget: false }],
      }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    await waitFor(() => expect(verdict).toHaveTextContent('Hold deploys to checkout'))
    expect(verdict).not.toHaveTextContent('Budgets warming up')
  })

  it.each(['green', 'yellow', 'orange'] as const)(
    "holds over the %s zone an older SLO sets, and doesn't call the holding SLO tightest when it isn't",
    async zone => {
      setup({
        slos: [slo({ budget_remaining: 0.3, budget_status: 'at_risk' }), warming('checkout', 0.4)],
        eb: ebInsights({
          service_budgets: [budget({ zone, min_budget_remaining: 30, headline: 'Hold deploys to checkout' })],
          warming_up_holds: [hold('checkout', 40)],
        }),
      })
      renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
      const verdict = await answer()
      const heading = within(verdict).getByRole('heading', { level: 2 })
      await waitFor(() => expect(heading).toHaveTextContent(/^Hold deploys to checkout$/))
      expect(heading.className).toContain('text-bad-text')
      expect(verdict).toHaveTextContent('40.0% of budget left (measured over 40 minutes of 30 days)')
      expect(verdict).not.toHaveTextContent(/tightest SLO|budget spent|runs out/)
    },
  )

  it('never calls a held service safe, even when its row is green', async () => {
    setup({
      slos: [slo({}), warming('checkout', 0.4), warming('payments', 0)],
      eb: ebInsights({
        service_budgets: [budget({ headline: 'Hold deploys to checkout' })],
        warming_up_services: ['payments'],
        warming_up_holds: [hold('checkout', 40), hold('payments', 0)],
      }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    await waitFor(() => expect(verdict).toHaveTextContent('Hold deploys to payments'))
    expect(verdict).toHaveTextContent('1 other service listed below')
    expect(verdict).not.toHaveTextContent(/other service safe|warming up, no advice yet/)
  })

  it('counts a safe service beside a held one with no row', async () => {
    setup({
      slos: [slo({ service_name: 'storefront', operation_name: 'GET /products' }), warming('checkout', 0)],
      eb: ebInsights({
        service_budgets: [budget({ service: 'storefront' })],
        warming_up_services: ['checkout', 'ledger'],
        warming_up_holds: [hold('checkout', 0)],
      }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    const verdict = await answer()
    await waitFor(() => expect(verdict).toHaveTextContent('Hold deploys to checkout'))
    expect(verdict).toHaveTextContent('1 other service safe')
    // ledger warms up with nothing wrong: it alone has no advice yet
    expect(verdict).toHaveTextContent('1 warming up, no advice yet')
  })

  // The list under the answer goes worst first as the answer does: a held service as red, by its holding budget
  const rowNames = async () =>
    within(await screen.findByRole('list', { name: 'Service budgets' }))
      .getAllByRole('listitem')
      .map(li => li.querySelector(':scope > div > div')?.textContent)

  it('lists a held service with no row first, above a safe one', async () => {
    setup({
      slos: [slo({ service_name: 'accounts', operation_name: 'GET /me' }), warming('checkout', 0.6)],
      eb: ebInsights({
        service_budgets: [budget({ service: 'accounts' })],
        warming_up_services: ['checkout'],
        warming_up_holds: [hold('checkout', 60)],
      }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    await waitFor(async () => expect(await rowNames()).toEqual(['checkout · POST /orders', 'accounts']))
  })

  it('lists the budget that holds a service with a row, under that row, first', async () => {
    setup({
      slos: [
        slo({ service_name: 'accounts', operation_name: 'GET /me' }),
        slo({ id: 'slo-orders', service_name: 'orders', operation_name: 'GET /orders/{id}' }),
        warming('orders', 0),
      ],
      eb: ebInsights({
        service_budgets: [budget({ service: 'accounts', min_budget_remaining: 50 }), budget({ service: 'orders', headline: 'Hold deploys to orders' })],
        warming_up_holds: [hold('orders', 0)],
      }),
    })
    renderAt('/agents/error-budget-agent', <ErrorBudgetAgentDetail />)
    await waitFor(async () => expect(await rowNames()).toEqual(['orders', 'orders · POST /orders', 'accounts']))
  })
})

describe('an agent without its own page', () => {
  it('uses the same shell, with whether it works and what waits', async () => {
    setup()
    renderAt('/agents/plain-agent', <AgentDetail />)
    expect(await screen.findByRole('heading', { level: 1, name: 'Plain Agent' })).toBeInTheDocument()
    expect(screen.getByText('Does one thing')).toBeInTheDocument()
    const verdict = await answer()
    expect(verdict).toHaveTextContent('Is it working?')
    expect(verdict).toHaveTextContent('Running')
    expect(within(verdict).getByRole('link', { name: 'See what it changed' })).toHaveAttribute('href', '/agents/plain-agent?tab=activity')
  })
})
