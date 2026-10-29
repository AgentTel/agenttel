import { describe, it, expect, vi, beforeAll, beforeEach, afterEach } from 'vitest'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { Toaster } from 'sonner'
import type { ReactNode } from 'react'
import { api, type AgentInfo, type ApprovalInfo, type SloProposalInfo } from '../../../api/client'
import { WriteAccessProvider } from '@/ui/WriteAccess'
import { DecisionQueue, QueueEmpty } from '../DecisionQueue'
import { UNDO_MS } from '../held'

function proposal(over: Partial<SloProposalInfo>): SloProposalInfo {
  return {
    id: 'p',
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
    ...over,
  }
}

const PROPOSALS: SloProposalInfo[] = [
  proposal({ id: 'pay-a' }),
  proposal({ id: 'pay-l', slo_type: 'latency', proposed_target: 725, observed_baseline: 659, risk: 'tight', met_pct: 96 }),
  proposal({ id: 'qa-a', service_name: 'fastapi-qa', operation_name: 'POST /api/checkout', risk: 'risky', data_hours: 3, provisional: true }),
]

const APPROVAL: ApprovalInfo = {
  id: 'ap-1',
  agent_id: 'error-budget-agent',
  action_type: 'freeze_deploys',
  description: 'Freeze deploys to checkout',
  reasoning: 'Budget 8% left, burning 6x over the last hour.',
  risk_level: 'high',
  status: 'pending',
  created_at: '2026-10-29T14:02:00Z',
  params: { service: 'checkout' },
}

const AGENTS = [
  { id: 'slo-agent', name: 'SLO Agent', status: 'running', last_run: new Date().toISOString() },
  { id: 'error-budget-agent', name: 'Error Budget Agent', status: 'running', last_run: new Date().toISOString() },
] as unknown as AgentInfo[]

function setup({ proposals = PROPOSALS, approvals = [] as ApprovalInfo[] } = {}) {
  const calls = {
    listProposals: vi.spyOn(api, 'listProposalsByStatus').mockResolvedValue(proposals),
    listApprovals: vi.spyOn(api, 'listApprovals').mockResolvedValue(approvals),
    agents: vi.spyOn(api, 'listAgents').mockResolvedValue(AGENTS),
    accept: vi.spyOn(api, 'acceptProposal').mockResolvedValue({}),
    update: vi.spyOn(api, 'updateProposal').mockResolvedValue(proposals[0]!),
    snooze: vi.spyOn(api, 'snoozeProposal').mockResolvedValue(proposals[0]!),
    dismiss: vi.spyOn(api, 'dismissProposal').mockResolvedValue(proposals[0]!),
    resolve: vi.spyOn(api, 'resolveApproval').mockResolvedValue({ ...APPROVAL, status: 'approved', execution_status: 'executed' }),
  }
  return calls
}

function renderQueue(ui: ReactNode = <DecisionQueue tools />, access: { role?: string | null; readOnlyDemo?: boolean } = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <WriteAccessProvider readOnlyDemo={access.readOnlyDemo ?? false} role={access.role ?? 'operator'}>
          {ui}
          <Toaster />
        </WriteAccessProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const card = (name: string) => screen.getByRole('article', { name })
const user = () => userEvent.setup({ advanceTimers: vi.advanceTimersByTime })

beforeAll(() => {
  // jsdom has no pointer capture; the toast's swipe handling calls it when Undo is pressed
  Element.prototype.setPointerCapture ??= () => {}
  Element.prototype.releasePointerCapture ??= () => {}
  Element.prototype.hasPointerCapture ??= () => false
})

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
})

