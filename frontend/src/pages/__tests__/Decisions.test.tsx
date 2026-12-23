import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { Toaster } from 'sonner'
import { api, type AgentInfo, type ApprovalInfo, type SloProposalInfo } from '../../api/client'
import { WriteAccessProvider } from '@/ui/WriteAccess'
import { headingJumps, headingLevels } from '../../test/headings'
import { Decisions } from '../Decisions'

// A local time, as the API sends it: the dates and clocks on the page then read the same in any time zone
const at = (month: number, day: number, h: number, m = 0) => new Date(2026, month - 1, day, h, m).toISOString()

const decided = (over: Partial<SloProposalInfo>): SloProposalInfo => ({
  id: 'p',
  agent_id: 'slo-agent',
  service_name: 'checkout',
  operation_name: 'POST /checkout',
  slo_type: 'availability',
  proposed_target: 0.9789,
  reasoning: '',
  observed_baseline: 0.98,
  headroom_pct: 0,
  created_at: '2026-10-22T01:07:00Z',
  updated_at: '2026-10-22T16:05:00Z',
  status: 'approved',
  ...over,
})

function setup({ pending = [] as SloProposalInfo[], all = [] as SloProposalInfo[], approvals = [] as ApprovalInfo[] } = {}) {
  const list = vi.spyOn(api, 'listProposalsByStatus').mockImplementation(async status => (status === 'pending' ? pending : all))
  vi.spyOn(api, 'listApprovals').mockResolvedValue([])
  vi.spyOn(api, 'listDecidedApprovals').mockResolvedValue(approvals)
  vi.spyOn(api, 'listAgents').mockResolvedValue([
    { id: 'slo-agent', name: 'SLO Agent', status: 'running', last_run: null },
    { id: 'error-budget-agent', name: 'Error Budget Agent', status: 'running', last_run: null },
  ] as unknown as AgentInfo[])
  return { list, restore: vi.spyOn(api, 'restoreProposal').mockResolvedValue(all[0]!) }
}

function renderPage(route = '/decisions', role = 'operator') {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[route]}>
        <WriteAccessProvider readOnlyDemo={false} role={role}>
          <Decisions />
          <Toaster />
        </WriteAccessProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

afterEach(() => {
  vi.restoreAllMocks()
  vi.useRealTimers()
})

