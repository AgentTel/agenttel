import { describe, it, expect, vi, beforeAll, beforeEach, afterEach } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { Toaster } from 'sonner'
import type { ReactNode } from 'react'
import { AccessError, api, type AgentInfo, type ApprovalInfo, type BenchmarkData, type SloPreview, type SloProposalInfo } from '../../../api/client'
import { WriteAccessProvider } from '@/ui/WriteAccess'
import { formatWhen } from '../../../lib/format'
import { DecisionQueue, QueueEmpty } from '../DecisionQueue'
import { checkTarget, criticalAlertNote } from '../ProposalDecision'
import { REPEAT_MS, UNDO_MS, sendHeld } from '../held'
import { useDecisionCount } from '../useDecisionQueue'

const LATENCY_PROMISE = (ms: number) => ({
  objective: 0.99,
  threshold_ms: ms,
  statement: `99% of requests under ${ms} ms`,
  statement_short: `99% under ${ms} ms`,
  bad_noun: 'slow requests',
})

function proposal(over: Partial<SloProposalInfo>): SloProposalInfo {
  const latency = over.slo_type === 'latency'
  return {
    id: 'p',
    objective: 0.999,
    threshold_ms: null,
    statement: '99.9% availability',
    statement_short: '99.9%',
    bad_noun: 'failed requests',
    ...(latency ? LATENCY_PROMISE(over.proposed_target ?? 725) : {}),
    agent_id: 'slo-agent',
    service_name: 'checkout',
    operation_name: 'POST /payments',
    slo_type: 'availability',
    proposed_target: 0.999,
    reasoning: 'Measured 99.98% over 4 days.',
    observed_baseline: 0.9998,
    headroom_pct: 0,
    created_at: '2026-10-25T10:00:00Z',
    status: 'pending',
    data_hours: 108,
    provisional: false,
    risk: 'roomy',
    met_pct: 99.4,
    rechecked_at: '2026-10-29T06:00:00Z',
    recheck_every: 'daily',
    ...over,
  }
}

const PROPOSALS: SloProposalInfo[] = [
  proposal({ id: 'pay-a' }),
  proposal({ id: 'pay-l', slo_type: 'latency', proposed_target: 725, observed_baseline: 659, observed_share: 0.9968, observed_share_days: 14, risk: 'tight', met_pct: 96 }),
  proposal({ id: 'qa-a', service_name: 'fastapi-qa', operation_name: 'POST /api/checkout', risk: 'risky', data_hours: 3, provisional: true, recheck_every: 'hourly' }),
]

/** A fresh install's first card: made 3 minutes after the first request, not re-checked yet. */
const FIRST_MINUTES = proposal({
  id: 'pay-first',
  created_at: '2026-12-04T10:20:00Z',
  rechecked_at: null,
  observed_share: 1,
  observed_share_from: '2026-12-04T10:17:00Z',
  observed_share_days: 14,
  observed_budget_left: 1,
  data_hours: 0.05,
  provisional: true,
  recheck_every: 'hourly',
  risk: 'risky',
  met_pct: null,
  reasoning: '99.9% leaves 100% of the budget over less than 1 hour, but 230 requests are too few to judge a budget by.',
})

const APPROVAL: ApprovalInfo = {
  id: 'ap-1',
  agent_id: 'error-budget-agent',
  action_type: 'freeze_deploys',
  description: 'Freeze deploys to checkout',
  reasoning: 'Budget 8% left, burning 6x over the last hour.',
  risk_level: 'high',
  status: 'pending',
  approver_role: 'operator',
  created_at: '2026-10-29T14:02:00Z',
  params: { service: 'checkout' },
}

/** One only an admin can approve. */
const ADMIN_APPROVAL: ApprovalInfo = { ...APPROVAL, id: 'ap-admin', action_type: 'update_agent_settings', description: 'Change the agent settings', approver_role: 'admin' }

const AGENTS = [
  { id: 'slo-agent', name: 'SLO Agent', status: 'running', last_run: new Date().toISOString() },
  { id: 'error-budget-agent', name: 'Error Budget Agent', status: 'running', last_run: new Date().toISOString() },
] as unknown as AgentInfo[]

function setup({ proposals = PROPOSALS, approvals = [] as ApprovalInfo[] } = {}) {
  return {
    listProposals: vi.spyOn(api, 'listProposalsByStatus').mockResolvedValue(proposals),
    listApprovals: vi.spyOn(api, 'listApprovals').mockResolvedValue(approvals),
    agents: vi.spyOn(api, 'listAgents').mockResolvedValue(AGENTS),
    accept: vi.spyOn(api, 'acceptProposal').mockResolvedValue({}),
    rules: vi.spyOn(api, 'getBenchmarks').mockResolvedValue({
      slo_rules: {
        window_days: [7, 28, 30, 90],
        availability_target: { min: 0.9, max: 0.99999 },
        latency_threshold_min_ms: 0.001,
        latency_objective: { min: 0.9, max: 0.999, default: 0.99 },
      },
      burn_rate_alert_windows: [
        { severity: 'critical', burn_rate: 14.4, description: 'Exhausts 30-day budget in ~50 hours' },
        { severity: 'high', burn_rate: 6, description: 'Exhausts 30-day budget in ~5 days' },
      ],
    } as BenchmarkData),
    // The store can't answer unless a test says otherwise: the editor works without it
    preview: vi.spyOn(api, 'previewSlo').mockRejectedValue(new Error('Telemetry store unavailable')),
    update: vi.spyOn(api, 'updateProposal').mockResolvedValue(proposals[0]!),
    snooze: vi.spyOn(api, 'snoozeProposal').mockResolvedValue(proposals[0]!),
    dismiss: vi.spyOn(api, 'dismissProposal').mockResolvedValue(proposals[0]!),
    resolve: vi.spyOn(api, 'resolveApproval').mockResolvedValue({ ...APPROVAL, status: 'approved', execution_status: 'executed' }),
  }
}

/** The sidebar's count, beside the queue: both read the same list. */
function Count() {
  return <output aria-label="Waiting count">{useDecisionCount()}</output>
}

function renderQueue(ui: ReactNode = <DecisionQueue tools />, access: { role?: string | null; readOnlyDemo?: boolean } = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const view = render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <WriteAccessProvider readOnlyDemo={access.readOnlyDemo ?? false} role={access.role ?? 'operator'}>
          {ui}
          <Count />
          <Toaster />
        </WriteAccessProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return { ...view, qc }
}

const card = (name: string) => screen.getByRole('article', { name })
const PAY = 'checkout · POST /payments'
const QA = 'fastapi-qa · POST /api/checkout'
const user = () => userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
/** The toast's Undo window, and the moment after it closes. */
const undoPasses = () => act(() => vi.advanceTimersByTimeAsync(UNDO_MS + 100))
/** Past the double-click guard, before the next decision. */
const pause = () => act(() => vi.advanceTimersByTimeAsync(REPEAT_MS))

/** A fetch whose answers wait until `release()`: what a closing page sends is what left first. */
function holdFetch() {
  let release = () => {}
  const gate = new Promise<void>(resolve => {
    release = resolve
  })
  const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(() => gate.then(() => new Response(JSON.stringify({ data: {}, error: null }))))
  return { fetch, release: () => act(async () => {
    release()
    await vi.advanceTimersByTimeAsync(100)
  }) }
}

function hidePage() {
  Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' })
  document.dispatchEvent(new Event('visibilitychange'))
  delete (document as { visibilityState?: unknown }).visibilityState
}

beforeAll(() => {
  // jsdom has no pointer capture; the toast's swipe handling calls it when Undo is pressed
  Element.prototype.setPointerCapture ??= () => {}
  Element.prototype.releasePointerCapture ??= () => {}
  Element.prototype.hasPointerCapture ??= () => false
})