afterEach(async () => {
  // Send anything still held, so no test leaks into the next
  await act(() => vi.advanceTimersByTimeAsync(UNDO_MS + 100))
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('DecisionQueue', () => {
  it('shows one card per operation, with targets in their own units and the risk words', async () => {
    setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: 'checkout · POST /payments' })
    expect(pay).toHaveTextContent('SLO Agent')
    expect(pay).toHaveTextContent('creates 2 SLOs')
    expect(pay).toHaveTextContent('99.9% of requests succeed (measured 99.98%)')
    expect(pay).toHaveTextContent('p99 under 725 ms (measured 659 ms)')
    expect(within(pay).getByText('Roomy')).toBeInTheDocument()
    expect(within(pay).getByText('Tight')).toBeInTheDocument()
    expect(card('fastapi-qa · POST /api/checkout')).toHaveTextContent('creates 1 SLO')
    expect(screen.getByText(/3 proposals on 2 operations/)).toBeInTheDocument()
  })

  it('keeps the evidence one click away', async () => {
    setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: 'checkout · POST /payments' })
    await user().click(within(pay).getByRole('button', { name: 'Evidence' }))
    expect(pay).toHaveTextContent('4 d 12 h of traffic')
    expect(pay).toHaveTextContent('Within 725 ms in 96% of past hours')
    expect(pay).toHaveTextContent('Measured 99.98% over 4 days.')
  })

  it('takes an accepted card out at once and creates its SLOs once Undo has passed', async () => {
    const calls = setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: 'checkout · POST /payments' })
    await user().click(within(pay).getByRole('button', { name: 'Accept' }))
    expect(screen.queryByRole('article', { name: 'checkout · POST /payments' })).not.toBeInTheDocument()
    expect(await screen.findByText('Created 2 SLOs for checkout · POST /payments.')).toBeInTheDocument()
    expect(calls.accept).not.toHaveBeenCalled()
    await act(() => vi.advanceTimersByTimeAsync(UNDO_MS))
    expect(calls.accept.mock.calls.map(c => c[0])).toEqual(['pay-a', 'pay-l'])
  })

  it('moves keyboard focus to the next card when one leaves', async () => {
    setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: 'checkout · POST /payments' })
    within(pay).getByRole('button', { name: 'Accept' }).focus()
    await user().keyboard('{Enter}')
    await waitFor(() => expect(within(card('fastapi-qa · POST /api/checkout')).getByRole('button', { name: 'Accept' })).toHaveFocus())
  })

  it('brings the card back on Undo and sends nothing', async () => {
    const calls = setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: 'checkout · POST /payments' })
    await user().click(within(pay).getByRole('button', { name: 'Accept' }))
    await user().click(await screen.findByRole('button', { name: 'Undo' }))
    expect(await screen.findByRole('article', { name: 'checkout · POST /payments' })).toBeInTheDocument()
    await act(() => vi.advanceTimersByTimeAsync(UNDO_MS * 2))
    expect(calls.accept).not.toHaveBeenCalled()
  })

  it('sends what is held at once, with keepalive, when the page is closed', async () => {
    const calls = setup()
    calls.accept.mockRestore()
    const fetch = vi.spyOn(globalThis, 'fetch').mockImplementation(async () => new Response(JSON.stringify({ data: {}, error: null })))
    renderQueue()
    const pay = await screen.findByRole('article', { name: 'checkout · POST /payments' })
    await user().click(within(pay).getByRole('button', { name: 'Accept' }))
    expect(fetch).not.toHaveBeenCalledWith(expect.stringContaining('/accept'), expect.anything())
    await act(async () => {
      window.dispatchEvent(new Event('pagehide'))
    })
    const sent = fetch.mock.calls.filter(([url]) => String(url).includes('/accept'))
    expect(sent.map(([url]) => String(url))).toEqual([
      expect.stringContaining('/slos/proposals/pay-a/accept'),
      expect.stringContaining('/slos/proposals/pay-l/accept'),
    ])
    for (const [, init] of sent) expect(init).toMatchObject({ method: 'POST', keepalive: true })
  })

  it('snoozes for 7 days or dismisses from Not now', async () => {
    const calls = setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: 'checkout · POST /payments' })
    await user().click(within(pay).getByRole('button', { name: 'Not now' }))
    await user().click(await screen.findByRole('menuitem', { name: 'Ask again in 7 days' }))
    expect(await screen.findByText(/^Snoozed until/)).toBeInTheDocument()

    const qa = card('fastapi-qa · POST /api/checkout')
    await user().click(within(qa).getByRole('button', { name: 'Not now' }))
    await user().click(await screen.findByRole('menuitem', { name: "Don't propose this again" }))
    await act(() => vi.advanceTimersByTimeAsync(UNDO_MS))
    expect(calls.snooze.mock.calls).toEqual([
      ['pay-a', 7, { keepalive: true }],
      ['pay-l', 7, { keepalive: true }],
    ])
    expect(calls.dismiss.mock.calls.map(c => c[0])).toEqual(['qa-a'])
  })

  it('changes a target in percent, checks it, and accepts with Enter', async () => {
    const calls = setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: 'checkout · POST /payments' })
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
    expect(await screen.findByText('Created 2 SLOs for checkout · POST /payments: 99.5% succeed, p99 under 725 ms.')).toBeInTheDocument()
    await act(() => vi.advanceTimersByTimeAsync(UNDO_MS))
    expect(calls.update.mock.calls).toEqual([['pay-a', 0.995, { keepalive: true }]])
    expect(calls.accept.mock.calls.map(c => c[0])).toEqual(['pay-a', 'pay-l'])
  })

  it('warns when a latency target is below what was measured, and Escape cancels', async () => {
    setup()
    renderQueue()
    const pay = await screen.findByRole('article', { name: 'checkout · POST /payments' })
    const u = user()
    await u.click(within(pay).getByRole('button', { name: 'Change target' }))
    const field = within(pay).getByLabelText('Latency, p99 under')
    await u.clear(field)
    await u.type(field, '600')
    expect(pay).toHaveTextContent("That's below the measured p99 (659 ms), so it would start out breached.")
    await u.keyboard('{Escape}')
    expect(within(pay).queryByLabelText('Latency, p99 under')).not.toBeInTheDocument()
    expect(within(pay).getByRole('button', { name: 'Accept' })).toBeInTheDocument()
  })

  it('asks before a bulk accept, leaving risky ones unticked', async () => {
    const calls = setup()
    renderQueue()
    await screen.findByRole('article', { name: 'checkout · POST /payments' })
    const u = user()
    await u.click(screen.getByRole('button', { name: 'Accept 3…' }))
    const dialog = await screen.findByRole('dialog', { name: 'Accept 3 proposals?' })
    expect(within(dialog).getByRole('checkbox', { name: 'fastapi-qa · POST /api/checkout' })).not.toBeChecked()
    expect(within(dialog).getByRole('checkbox', { name: 'checkout · POST /payments' })).toBeChecked()
    await u.click(within(dialog).getByRole('button', { name: 'Create 2 SLOs' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    await act(() => vi.advanceTimersByTimeAsync(UNDO_MS))
    expect(calls.accept.mock.calls.map(c => c[0])).toEqual(['pay-a', 'pay-l'])
  })

  it('filters by service and risk, and bulk accept follows the filter', async () => {
    setup()
    renderQueue()
    await screen.findByRole('article', { name: 'checkout · POST /payments' })
    const u = user()
    await u.click(within(screen.getByRole('group', { name: 'Service' })).getByRole('button', { name: 'fastapi-qa' }))
    expect(screen.queryByRole('article', { name: 'checkout · POST /payments' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Accept 1…' })).toBeInTheDocument()
    await u.click(within(screen.getByRole('group', { name: 'Risk' })).getByRole('button', { name: 'Roomy' }))
    expect(screen.getByText('Nothing matches these filters.')).toBeInTheDocument()
  })

  it('approves or rejects an agent request', async () => {
    const calls = setup({ proposals: [], approvals: [APPROVAL, { ...APPROVAL, id: 'ap-2', description: 'Lift the freeze on checkout' }] })
    renderQueue()
    const freeze = await screen.findByRole('article', { name: 'Freeze deploys to checkout' })
    expect(freeze).toHaveTextContent('Error Budget Agent')
    expect(freeze).toHaveTextContent('high risk')
    const u = user()
    await u.click(within(freeze).getByRole('button', { name: 'Approve' }))
    const lift = card('Lift the freeze on checkout')
    await u.click(within(lift).getByRole('button', { name: 'Not now' }))
    await u.click(await screen.findByRole('menuitem', { name: "Reject: don't do this" }))
    await act(() => vi.advanceTimersByTimeAsync(UNDO_MS))
    expect(calls.resolve.mock.calls).toEqual([
      ['ap-1', true, undefined, { keepalive: true }],
      ['ap-2', false, undefined, { keepalive: true }],
    ])
  })

  it("says so when an approved action didn't run", async () => {
    const calls = setup({ proposals: [], approvals: [APPROVAL] })
    calls.resolve.mockResolvedValue({ ...APPROVAL, status: 'approved', execution_status: 'failed', execution_result: 'No pipeline configured' })
    renderQueue()
    const freeze = await screen.findByRole('article', { name: 'Freeze deploys to checkout' })
    await user().click(within(freeze).getByRole('button', { name: 'Approve' }))
    await act(() => vi.advanceTimersByTimeAsync(UNDO_MS))
    expect(await screen.findByText("Approved, but the Error Budget Agent couldn't do it")).toBeInTheDocument()
    expect(screen.getByText('No pipeline configured')).toBeInTheDocument()
  })

  it('brings a card back and says why when sending fails', async () => {
    const calls = setup()
    calls.accept.mockRejectedValue(new Error('Proposal is approved'))
    renderQueue()
    const pay = await screen.findByRole('article', { name: 'checkout · POST /payments' })
    await user().click(within(pay).getByRole('button', { name: 'Accept' }))
    await act(() => vi.advanceTimersByTimeAsync(UNDO_MS))
    expect(await screen.findByText("Couldn't create the SLOs for checkout · POST /payments")).toBeInTheDocument()
    expect(await screen.findByRole('article', { name: 'checkout · POST /payments' })).toBeInTheDocument()
  })

  it('explains instead of acting for a viewer, and sends nothing', async () => {
    const calls = setup()
    renderQueue(<DecisionQueue tools />, { role: 'viewer' })
    const pay = await screen.findByRole('article', { name: 'checkout · POST /payments' })
    await user().click(within(pay).getByRole('button', { name: 'Accept' }))
    expect(await screen.findByRole('status')).toHaveTextContent("Accept isn't available. You have view-only access.")
    expect(screen.getByRole('article', { name: 'checkout · POST /payments' })).toBeInTheDocument()
    await act(() => vi.advanceTimersByTimeAsync(UNDO_MS))
    expect(calls.accept).not.toHaveBeenCalled()
  })

  it('filters to one agent or one service for agent and service pages', async () => {
    setup({ approvals: [APPROVAL] })
    renderQueue(<DecisionQueue agentId="error-budget-agent" />)
    expect(await screen.findByRole('article', { name: 'Freeze deploys to checkout' })).toBeInTheDocument()
    expect(screen.queryByRole('article', { name: 'checkout · POST /payments' })).not.toBeInTheDocument()
    expect(screen.queryByRole('group', { name: 'Service' })).not.toBeInTheDocument()
  })

  it('shows the service filter alone', async () => {
    setup({ approvals: [APPROVAL] })
    renderQueue(<DecisionQueue service="fastapi-qa" />)
    expect(await screen.findByRole('article', { name: 'fastapi-qa · POST /api/checkout' })).toBeInTheDocument()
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
    await waitFor(() => expect(screen.getByRole('article', { name: 'checkout · POST /payments' })).toBeInTheDocument())
  })

  it('shows what loaded when one source fails', async () => {
    const calls = setup()
    calls.listApprovals.mockRejectedValue(new Error('down'))
    renderQueue()
    expect(await screen.findByText("Couldn't load agent requests.")).toBeInTheDocument()
    expect(await screen.findByRole('article', { name: 'checkout · POST /payments' })).toBeInTheDocument()
  })
})