describe('Decisions page', () => {
  it('counts waiting proposals, not operations, in blue on the Waiting tab', async () => {
    setup({ pending: [decided({ id: 'a', status: 'pending' }), decided({ id: 'b', status: 'pending', slo_type: 'latency', proposed_target: 643, statement_short: '99% under 643 ms' })] })
    renderPage()
    expect(screen.getByRole('heading', { level: 1, name: 'Decisions' })).toBeInTheDocument()
    await screen.findByRole('article', { name: 'checkout · POST /checkout' })
    const waiting = screen.getByRole('tab', { name: /Waiting/ })
    expect(waiting).toHaveAttribute('aria-selected', 'true')
    expect(within(waiting).getByText('2')).toHaveClass('bg-accent-soft', 'text-accent-text')
  })

  it('has no jump in its heading levels: each card is an h2 under the h1', async () => {
    setup({ pending: [decided({ id: 'a', status: 'pending' })] })
    renderPage()
    await screen.findByRole('article', { name: 'checkout · POST /checkout' })
    const levels = headingLevels()
    expect(headingJumps(levels)).toEqual([])
    expect(levels).toEqual([1, 2])
  })

  it("says nothing needs you, and what the agents are doing, when the queue's empty", async () => {
    setup()
    renderPage()
    expect(await screen.findByText('Nothing needs you right now')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'See what was decided' })).toHaveAttribute('href', '/decisions?tab=history')
  })

  it('lists decisions newest first in History, one row per card', async () => {
    // Dates read relative to now ("back 31 Oct", not "back tomorrow"): fix today
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date(at(10, 27, 12)))
    setup({
      all: [
        decided({ id: 'a', updated_at: at(10, 22, 16, 5) }),
        decided({ id: 'b', slo_type: 'latency', proposed_target: 643, statement_short: '99% under 643 ms', status: 'snoozed', updated_at: at(10, 24, 9, 12), snoozed_until: at(10, 31, 9, 12) }),
        decided({ id: 'c', operation_name: 'GET /never', status: 'rejected', updated_at: at(10, 23, 10) }),
        decided({ id: 'd', status: 'pending', operation_name: 'GET /cart' }),
      ],
      approvals: [
        {
          id: 'ap', agent_id: 'error-budget-agent', action_type: 'freeze_deploys', description: 'Freeze deploys to checkout',
          reasoning: '', risk_level: 'high', status: 'approved', approver_role: 'operator', created_at: at(10, 26, 14, 2),
          resolved_at: at(10, 26, 14, 21), resolved_by: 'admin', execution_status: 'executed',
        },
      ],
    })
    renderPage('/decisions?tab=history')
    const list = await screen.findByRole('list', { name: 'Decision history' })
    const rows = within(list).getAllByRole('listitem')
    expect(rows.map(r => r.querySelector('b')?.textContent)).toEqual([
      'Freeze deploys to checkout',
      'checkout · POST /checkout',
      'checkout · GET /never',
      'checkout · POST /checkout',
    ])
    expect(rows[0]).toHaveTextContent('Approved')
    expect(rows[0]).toHaveTextContent('by admin')
    expect(rows[1]).toHaveTextContent('99% under 643 ms')
    expect(rows[1]).toHaveTextContent('Not now · back 31 Oct')
    expect(rows[2]).toHaveTextContent("Won't propose again")
    expect(rows[3]).toHaveTextContent('97.89% succeed')
    expect(rows[3]).toHaveTextContent('Accepted')
  })

  it('says who decided each, and when, from decided_at', async () => {
    vi.useFakeTimers({ toFake: ['Date'] })
    vi.setSystemTime(new Date(at(10, 30, 12)))
    const calls = setup({
      all: [
        decided({ id: 'a', decided_by: 'sam', decided_at: at(10, 30, 9, 15), updated_at: at(10, 30, 9, 15), slo_id: 'slo-1' }),
        // Re-checked since it was decided: updated_at moved, decided_at didn't
        decided({ id: 'c', operation_name: 'GET /never', status: 'rejected', decided_by: 'admin', decided_at: at(10, 23, 10), updated_at: at(10, 29, 10) }),
      ],
    })
    renderPage('/decisions?tab=history')
    const rows = within(await screen.findByRole('list', { name: 'Decision history' })).getAllByRole('listitem')
    expect(rows[0]).toHaveTextContent('by sam · 2 h ago · 09:15')
    // decided_at, not the later updated_at
    expect(rows[1]).toHaveTextContent('by admin · 23 Oct · 10:00')
    expect(calls.list).toHaveBeenCalledWith('all', 200, 'decided_at')
  })

  it('opens the SLO an accept created, one link per SLO, availability first', async () => {
    setup({
      all: [
        // The API's order: latency first
        decided({ id: 'b', slo_type: 'latency', proposed_target: 643, statement_short: '99% under 643 ms', decided_at: '2026-10-22T16:05:00Z', slo_id: 'slo-b' }),
        decided({ id: 'a', decided_at: '2026-10-22T16:05:00Z', slo_id: 'slo-a' }),
      ],
    })
    renderPage('/decisions?tab=history')
    const row = within(await screen.findByRole('list', { name: 'Decision history' })).getByRole('listitem')
    expect(row).toHaveTextContent('97.89% succeed, 99% under 643 ms')
    expect(within(row).getByRole('link', { name: 'Availability SLO' })).toHaveAttribute('href', '/slos/slo-a')
    expect(within(row).getByRole('link', { name: 'Latency SLO' })).toHaveAttribute('href', '/slos/slo-b')
  })

  it('brings a snoozed proposal back, and allows a dismissed one again', async () => {
    const calls = setup({
      all: [
        decided({ id: 's', status: 'snoozed', decided_at: '2026-10-24T09:12:00Z', snoozed_until: '2026-10-31T09:12:00Z' }),
        decided({ id: 'r', operation_name: 'GET /never', status: 'rejected', decided_at: '2026-10-23T10:00:00Z' }),
      ],
    })
    renderPage('/decisions?tab=history')
    const list = await screen.findByRole('list', { name: 'Decision history' })
    await userEvent.click(within(list).getByRole('button', { name: 'Bring back' }))
    expect(await screen.findByText('Back in the queue: checkout · POST /checkout')).toBeInTheDocument()
    // What the restore route does: pending at once, re-checked on the agent's next run
    expect(screen.getByText('The SLO Agent re-checks it against the latest data on its next run.')).toBeInTheDocument()
    await userEvent.click(within(list).getByRole('button', { name: 'Allow again' }))
    expect(calls.restore.mock.calls.map(c => c[0])).toEqual(['s', 'r'])
  })

  it('says so when someone brought it back or accepted it first (409)', async () => {
    const calls = setup({ all: [decided({ id: 's', status: 'snoozed', decided_at: '2026-10-24T09:12:00Z', snoozed_until: '2026-10-31T09:12:00Z' })] })
    calls.restore.mockRejectedValue(new Error('Proposal is pending'))
    renderPage('/decisions?tab=history')
    await userEvent.click(await screen.findByRole('button', { name: 'Bring back' }))
    expect(await screen.findByText('checkout · POST /checkout is already back in the queue, or accepted')).toBeInTheDocument()
  })

  it('says what came back when only part of a card could be brought back', async () => {
    const calls = setup({
      all: [
        decided({ id: 'sa', status: 'snoozed', decided_at: '2026-10-24T09:12:00Z', snoozed_until: '2026-10-31T09:12:00Z' }),
        decided({ id: 'sl', slo_type: 'latency', proposed_target: 643, statement_short: '99% under 643 ms', status: 'snoozed', decided_at: '2026-10-24T09:12:00Z', snoozed_until: '2026-10-31T09:12:00Z' }),
      ],
    })
    calls.restore.mockImplementation(async id => {
      if (id === 'sl') throw new Error('Proposal is pending')
      return decided({ id, status: 'pending' })
    })
    renderPage('/decisions?tab=history')
    await userEvent.click(await screen.findByRole('button', { name: 'Bring back' }))
    expect(await screen.findByText('Back in the queue: checkout · POST /checkout')).toBeInTheDocument()
    expect(screen.getByText('99% under 643 ms was already back in the queue, or accepted.')).toBeInTheDocument()
    expect(screen.queryByText('Nothing changed here.')).not.toBeInTheDocument()
  })

  it('explains Bring back to a viewer instead of acting', async () => {
    const calls = setup({ all: [decided({ id: 's', status: 'snoozed', decided_at: '2026-10-24T09:12:00Z', snoozed_until: '2026-10-31T09:12:00Z' })] })
    renderPage('/decisions?tab=history', 'viewer')
    await userEvent.click(await screen.findByRole('button', { name: 'Bring back' }))
    expect(screen.getByRole('status')).toHaveTextContent("Bring back isn't available. You have view-only access.")
    expect(calls.restore).not.toHaveBeenCalled()
  })

  it('links to the full audit log from the history', async () => {
    setup({ all: [decided({ id: 'a', decided_at: '2026-10-22T16:05:00Z' })] })
    renderPage('/decisions?tab=history')
    await screen.findByRole('list', { name: 'Decision history' })
    expect(screen.getByRole('link', { name: 'Full audit log' })).toHaveAttribute('href', '/settings/audit')
  })

  it('links to the full audit log when no decision has been made yet', async () => {
    setup()
    renderPage('/decisions?tab=history')
    expect(await screen.findByText('No decisions yet')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Full audit log' })).toHaveAttribute('href', '/settings/audit')
  })

  it('keeps the tab in the URL', async () => {
    setup()
    renderPage()
    await userEvent.click(screen.getByRole('tab', { name: 'History' }))
    expect(await screen.findByText('No decisions yet')).toBeInTheDocument()
  })
})