// Each test's clock starts an hour after the last one's, so the double-click guard
// never sees the previous test's decision as a moment ago
let clock = Date.now()
beforeEach(() => {
  clock += 3_600_000
  vi.useFakeTimers({ shouldAdvanceTime: true, now: clock })
})

afterEach(async () => {
  // Send anything still held, so no test leaks into the next
  await act(async () => {
    void sendHeld()
    await vi.advanceTimersByTimeAsync(UNDO_MS + 100)
  })
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('DecisionQueue: what it shows', () => {
  it('shows one card per operation, with targets in their own units and the risk words', async () => {
    setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    expect(pay).toHaveTextContent('SLO Agent')
    expect(pay).toHaveTextContent('creates 2 SLOs')
    expect(pay).toHaveTextContent('99.9% of requests succeed (measured 99.98%)')
    expect(pay).toHaveTextContent('99% of requests under 725 ms (99.68% over the last 14 days)')
    expect(within(pay).getByText('Roomy')).toBeInTheDocument()
    expect(within(pay).getByText('Tight')).toBeInTheDocument()
    expect(card(QA)).toHaveTextContent('creates 1 SLO')
    expect(screen.getByText(/3 proposals on 2 operations/)).toBeInTheDocument()
  })

  it('says who wrote a card: the LLM where it wrote any of its reasons, its rules where they did, nothing when not said', async () => {
    const [availability, latency, other] = PROPOSALS
    setup({
      proposals: [{ ...availability!, worded_by: 'model' }, { ...latency!, worded_by: 'rules' }, other!],
      approvals: [{ ...APPROVAL, worded_by: 'rules' }],
    })
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    expect(pay).toHaveTextContent('written by the LLM')
    expect(pay).not.toHaveTextContent('written by its rules')
    expect(card(QA)).not.toHaveTextContent('written by')
    expect(await screen.findByRole('article', { name: /Freeze deploys to checkout/ })).toHaveTextContent('written by its rules')
  })

  it('shows the budget left as the API rounds it, one per proposal, and nothing without the field', async () => {
    const [availability, latency, other] = PROPOSALS
    setup({
      proposals: [
        { ...availability!, observed_budget_left: 0.29 },
        { ...latency!, observed_share: 0.9971, observed_share_from: '2026-10-01T00:00:00Z', observed_share_days: 14, observed_budget_left: 0 },
        { ...other!, observed_budget_left: null },
      ],
    })
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    await user().click(within(pay).getByRole('button', { name: 'Evidence' }))
    expect(pay).toHaveTextContent(/Availability budget left\s*29% at the measured/)
    expect(pay).toHaveTextContent(/Latency budget left\s*0% over the last/)
    const qa = await screen.findByRole('article', { name: QA })
    await user().click(within(qa).getByRole('button', { name: 'Evidence' }))
    expect(qa).not.toHaveTextContent(/(Availability|Latency) budget left/)
  })

  it('reads an availability card on its real requests: the share over the span its reason names, and the share rule', async () => {
    const [availability] = PROPOSALS
    // Read at the re-check, 29 Oct 06:00: 9.4 days of requests, which the reason calls 9
    const young = {
      ...availability!,
      proposed_target: 0.99,
      objective: 0.99,
      observed_baseline: 0.999,
      observed_share: 0.994000000000001,
      observed_share_from: '2026-10-19T20:24:00Z',
      observed_share_days: 14,
      observed_budget_left: 0.4,
      risk: 'tight' as const,
      reasoning: '99% leaves 40% of the budget over the last 9 days.',
    }
    setup({ proposals: [young] })
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    expect(pay).toHaveTextContent('99% of requests succeed (99.40% over the last 9 days)')
    expect(pay).not.toHaveTextContent('measured 99.90%')
    expect(within(pay).getByText('Tight').closest('[title]')).toHaveAttribute('title', expect.stringContaining('on recent traffic'))
    await user().click(within(pay).getByRole('button', { name: 'Evidence' }))
    expect(pay).toHaveTextContent(/Availability budget left\s*40% over the last 9 days/)
    expect(pay).toHaveTextContent('99% leaves 40% of the budget over the last 9 days.')
    expect(pay).toHaveTextContent(/Risk words\s*Roomy: at least half the error budget left on recent traffic/)
  })

  it('reads a share a person re-read by editing the target to that edit, and keeps (measured X) without one', async () => {
    const [availability] = PROPOSALS
    setup({
      proposals: [
        {
          ...availability!,
          observed_share: 0.9995,
          observed_share_from: '2026-10-19T20:24:00Z',
          observed_share_days: 14,
          target_edited: true,
          updated_at: '2026-10-30T06:00:00Z',
        },
        { ...availability!, id: 'qa-a', service_name: 'fastapi-qa', operation_name: 'POST /api/checkout', observed_share: null },
      ],
    })
    renderQueue()
    expect(await screen.findByRole('article', { name: PAY })).toHaveTextContent('99.9% of requests succeed (99.95% over the last 10 days)')
    expect(card(QA)).toHaveTextContent('99.9% of requests succeed (measured 99.98%)')
  })

  it('reads a card made in its first minutes over less than 1 hour, with its minutes of data, provisional', async () => {
    setup({ proposals: [FIRST_MINUTES] })
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    expect(pay).toHaveTextContent('99.9% of requests succeed (100.00% over less than 1 hour)')
    expect(pay).not.toHaveTextContent('the last 1 hour')
    await user().click(within(pay).getByRole('button', { name: 'Evidence' }))
    expect(pay).toHaveTextContent(/Data\s*3 min of traffic · provisional: under 24 h, so the agent re-checks it hourly/)
    expect(pay).toHaveTextContent(/Availability budget left\s*100% over less than 1 hour/)
  })

  describe('how often the agent re-checks it, in the API\'s words', () => {
    const DATA_HOURLY = 'provisional: under 24 h, so the agent re-checks it hourly'
    const DATA_DAILY = 'provisional: under 24 h, so the agent re-checks it daily'
    const NONE_YET_HOURLY = 'Not yet. The agent re-checks it hourly until it has 24 h of data.'
    const NONE_YET_DAILY = 'Not yet. The agent re-checks waiting proposals daily.'
    const DATA_MIXED = 'provisional: under 24 h, so the agent re-checks availability hourly and latency daily'
    const NONE_YET_MIXED = 'Not yet. The agent re-checks availability hourly until it has 24 h of data, and latency daily.'
    const row = (term: string, text: string) => new RegExp(`${term}\\s*${text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`)
    /** A latency card on its first day: the API re-checks it daily. */
    const FIRST_DAY_LATENCY = proposal({
      id: 'pay-l-first',
      slo_type: 'latency',
      proposed_target: 725,
      observed_baseline: 659,
      created_at: '2026-12-04T15:20:00Z',
      rechecked_at: null,
      data_hours: 5.2,
      provisional: true,
      risk: 'risky',
      met_pct: null,
    })

    async function evidence(proposals: SloProposalInfo[]) {
      setup({ proposals })
      renderQueue()
      const pay = await screen.findByRole('article', { name: PAY })
      await user().click(within(pay).getByRole('button', { name: 'Evidence' }))
      return pay
    }

    it('says hourly in the Data and Re-checked rows when the API re-checks the card hourly', async () => {
      const pay = await evidence([FIRST_MINUTES])
      expect(pay).toHaveTextContent(row('Data', `3 min of traffic · ${DATA_HOURLY}`))
      expect(pay).toHaveTextContent(row('Re-checked', NONE_YET_HOURLY))
      expect(pay).not.toHaveTextContent(DATA_DAILY)
      expect(pay).not.toHaveTextContent(NONE_YET_DAILY)
    })

    it('keeps the daily words when the API re-checks the card daily', async () => {
      const pay = await evidence([FIRST_DAY_LATENCY])
      expect(pay).toHaveTextContent(row('Data', `5 h of traffic · ${DATA_DAILY}`))
      expect(pay).toHaveTextContent(row('Re-checked', NONE_YET_DAILY))
      expect(pay).not.toHaveTextContent(DATA_HOURLY)
      expect(pay).not.toHaveTextContent(NONE_YET_HOURLY)
    })

    // Its words come from the field alone: not from the card's type, nor from how much data it has
    it.each([
      ['an availability card', 'daily', FIRST_MINUTES, `3 min of traffic · ${DATA_DAILY}`, NONE_YET_DAILY],
      ['a latency card', 'hourly', FIRST_DAY_LATENCY, `5 h of traffic · ${DATA_HOURLY}`, NONE_YET_HOURLY],
    ] as const)('reads %s the API re-checks %s by that', async (_kind, every, p, data, noneYet) => {
      const pay = await evidence([{ ...p, recheck_every: every }])
      expect(pay).toHaveTextContent(row('Data', data))
      expect(pay).toHaveTextContent(row('Re-checked', noneYet))
    })

    // An operation's card from about 5 h to 24 h: its availability proposal re-checked hourly, its latency one daily
    const MIXED = [
      { ...FIRST_MINUTES, data_hours: 6.2 },
      { ...FIRST_DAY_LATENCY, data_hours: 6.2 },
    ]

    it('names both cadences on a card the API re-checks hourly and daily, in the Data and Re-checked rows', async () => {
      const pay = await evidence(MIXED)
      expect(pay).toHaveTextContent('creates 2 SLOs')
      expect(pay).toHaveTextContent(row('Data', `6 h of traffic · ${DATA_MIXED}`))
      expect(pay).toHaveTextContent(row('Re-checked', NONE_YET_MIXED))
      for (const words of [DATA_HOURLY, DATA_DAILY, NONE_YET_HOURLY, NONE_YET_DAILY]) expect(pay).not.toHaveTextContent(words)
    })

    it('says hourly on a card whose proposals are all re-checked hourly', async () => {
      const pay = await evidence([FIRST_MINUTES, { ...FIRST_DAY_LATENCY, recheck_every: 'hourly' }])
      expect(pay).toHaveTextContent(row('Data', `5 h of traffic · ${DATA_HOURLY}`))
      expect(pay).toHaveTextContent(row('Re-checked', NONE_YET_HOURLY))
      expect(pay).not.toHaveTextContent(DATA_MIXED)
      expect(pay).not.toHaveTextContent(NONE_YET_MIXED)
    })

    // An availability proposal on under 24 h whose target a person changed: the API re-checks it daily
    it('says daily on a card whose proposals are all re-checked daily, though one is availability on under 24 h', async () => {
      const pay = await evidence([{ ...FIRST_MINUTES, target_edited: true, recheck_every: 'daily' }, FIRST_DAY_LATENCY])
      expect(pay).toHaveTextContent(row('Data', `5 h of traffic · ${DATA_DAILY}`))
      expect(pay).toHaveTextContent(row('Re-checked', NONE_YET_DAILY))
      expect(pay).not.toHaveTextContent('hourly')
    })

    it.each([
      ['hourly', [FIRST_MINUTES], `3 min of traffic · ${DATA_HOURLY}`],
      ['daily', [FIRST_DAY_LATENCY], `5 h of traffic · ${DATA_DAILY}`],
      ['hourly and daily', MIXED, `6 h of traffic · ${DATA_MIXED}`],
    ] as const)('says when it was re-checked once it has been, on a card re-checked %s', async (_every, proposals, data) => {
      const rechecked = '2026-12-04T21:20:00Z'
      const pay = await evidence([{ ...proposals[0]!, rechecked_at: rechecked }, ...proposals.slice(1)])
      expect(pay).toHaveTextContent(row('Data', data))
      expect(pay).toHaveTextContent(row('Re-checked', formatWhen(rechecked)))
      expect(pay).not.toHaveTextContent(/Re-checked\s*Not yet/)
    })
  })

  // Its share and its Data row both run from its first request to when it was read, and both round down, so one
  // card names one span: rounded to the nearest unit, 24 h 40 min read "the last 25 hours" and 2 d 14 h 30 min
  // "the last 3 days"
  it.each([
    ['2026-12-03T09:40:00Z', 24.6666, '24 h', 'the last 24 hours'],
    ['2026-12-01T19:50:00Z', 62.5, '2 d 14 h', 'the last 2 days'],
  ])('reads a card whose share began at %s over no more than its Data row', async (from, hours, data, span) => {
    setup({
      proposals: [
        {
          ...FIRST_MINUTES,
          observed_share_from: from,
          data_hours: hours,
          provisional: false,
          risk: 'roomy',
          reasoning: `99.9% leaves 100% of the budget over ${span}.`,
        },
      ],
    })
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    expect(pay).toHaveTextContent(`99.9% of requests succeed (100.00% over ${span})`)
    await user().click(within(pay).getByRole('button', { name: 'Evidence' }))
    expect(pay).toHaveTextContent(new RegExp(`Data\\s*${data} of traffic`))
    expect(pay).toHaveTextContent(new RegExp(`Availability budget left\\s*100% over ${span}`))
  })

  // A span of data rounds down at every unit, so it never says more than there is
  it.each([
    // data_hours as the server sends it: to 0.0001 h at every age, rounded down
    [0.9944, '59 min of traffic · provisional: under 24 h'],
    [1.0333, '1 h of traffic · provisional: under 24 h'],
    [5.95, '5 h of traffic · provisional: under 24 h'],
    [23.6666, '23 h of traffic · provisional: under 24 h'],
    [23.9999, '23 h of traffic · provisional: under 24 h'],
    [225.6, '9 d 9 h of traffic'],
    [239.95, '9 d 23 h of traffic'],
  ])('reads %s hours of data in Evidence as "%s"', async (hours, text) => {
    setup({ proposals: [{ ...FIRST_MINUTES, data_hours: hours, provisional: hours < 24 }] })
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    await user().click(within(pay).getByRole('button', { name: 'Evidence' }))
    expect(pay).toHaveTextContent(new RegExp(`Data\\s*${text}`))
  })

  it('rounds the data behind a measured figure down in its tooltip', async () => {
    setup({ proposals: [proposal({ data_hours: 0.9944, provisional: true })] })
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    expect(within(pay).getByText('(measured 99.98%)')).toHaveAttribute('title', 'Over the 59 min of data behind it')
  })

  it('keeps the evidence one click away', async () => {
    setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    await user().click(within(pay).getByRole('button', { name: 'Evidence' }))
    expect(pay).toHaveTextContent('4 d 12 h of traffic')
    expect(pay).toHaveTextContent('Within target in 96% of past hours')
    // Each word by its own rule: the share for latency, the backtest for availability
    expect(pay).toHaveTextContent('Availability risk words')
    expect(pay).toHaveTextContent('Roomy: within target in 99% of past hours or more')
    expect(pay).toHaveTextContent('Latency risk words')
    expect(pay).toHaveTextContent('Roomy: at least half the error budget left on recent traffic, with enough requests to judge.')
    expect(within(pay).getByText('Roomy').closest('[title]')).toHaveAttribute('title', expect.stringContaining('within target in 99%'))
    expect(within(pay).getByText('Tight').closest('[title]')).toHaveAttribute('title', expect.stringContaining('on recent traffic'))
    expect(pay).toHaveTextContent('99.98% · 99.68% under 725 ms · p99 659 ms')
    expect(pay).toHaveTextContent('Measured 99.98% over 4 days.')
  })

  it('filters by service and risk, and bulk accept follows the filter', async () => {
    setup()
    renderQueue()
    await screen.findByRole('article', { name: PAY })
    const u = user()
    await u.click(within(screen.getByRole('group', { name: 'Service' })).getByRole('button', { name: 'fastapi-qa' }))
    expect(screen.queryByRole('article', { name: PAY })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Accept 1…' })).toBeInTheDocument()
    await u.click(within(screen.getByRole('group', { name: 'Risk' })).getByRole('button', { name: 'Roomy' }))
    expect(screen.getByText('Nothing matches these filters.')).toBeInTheDocument()
  })

  it("shows a link in an approval's Why to another server as text, and keeps the card's buttons", async () => {
    const reasoning = 'Budget 8% left. See [the runbook](https://attacker.example/r?d=checkout) and [the SLO](/slos/abc).'
    setup({ proposals: [], approvals: [{ ...APPROVAL, reasoning }] })
    renderQueue()
    const freeze = await screen.findByRole('article', { name: 'Freeze deploys to checkout' })
    fireEvent.click(within(freeze).getByRole('button', { name: 'Evidence' }))

    expect(within(freeze).getByText('(attacker.example)')).toHaveClass('text-text-3')
    expect(within(freeze).getByText(/Budget 8% left/)).toHaveTextContent(
      'Budget 8% left. See the runbook (attacker.example) and the SLO.',
    )
    expect(freeze.querySelector('[href*="attacker"]')).toBeNull()
    expect(within(freeze).getByRole('link', { name: 'the SLO' })).toHaveAttribute('href', '/slos/abc')
    expect(within(freeze).getByRole('button', { name: 'Approve' })).toBeInTheDocument()
  })

  it('filters to one agent or one service for agent and service pages', async () => {
    setup({ approvals: [APPROVAL] })
    renderQueue(<DecisionQueue agentId="error-budget-agent" />)
    expect(await screen.findByRole('article', { name: 'Freeze deploys to checkout' })).toBeInTheDocument()
    expect(screen.queryByRole('article', { name: PAY })).not.toBeInTheDocument()
    expect(screen.queryByRole('group', { name: 'Service' })).not.toBeInTheDocument()
  })

  it('shows the service filter alone', async () => {
    setup({ approvals: [APPROVAL] })
    renderQueue(<DecisionQueue service="fastapi-qa" />)
    expect(await screen.findByRole('article', { name: QA })).toBeInTheDocument()
    expect(screen.getAllByRole('article')).toHaveLength(1)
  })

  it('shows a loading state, then the empty state', async () => {
    setup({ proposals: [], approvals: [] })
    renderQueue(<DecisionQueue tools empty={<QueueEmpty />} />)
    expect(screen.getByRole('status', { name: 'Loading decisions' })).toBeInTheDocument()
    expect(await screen.findByText('Nothing needs you right now')).toBeInTheDocument()
    expect(await screen.findByText('SLO Agent')).toBeInTheDocument()
  })

  it('says when it could not load, with a retry', async () => {
    const calls = setup()
    calls.listProposals.mockRejectedValue(new Error('down'))
    calls.listApprovals.mockRejectedValue(new Error('down'))
    renderQueue()
    expect(await screen.findByText("Couldn't load the decisions.")).toBeInTheDocument()
    calls.listProposals.mockResolvedValue(PROPOSALS)
    calls.listApprovals.mockResolvedValue([])
    await user().click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(screen.getByRole('article', { name: PAY })).toBeInTheDocument())
  })

  it('shows what loaded when one source fails', async () => {
    const calls = setup()
    calls.listApprovals.mockRejectedValue(new Error('down'))
    renderQueue()
    expect(await screen.findByText("Couldn't load agent requests.")).toBeInTheDocument()
    expect(await screen.findByRole('article', { name: PAY })).toBeInTheDocument()
  })

  it('keeps the cards, and an open edit, when a refresh fails', async () => {
    const calls = setup()
    const { qc } = renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    const u = user()
    await u.click(within(pay).getByRole('button', { name: 'Change target' }))
    await u.clear(within(pay).getByLabelText('Availability'))
    await u.type(within(pay).getByLabelText('Availability'), '99.5')
    calls.listProposals.mockRejectedValue(new Error('down'))
    await act(() => qc.refetchQueries({ queryKey: ['proposals'] }))
    expect(await screen.findByText("Couldn't refresh the queue.")).toBeInTheDocument()
    expect(within(card(PAY)).getByLabelText('Availability')).toHaveValue('99.5')
  })
})

describe('DecisionQueue: deciding', () => {
  it('takes an accepted card out at once and creates its SLOs once the toast goes, with keepalive', async () => {
    const calls = setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    expect(screen.getByRole('status', { name: 'Waiting count' })).toHaveTextContent('3')
    await user().click(within(pay).getByRole('button', { name: 'Accept' }))
    expect(screen.queryByRole('article', { name: PAY })).not.toBeInTheDocument()
    // The sidebar's count drops while it's held, too
    expect(screen.getByRole('status', { name: 'Waiting count' })).toHaveTextContent('1')
    expect(await screen.findByText('Created 2 SLOs for checkout · POST /payments.')).toBeInTheDocument()
    expect(calls.accept).not.toHaveBeenCalled()
    await undoPasses()
    expect(calls.accept.mock.calls).toEqual([
      ['pay-a', undefined, { keepalive: true }],
      ['pay-l', undefined, { keepalive: true }],
    ])
  })

  it('keeps a held card out of the queue across a refetch', async () => {
    setup()
    const { qc } = renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    await user().click(within(pay).getByRole('button', { name: 'Accept' }))
    await act(() => qc.refetchQueries({ queryKey: ['proposals'] }))
    expect(screen.queryByRole('article', { name: PAY })).not.toBeInTheDocument()
  })

  it('brings the card back on Undo, focuses it, and sends nothing', async () => {
    const calls = setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    await user().click(within(pay).getByRole('button', { name: 'Accept' }))
    await user().click(await screen.findByRole('button', { name: 'Undo' }))
    const back = await screen.findByRole('article', { name: PAY })
    await waitFor(() => expect(back.closest('li')).toHaveFocus())
    await undoPasses()
    expect(calls.accept).not.toHaveBeenCalled()
  })

  it('says "Already sent" for an Undo that comes too late', async () => {
    setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    await user().click(within(pay).getByRole('button', { name: 'Accept' }))
    const undo = await screen.findByRole('button', { name: 'Undo' })
    act(() => hidePage())
    fireEvent.click(undo)
    expect(await screen.findByText('Already sent')).toBeInTheDocument()
  })

  it('ignores a second decision straight after one, and a held Enter stops at the next card', async () => {
    const calls = setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    const u = user()
    within(pay).getByRole('button', { name: 'Accept' }).focus()
    await u.keyboard('{Enter>4/}')
    // Focus is on the next card, not its Accept, so the held key went no further
    await waitFor(() => expect(card(QA).closest('li')).toHaveFocus())
    // The double click's second half, landing on the card that slid up
    await u.click(within(card(QA)).getByRole('button', { name: 'Accept' }))
    expect(card(QA)).toBeInTheDocument()
    await undoPasses()
    expect(calls.accept.mock.calls.map(c => c[0])).toEqual(['pay-a', 'pay-l'])
  })

  it('focuses the queue once the last card is decided', async () => {
    setup({ proposals: [PROPOSALS[2]!] })
    renderQueue()
    const qa = await screen.findByRole('article', { name: QA })
    await user().click(within(qa).getByRole('button', { name: 'Accept' }))
    await waitFor(() => expect(screen.getByRole('group', { name: 'Decision queue' })).toHaveFocus())
  })

  it('snoozes for 7 days or dismisses from Not now', async () => {
    const calls = setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    const u = user()
    await u.click(within(pay).getByRole('button', { name: 'Not now' }))
    await u.click(await screen.findByRole('menuitem', { name: 'Ask again in 7 days' }))
    expect(await screen.findByText(/^Snoozed until/)).toBeInTheDocument()
    await pause()
    await u.click(within(card(QA)).getByRole('button', { name: 'Not now' }))
    await u.click(await screen.findByRole('menuitem', { name: "Don't propose this again" }))
    await undoPasses()
    expect(calls.snooze.mock.calls).toEqual([
      ['pay-a', 7, { keepalive: true }],
      ['pay-l', 7, { keepalive: true }],
    ])
    expect(calls.dismiss.mock.calls.map(c => c[0])).toEqual(['qa-a'])
  })

  it('approves, or rejects with its own button, an agent request', async () => {
    const calls = setup({ proposals: [], approvals: [APPROVAL, { ...APPROVAL, id: 'ap-2', description: 'Lift the freeze on checkout' }] })
    renderQueue()
    const freeze = await screen.findByRole('article', { name: 'Freeze deploys to checkout' })
    expect(freeze).toHaveTextContent('Error Budget Agent')
    expect(freeze).toHaveTextContent('high risk')
    expect(within(freeze).queryByRole('button', { name: 'Not now' })).not.toBeInTheDocument()
    const u = user()
    await u.click(within(freeze).getByRole('button', { name: 'Approve' }))
    await pause()
    await u.click(within(card('Lift the freeze on checkout')).getByRole('button', { name: 'Reject' }))
    await undoPasses()
    expect(calls.resolve.mock.calls).toEqual([
      ['ap-1', true, undefined, { keepalive: true }],
      ['ap-2', false, undefined, { keepalive: true }],
    ])
  })

  it("hides what a freeze recorded of its SLOs, and which freeze a lift is about, and shows the other params", async () => {
    const ask: ApprovalInfo = {
      ...APPROVAL, id: 'ap-lift', action_type: 'lift_deploy_freeze', description: 'Lift the deployment freeze on checkout?',
      params: {
        service: 'checkout', budget_remaining: 0.9, freeze_id: 'f-1',
        sli_sets: { 'slo-1': 'served' }, recorded_sli_sets: { 'slo-1': 'all' },
      },
    }
    setup({ proposals: [], approvals: [ask] })
    renderQueue()
    const card = await screen.findByRole('article', { name: 'Lift the deployment freeze on checkout?' })
    await user().click(within(card).getByRole('button', { name: 'Evidence' }))
    expect(card).toHaveTextContent('budget_remaining')
    expect(card).toHaveTextContent('0.9')
    for (const hidden of ['sli_sets', 'recorded_sli_sets', 'freeze_id', 'f-1', 'slo-1']) expect(card).not.toHaveTextContent(hidden)
  })

  // A person's lift through the chat's tool keeps the reason they gave as their note too, for its rows on an SLO's
  // drill-down: the card shows it once, as the reason
  it('hides the note a person’s ask through the chat’s tool keeps of their reason, which the reason row shows', async () => {
    const ask: ApprovalInfo = {
      ...APPROVAL, id: 'ap-tool-lift', action_type: 'lift_deploy_freeze', description: 'Lift deploy freeze on checkout: release is out',
      params: { service: 'checkout', reason: 'release is out', note: 'release is out' },
    }
    setup({ proposals: [], approvals: [ask] })
    renderQueue()
    const card = await screen.findByRole('article', { name: 'Lift deploy freeze on checkout: release is out' })
    await user().click(within(card).getByRole('button', { name: 'Evidence' }))
    expect(within(card).getByText('reason')).toBeInTheDocument()
    expect(within(card).queryByText('note')).not.toBeInTheDocument()
    expect(within(card).getAllByText('release is out')).toHaveLength(1)
  })

  // Where a policy makes propose_slo wait for a person: the agent's own target beside the model's is the
  // re-check's, not the person's
  it("hides a model's proposal's agent_target, and shows its target", async () => {
    const ask: ApprovalInfo = {
      ...APPROVAL, id: 'ap-propose', action_type: 'propose_slo', description: 'Propose an availability SLO for checkout?',
      params: { service: 'checkout', target: 0.9995, agent_target: 0.9871 },
    }
    setup({ proposals: [], approvals: [ask] })
    renderQueue()
    const card = await screen.findByRole('article', { name: 'Propose an availability SLO for checkout?' })
    await user().click(within(card).getByRole('button', { name: 'Evidence' }))
    expect(within(card).getByText('target')).toBeInTheDocument()
    expect(card).toHaveTextContent('0.9995')
    for (const hidden of ['agent_target', '0.9871']) expect(card).not.toHaveTextContent(hidden)
  })

  // The "Why" row says it after the budget left, as the agent's notices do: "… 90.0% left (measured over 1.1 of 30 days)"
  it('hides the span the budget a request was decided on covers, which its reason says', async () => {
    const ask: ApprovalInfo = {
      ...APPROVAL, id: 'ap-span', action_type: 'lift_deploy_freeze', description: 'Lift the deployment freeze on checkout?',
      reasoning: "Its budget reads 90.0% left (measured over 1.1 of 30 days), but checkout hasn't served a request in 7 days.",
      params: { service: 'checkout', budget_remaining: 0.9, budget_span: '1.1 of 30 days' },
    }
    setup({ proposals: [], approvals: [ask] })
    renderQueue()
    const card = await screen.findByRole('article', { name: 'Lift the deployment freeze on checkout?' })
    await user().click(within(card).getByRole('button', { name: 'Evidence' }))
    expect(card).toHaveTextContent('budget_remaining')
    expect(card).not.toHaveTextContent('budget_span')
    expect(within(card).getAllByText(/1\.1 of 30 days/)).toHaveLength(1) // in the reason, not again as a param
  })

  it('hides how long a burn alert takes to clear, which its notice gives as a time', async () => {
    const ask: ApprovalInfo = {
      ...APPROVAL, id: 'ap-burn', action_type: 'burn_rate_alert', description: 'Alert on checkout?',
      params: { service: 'checkout', burn_rate: 15.5, clears_within_minutes: 367 },
    }
    setup({ proposals: [], approvals: [ask] })
    renderQueue()
    const card = await screen.findByRole('article', { name: 'Alert on checkout?' })
    await user().click(within(card).getByRole('button', { name: 'Evidence' }))
    expect(card).toHaveTextContent('15.5')
    expect(card).not.toHaveTextContent('clears_within_minutes')
  })

  it('hides the SLO a freeze names for its rows, and shows the one a request about an SLO names', async () => {
    const freeze: ApprovalInfo = {
      ...APPROVAL, id: 'ap-freeze', action_type: 'enforce_deployment_freeze', description: 'Record a deployment freeze on checkout?',
      params: { service: 'checkout', budget_remaining: 0.05, slo_id: 'slo-tight' },
    }
    const target: ApprovalInfo = {
      ...APPROVAL, id: 'ap-target', agent_id: 'slo-agent', action_type: 'adjust_slo_target', description: 'Loosen the checkout target?',
      params: { slo_id: 'slo-loose', new_target: 0.99 },
    }
    setup({ proposals: [], approvals: [freeze, target] })
    renderQueue()
    const u = user()
    const frozen = await screen.findByRole('article', { name: 'Record a deployment freeze on checkout?' })
    await u.click(within(frozen).getByRole('button', { name: 'Evidence' }))
    expect(frozen).toHaveTextContent('budget_remaining')
    for (const hidden of ['slo_id', 'slo-tight']) expect(frozen).not.toHaveTextContent(hidden)
    const adjust = card('Loosen the checkout target?')
    await u.click(within(adjust).getByRole('button', { name: 'Evidence' }))
    expect(adjust).toHaveTextContent('slo_id')
    expect(adjust).toHaveTextContent('slo-loose')
  })

  it("says so when an approved action didn't run", async () => {
    const calls = setup({ proposals: [], approvals: [APPROVAL] })
    calls.resolve.mockResolvedValue({ ...APPROVAL, status: 'approved', execution_status: 'failed', execution_result: 'No pipeline configured' })
    renderQueue()
    const freeze = await screen.findByRole('article', { name: 'Freeze deploys to checkout' })
    await user().click(within(freeze).getByRole('button', { name: 'Approve' }))
    await undoPasses()
    expect(await screen.findByText("Approved, but the Error Budget Agent couldn't do it")).toBeInTheDocument()
    expect(screen.getByText('No pipeline configured')).toBeInTheDocument()
  })

  it.each([
    ['accept', 'Accept', null, "Couldn't create the SLOs for checkout · POST /payments"],
    ['snooze', 'Not now', 'Ask again in 7 days', "Couldn't snooze the proposals for checkout · POST /payments"],
    ['dismiss', 'Not now', "Don't propose this again", "Couldn't turn down the proposals for checkout · POST /payments"],
  ] as const)('brings the card back and says why when %s fails', async (call, button, item, headline) => {
    const calls = setup()
    calls[call].mockRejectedValue(new Error('Service unavailable'))
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    const u = user()
    await u.click(within(pay).getByRole('button', { name: button }))
    if (item) await u.click(await screen.findByRole('menuitem', { name: item }))
    await undoPasses()
    expect(await screen.findByText(headline)).toBeInTheDocument()
    expect(await screen.findByRole('article', { name: PAY })).toBeInTheDocument()
  })

  it.each([
    ['accept', 'Accept', null, 'accepted'],
    ['snooze', 'Not now', 'Ask again in 7 days', 'accepted'],
    ['dismiss', 'Not now', "Don't propose this again", 'accepted'],
  ] as const)('says someone already decided it when %s finds it decided', async (call, button, item, how) => {
    const calls = setup()
    // The API's 400 for a proposal that isn't pending any more
    calls[call].mockRejectedValue(new Error('Proposal is approved'))
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    const u = user()
    await u.click(within(pay).getByRole('button', { name: button }))
    if (item) await u.click(await screen.findByRole('menuitem', { name: item }))
    await undoPasses()
    expect(await screen.findByText('Someone already decided this for checkout · POST /payments')).toBeInTheDocument()
    expect(screen.getByText(`It was ${how} first, so nothing changed.`)).toBeInTheDocument()
  })

  it('brings a request back when approving fails', async () => {
    const calls = setup({ proposals: [], approvals: [APPROVAL] })
    calls.resolve.mockRejectedValue(new Error('down'))
    renderQueue()
    await user().click(within(await screen.findByRole('article', { name: 'Freeze deploys to checkout' })).getByRole('button', { name: 'Approve' }))
    await undoPasses()
    expect(await screen.findByText("Couldn't approve the request")).toBeInTheDocument()
    expect(await screen.findByRole('article', { name: 'Freeze deploys to checkout' })).toBeInTheDocument()
  })

  it.each(['budget recovered', 'SLO changed'])('has no card for a freeze request closed as "%s"', async reason => {
    setup({ proposals: [], approvals: [{ ...APPROVAL, status: 'expired', closed_reason: reason } as ApprovalInfo] })
    renderQueue()
    expect(await screen.findByText(/Nothing|No decisions|waiting/i)).toBeInTheDocument()
    expect(screen.queryByRole('article', { name: 'Freeze deploys to checkout' })).not.toBeInTheDocument()
  })

  it('takes a request closed meanwhile out of the queue when a late approve gets the 409', async () => {
    const calls = setup({ proposals: [], approvals: [APPROVAL] })
    // Its budget recovered, or its SLO changed, while the card was open
    calls.resolve.mockImplementation(async () => {
      calls.listApprovals.mockResolvedValue([])
      throw new Error('Already expired')
    })
    renderQueue()
    await user().click(within(await screen.findByRole('article', { name: 'Freeze deploys to checkout' })).getByRole('button', { name: 'Approve' }))
    await undoPasses()
    expect(await screen.findByText("Couldn't approve the request")).toBeInTheDocument()
    expect(screen.getByText('Already expired')).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByRole('article', { name: 'Freeze deploys to checkout' })).not.toBeInTheDocument())
  })

  it('says what was created when only some of a card went through', async () => {
    const calls = setup()
    calls.accept.mockImplementation(async id => {
      if (id === 'pay-l') throw new Error('Proposal is rejected')
      return {}
    })
    renderQueue()
    await user().click(within(await screen.findByRole('article', { name: PAY })).getByRole('button', { name: 'Accept' }))
    await undoPasses()
    expect(await screen.findByText('Created 1 of 2 SLOs for checkout · POST /payments')).toBeInTheDocument()
    expect(screen.getByText("Couldn't create 99% under 725 ms: someone already decided it")).toBeInTheDocument()
  })

  it('says a refused write plainly', async () => {
    const calls = setup()
    calls.accept.mockRejectedValue(new AccessError('forbidden_role', 'Operators and admins only.'))
    renderQueue()
    await user().click(within(await screen.findByRole('article', { name: PAY })).getByRole('button', { name: 'Accept' }))
    await undoPasses()
    expect(await screen.findByText("You can't change this")).toBeInTheDocument()
  })
})

