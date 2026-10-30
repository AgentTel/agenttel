import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { api, type AgentInfo, type ApprovalInfo, type SloProposalInfo } from '../../api/client'
import { Decisions } from '../Decisions'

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
  vi.spyOn(api, 'listProposalsByStatus').mockImplementation(async status => (status === 'pending' ? pending : all))
  vi.spyOn(api, 'listApprovals').mockResolvedValue([])
  vi.spyOn(api, 'listDecidedApprovals').mockResolvedValue(approvals)
  vi.spyOn(api, 'listAgents').mockResolvedValue([
    { id: 'slo-agent', name: 'SLO Agent', status: 'running', last_run: null },
    { id: 'error-budget-agent', name: 'Error Budget Agent', status: 'running', last_run: null },
  ] as unknown as AgentInfo[])
}

function renderPage(route = '/decisions') {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[route]}>
        <Decisions />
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
    setup({ pending: [decided({ id: 'a', status: 'pending' }), decided({ id: 'b', status: 'pending', slo_type: 'latency', proposed_target: 643 })] })
    renderPage()
    expect(screen.getByRole('heading', { level: 1, name: 'Decisions' })).toBeInTheDocument()
    await screen.findByRole('article', { name: 'checkout · POST /checkout' })
    const waiting = screen.getByRole('tab', { name: /Waiting/ })
    expect(waiting).toHaveAttribute('aria-selected', 'true')
    expect(within(waiting).getByText('2')).toHaveClass('bg-accent-soft', 'text-accent-text')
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
    vi.setSystemTime(new Date('2026-10-27T12:00:00Z'))
    setup({
      all: [
        decided({ id: 'a', updated_at: '2026-10-22T16:05:00Z' }),
        decided({ id: 'b', slo_type: 'latency', proposed_target: 643, status: 'snoozed', updated_at: '2026-10-24T09:12:00Z', snoozed_until: '2026-10-31T09:12:00Z' }),
        decided({ id: 'c', operation_name: 'GET /never', status: 'rejected', updated_at: '2026-10-23T10:00:00Z' }),
        decided({ id: 'd', status: 'pending', operation_name: 'GET /cart' }),
      ],
      approvals: [
        {
          id: 'ap', agent_id: 'error-budget-agent', action_type: 'freeze_deploys', description: 'Freeze deploys to checkout',
          reasoning: '', risk_level: 'high', status: 'approved', created_at: '2026-10-26T14:02:00Z',
          resolved_at: '2026-10-26T14:21:00Z', resolved_by: 'admin', execution_status: 'executed',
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
    expect(rows[1]).toHaveTextContent('p99 under 643 ms')
    expect(rows[1]).toHaveTextContent('Not now · back 31 Oct')
    expect(rows[2]).toHaveTextContent("Won't propose again")
    expect(rows[3]).toHaveTextContent('97.89% succeed')
    expect(rows[3]).toHaveTextContent('Accepted')
  })

  it('keeps the tab in the URL', async () => {
    setup()
    renderPage()
    await userEvent.click(screen.getByRole('tab', { name: 'History' }))
    expect(await screen.findByText('No decisions yet')).toBeInTheDocument()
  })
})