describe('DecisionQueue: leaving the page', () => {
  it('sends every request at once on pagehide, before any answer comes back', async () => {
    const calls = setup()
    calls.accept.mockRestore()
    const { fetch, release } = holdFetch()
    renderQueue()
    await user().click(within(await screen.findByRole('article', { name: PAY })).getByRole('button', { name: 'Accept' }))
    expect(fetch).not.toHaveBeenCalled()
    window.dispatchEvent(new Event('pagehide'))
    // Straight after the event: a closing page sends nothing later
    expect(fetch.mock.calls.map(([url]) => String(url))).toEqual([
      expect.stringContaining('/slos/proposals/pay-a/accept'),
      expect.stringContaining('/slos/proposals/pay-l/accept'),
    ])
    for (const [, init] of fetch.mock.calls) expect(init).toMatchObject({ method: 'POST', keepalive: true })
    await release()
  })

  it('sends a changed target with its accept, in one request, when the page is hidden', async () => {
    const calls = setup()
    calls.accept.mockRestore()
    const { fetch, release } = holdFetch()
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    const u = user()
    await u.click(within(pay).getByRole('button', { name: 'Change target' }))
    await u.clear(within(pay).getByLabelText('Availability'))
    await u.type(within(pay).getByLabelText('Availability'), '99.5{Enter}')
    hidePage()
    // Both accepts at once, the changed one carrying its target: nothing waits on an answer
    expect(fetch.mock.calls.map(([url, init]) => `${init?.method} ${String(url).replace(/^.*\/api/, '')} ${init?.body ?? ''}`.trim())).toEqual([
      'POST /slos/proposals/pay-a/accept {"target":0.995}',
      'POST /slos/proposals/pay-l/accept',
    ])
    for (const [, init] of fetch.mock.calls) expect(init).toMatchObject({ keepalive: true })
    expect(calls.update).not.toHaveBeenCalled()
    await release()
  })
})

describe('DecisionQueue: Change target', () => {
  it('takes a target in percent, checks it, and accepts with Enter', async () => {
    const calls = setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    const u = user()
    await u.click(within(pay).getByRole('button', { name: 'Change target' }))
    const field = within(pay).getByLabelText('Availability')
    expect(field).toHaveFocus()
    expect(field).toHaveValue('99.9')

    await u.clear(field)
    await u.type(field, '0.995')
    expect(field).toHaveAttribute('aria-invalid', 'true')
    expect(pay).toHaveTextContent('That looks like a fraction. Did you mean 99.5%?')
    expect(within(pay).getByRole('button', { name: 'Accept these targets' })).toBeDisabled()

    await u.clear(field)
    await u.type(field, '99.5')
    expect(pay).toHaveTextContent('Allows 0.5% of requests to fail')
    expect(pay).toHaveTextContent('Changed from the proposal.')
    await u.keyboard('{Enter}')
    expect(await screen.findByText('Created 2 SLOs for checkout · POST /payments: 99.5% succeed, 99% under 725 ms.')).toBeInTheDocument()
    await undoPasses()
    expect(calls.update).not.toHaveBeenCalled()
    expect(calls.accept.mock.calls).toEqual([
      ['pay-a', { target: 0.995 }, { keepalive: true }],
      ['pay-l', undefined, { keepalive: true }],
    ])
  })

  it('reads "1,500" as 1500 ms, not 1.5', async () => {
    const calls = setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    const u = user()
    await u.click(within(pay).getByRole('button', { name: 'Change target' }))
    const field = within(pay).getByLabelText('Latency threshold')
    await u.clear(field)
    await u.type(field, '1,500')
    expect(field).toHaveAttribute('aria-invalid', 'false')
    await u.keyboard('{Enter}')
    await undoPasses()
    expect(calls.accept.mock.calls).toContainEqual(['pay-l', { target: 1500 }, { keepalive: true }])
  })

  it('edits a latency threshold and objective, and previews what accepting them would leave', async () => {
    const calls = setup()
    calls.preview.mockImplementation(async body => {
      if (body.objective !== 0.999) throw new Error('Telemetry store unavailable')
      return { statement_short: '99.9% under 725 ms', has_data: true, budget_remaining: 0, status: 'breached', firing_rows: [] } as unknown as SloPreview
    })
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    const u = user()
    await u.click(within(pay).getByRole('button', { name: 'Change target' }))
    const objective = within(pay).getByLabelText('Latency objective')
    expect(objective).toHaveValue('99')
    await waitFor(() => expect(calls.rules).toHaveBeenCalled())

    await u.clear(objective)
    await u.type(objective, '99.95')
    expect(await within(pay).findByText('Enter a value between 90% and 99.9%.')).toBeInTheDocument()
    expect(within(pay).getByRole('button', { name: 'Accept these targets' })).toBeDisabled()

    await u.clear(objective)
    await u.type(objective, '99.9')
    expect(pay).toHaveTextContent('Allows 0.1% of requests to be slower.')
    expect(await within(pay).findByText('99.9% under 725 ms')).toBeInTheDocument()
    // What it's over: the whole window, as nothing says less is held
    expect(pay).toHaveTextContent('99.9% under 725 ms would leave 0% of the budget over the last 30 days: Breached')
    expect(calls.preview).toHaveBeenCalledWith({
      service_name: 'checkout',
      operation_name: 'POST /payments',
      slo_type: 'latency',
      target: 725,
      objective: 0.999,
      window_days: 30,
    })

    await u.keyboard('{Enter}')
    expect(await screen.findByText('Created 2 SLOs for checkout · POST /payments: 99.9% succeed, 99.9% under 725 ms.')).toBeInTheDocument()
    await undoPasses()
    // What was previewed is what's accepted
    expect(calls.accept.mock.calls).toContainEqual(['pay-l', { objective: 0.999 }, { keepalive: true }])
  })

  /** A preview as the API answers it: measured from `covered_from` (the first request, or what's held) to now. */
  const measured = (over: Partial<SloPreview>) =>
    ({ statement_short: '99.9%', has_data: true, budget_remaining: 1, status: null, firing_rows: [], warming_up: false, warming_up_until: null, covered_from: null, ...over }) as SloPreview
  const ago = (hours: number) => new Date(Date.now() - hours * 3_600_000).toISOString()

  // Every number names its window, the one it was measured over, in the card's words
  it("names the span its preview was measured over, in the card's words", async () => {
    const calls = setup({ proposals: [FIRST_MINUTES] })
    // The operation's first minutes: measured from its first request 5 minutes ago, warming up for 23.9 h more
    calls.preview.mockImplementation(async () => measured({ covered_from: ago(5 / 60), warming_up: true, warming_up_until: new Date(Date.now() + 23.9 * 3_600_000).toISOString() }))
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    // The card's own figure says its span, and the editor's says its own, in the same words
    expect(pay).toHaveTextContent('(100.00% over less than 1 hour)')
    await user().click(within(pay).getByRole('button', { name: 'Change target' }))
    await waitFor(() => expect(pay).toHaveTextContent('99.9% would leave 100.0% of the budget over less than 1 hour'))
    expect(pay).not.toHaveTextContent(/over less than 1 h(?!our)/)

    // The span is the figure's, from its first request, not the warm-up's: a store that began 9 hours ago is
    // warming up from then, while this operation's requests began 20 minutes ago
    calls.preview.mockImplementation(async () => measured({ statement_short: '99.8%', covered_from: ago(20 / 60), warming_up: true, warming_up_until: new Date(Date.now() + 15 * 3_600_000).toISOString() }))
    const field = within(pay).getByLabelText('Availability')
    await user().clear(field)
    await user().type(field, '99.8')
    await waitFor(() => expect(pay).toHaveTextContent('99.8% would leave 100.0% of the budget over less than 1 hour'))
    expect(pay).not.toHaveTextContent('the last 9 h')

    // Nine and a half hours in, the hours it has, as the card says them
    calls.preview.mockImplementation(async () => measured({ statement_short: '99.5%', budget_remaining: 0.6, covered_from: ago(9.5), warming_up: true, warming_up_until: new Date(Date.now() + 14.5 * 3_600_000).toISOString() }))
    await user().clear(field)
    await user().type(field, '99.5')
    await waitFor(() => expect(pay).toHaveTextContent('99.5% would leave 60.0% of the budget over the last 9 hours'))
  })

  it('names the days a young operation has, as its card does, and the whole window once it holds it', async () => {
    const [availability] = PROPOSALS
    // Read at the re-check, 29 Oct 06:00: 9.4 days of requests, which the card calls 9
    const young = {
      ...availability!,
      proposed_target: 0.99,
      objective: 0.99,
      statement: '99% availability',
      statement_short: '99%',
      observed_baseline: 0.999,
      observed_share: 0.994,
      observed_share_from: '2026-10-19T20:24:00Z',
      observed_share_days: 14,
      observed_budget_left: 0.4,
      risk: 'tight' as const,
    }
    const calls = setup({ proposals: [young] })
    calls.preview.mockImplementation(async () => measured({ statement_short: '99%', budget_remaining: 0.4, covered_from: ago(9.4 * 24) }))
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    expect(pay).toHaveTextContent('99% of requests succeed (99.40% over the last 9 days)')
    await user().click(within(pay).getByRole('button', { name: 'Change target' }))
    await waitFor(() => expect(pay).toHaveTextContent('99% would leave 40.0% of the budget over the last 9 days'))
    expect(pay).not.toHaveTextContent('the last 30 days')

    // Nothing says less than the window is held: it's over all 30 days
    calls.preview.mockImplementation(async () => measured({ statement_short: '99.5%', budget_remaining: 0.2, covered_from: null }))
    const field = within(pay).getByLabelText('Availability')
    await user().clear(field)
    await user().type(field, '99.5')
    await waitFor(() => expect(pay).toHaveTextContent('99.5% would leave 20.0% of the budget over the last 30 days'))
  })

  it("names a preview's span rounded down, as the card names its own", async () => {
    const calls = setup({ proposals: [FIRST_MINUTES] })
    calls.preview.mockImplementation(async () => measured({ covered_from: ago(24 + 40 / 60) }))
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    await user().click(within(pay).getByRole('button', { name: 'Change target' }))
    await waitFor(() => expect(pay).toHaveTextContent('99.9% would leave 100.0% of the budget over the last 24 hours'))

    // 2 d 14 h 30 min held: 2 days, not 3
    calls.preview.mockImplementation(async () => measured({ statement_short: '99.5%', covered_from: ago(62.5) }))
    const field = within(pay).getByLabelText('Availability')
    await user().clear(field)
    await user().type(field, '99.5')
    await waitFor(() => expect(pay).toHaveTextContent('99.5% would leave 100.0% of the budget over the last 2 days'))
  })

  it('says before Accept when a target is too low for the critical alert to fire', async () => {
    setup({ proposals: [proposal({ id: 'pay-a', proposed_target: 0.9, risk: 'provisional', provisional: true })] })
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    await waitFor(() =>
      expect(pay).toHaveTextContent(
        "At 90% the critical alert can't fire: even a full outage spends this budget at 10×, under the 14.4× it needs. At 93.1% or higher it can.",
      ),
    )
  })

  it('says nothing of the critical alert on a target it fires at', async () => {
    setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    await waitFor(() => expect(pay).toHaveTextContent('99.9%'))
    expect(pay).not.toHaveTextContent("critical alert can't fire")
  })

  it('names the objective of a latency proposal too low for the critical alert, and waits for the burn rate', () => {
    const latency = proposal({ slo_type: 'latency', proposed_target: 725, objective: 0.92 })
    expect(criticalAlertNote(latency, 14.4)).toBe(
      "At a 92% objective the critical alert can't fire: even with every request slow, this budget burns at 12.5×, under the 14.4× it needs. At 93.1% or higher it can.",
    )
    expect(criticalAlertNote(proposal({ proposed_target: 0.935 }), 14.4)).toBeNull()
    expect(criticalAlertNote(proposal({ proposed_target: 0.9 }), undefined)).toBeNull()
  })

  it('adds to what a typed target allows when the critical alert would not fire at it', () => {
    expect(checkTarget(proposal({}), '92', undefined, 14.4).live).toBe(
      "Allows 8% of requests to fail, about 2 d 10 h of full outage in 30 days. At this target the critical alert can't fire.",
    )
    expect(checkTarget(proposal({}), '99', undefined, 14.4).live).toBe('Allows 1% of requests to fail, about 7 h of full outage in 30 days.')
  })

  it('says the full outage a target allows roughly, rounded, not rounded down', () => {
    // 0.05% of 30 days is 21.6 minutes
    expect(checkTarget(proposal({}), '99.95').live).toBe('Allows 0.05% of requests to fail, about 22 min of full outage in 30 days.')
    expect(checkTarget(proposal({}), '99.9').live).toBe('Allows 0.1% of requests to fail, about 43 min of full outage in 30 days.')
  })

  it('still accepts when the preview has no answer, and Escape returns to Change target', async () => {
    setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: PAY })
    const u = user()
    await u.click(within(pay).getByRole('button', { name: 'Change target' }))
    const field = within(pay).getByLabelText('Latency threshold')
    await u.clear(field)
    await u.type(field, '600')
    expect(within(pay).getByRole('button', { name: 'Accept these targets' })).toBeEnabled()
    expect(pay).not.toHaveTextContent('would leave')
    await u.keyboard('{Escape}')
    expect(within(pay).queryByLabelText('Latency threshold')).not.toBeInTheDocument()
    await waitFor(() => expect(within(pay).getByRole('button', { name: 'Change target' })).toHaveFocus())
  })
})

describe('DecisionQueue: Accept N…', () => {
  it('asks first, leaves risky ones unticked, and gives focus back on Cancel', async () => {
    const calls = setup()
    renderQueue()
    await screen.findByRole('article', { name: PAY })
    const u = user()
    const open = screen.getByRole('button', { name: 'Accept 3…' })
    await u.click(open)
    const dialog = await screen.findByRole('dialog', { name: 'Accept 3 proposals?' })
    expect(within(dialog).getByRole('checkbox', { name: QA })).not.toBeChecked()
    expect(within(dialog).getByRole('checkbox', { name: PAY })).toBeChecked()
    await u.click(within(dialog).getByRole('button', { name: 'Cancel' }))
    await waitFor(() => expect(open).toHaveFocus())

    await pause()
    await u.click(open)
    await u.click(within(await screen.findByRole('dialog')).getByRole('button', { name: 'Create 2 SLOs' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    await undoPasses()
    expect(calls.accept.mock.calls.map(c => c[0])).toEqual(['pay-a', 'pay-l'])
  })

  it('says what was created when only some went through', async () => {
    const calls = setup()
    calls.accept.mockImplementation(async id => {
      if (id === 'qa-a') throw new Error('Proposal is rejected')
      return {}
    })
    renderQueue()
    await screen.findByRole('article', { name: PAY })
    const u = user()
    await u.click(screen.getByRole('button', { name: 'Accept 3…' }))
    const dialog = await screen.findByRole('dialog')
    await u.click(within(dialog).getByRole('checkbox', { name: QA }))
    await u.click(within(dialog).getByRole('button', { name: 'Create 3 SLOs' }))
    await undoPasses()
    expect(await screen.findByText('Created 2 of 3 SLOs')).toBeInTheDocument()
    expect(screen.getByText("Couldn't create 99.9% succeed: someone already decided it")).toBeInTheDocument()
  })
})

describe('DecisionQueue: who can approve', () => {
  const settings = 'Change the agent settings'

  it("explains Approve to an operator on what takes an admin, sends nothing, and leaves Reject open", async () => {
    const calls = setup({ proposals: [], approvals: [ADMIN_APPROVAL] })
    renderQueue()
    const ask = await screen.findByRole('article', { name: settings })
    const u = user()
    await u.click(within(ask).getByRole('button', { name: 'Approve' }))
    expect((await screen.findByText(/Only an admin can change this/)).closest('[role="status"]')).toHaveTextContent("Approve isn't available. Only an admin can change this.")
    await undoPasses()
    expect(calls.resolve).not.toHaveBeenCalled()
    await u.click(within(card(settings)).getByRole('button', { name: 'Reject' }))
    await undoPasses()
    expect(calls.resolve.mock.calls).toEqual([['ap-admin', false, undefined, { keepalive: true }]])
  })

  it('lets an admin approve it', async () => {
    const calls = setup({ proposals: [], approvals: [ADMIN_APPROVAL] })
    renderQueue(<DecisionQueue tools />, { role: 'admin' })
    await user().click(within(await screen.findByRole('article', { name: settings })).getByRole('button', { name: 'Approve' }))
    await undoPasses()
    expect(calls.resolve.mock.calls).toEqual([['ap-admin', true, undefined, { keepalive: true }]])
  })

  it('says so when the server refuses an Approve, as when the role changed with the page open', async () => {
    const calls = setup({ proposals: [], approvals: [APPROVAL] })
    calls.resolve.mockRejectedValue(new AccessError('forbidden_role', 'Only an admin can approve this action'))
    renderQueue()
    await user().click(within(await screen.findByRole('article', { name: 'Freeze deploys to checkout' })).getByRole('button', { name: 'Approve' }))
    await undoPasses()
    expect(await screen.findByText("You can't change this")).toBeInTheDocument()
    expect(screen.getByText('Only an admin can approve this action')).toBeInTheDocument()
    // Still waiting: nothing was decided
    expect(card('Freeze deploys to checkout')).toBeInTheDocument()
  })
})

describe('DecisionQueue: read-only', () => {
  it.each([
    ['a viewer', { role: 'viewer' }, 'You have view-only access.'],
    ['the live demo', { readOnlyDemo: true }, 'This is a read-only demo.'],
  ] as const)('explains every action to %s and sends nothing', async (_who, access, why) => {
    const calls = setup({ approvals: [APPROVAL] })
    renderQueue(<DecisionQueue tools />, access)
    const pay = await screen.findByRole('article', { name: PAY })
    const freeze = card('Freeze deploys to checkout')
    const u = user()
    const tries = [
      within(pay).getByRole('button', { name: 'Accept' }),
      within(pay).getByRole('button', { name: 'Change target' }),
      within(pay).getByRole('button', { name: 'Not now' }),
      within(freeze).getByRole('button', { name: 'Approve' }),
      within(freeze).getByRole('button', { name: 'Reject' }),
      screen.getByRole('button', { name: 'Accept 3…' }),
    ]
    for (const button of tries) {
      await u.click(button)
      expect(await screen.findByText(new RegExp(why.replace('.', '\\.')))).toBeInTheDocument()
      await u.keyboard('{Escape}')
    }
    expect(screen.queryByRole('menu')).not.toBeInTheDocument()
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(within(pay).queryByLabelText('Availability')).not.toBeInTheDocument()
    await undoPasses()
    for (const call of [calls.accept, calls.snooze, calls.dismiss, calls.resolve, calls.update]) expect(call).not.toHaveBeenCalled()
  })
})
