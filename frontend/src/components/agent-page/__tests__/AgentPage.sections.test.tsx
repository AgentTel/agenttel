import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Link, MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import type { ReactNode } from 'react'
import { api, type AgentInfo } from '../../../api/client'
import { WriteAccessProvider } from '@/ui/WriteAccess'
import { AgentDetail } from '../../../pages/AgentDetail'
import { AgentPage } from '../AgentPage'

// A registry with sections for one agent: `alerts` first (a count of 2), `rules` after Decisions (lazy), `runs` after
// Activity (a count of 0), and one tab every agent page has. The count hooks call a real hook, as a plugin's would.
vi.mock('@extensions', async () => {
  const { mergeExtensions } = await import('../../../extensions/merge')
  const { lazy, useState } = await import('react')
  const { Activity, Target } = await import('lucide-react')
  const meta = (id: string, order: number) => ({ id, type: id, label: id, abbr: 'P', color: '#000000', badgeClass: '', icon: Target, order })
  function useTwo() {
    return useState(2)[0]
  }
  function useZero() {
    return useState(0)[0]
  }
  const Alerts = ({ staleSince }: { agent: AgentInfo; staleSince: string | null }) => (
    <p>Alerts panel{staleSince ? `: ${staleSince}` : ''}</p>
  )
  const Rules = ({ agent }: { agent: AgentInfo; staleSince: string | null }) => <p>Rules for {agent.name}</p>
  const Runs = () => <p>Runs panel</p>
  const Extra = () => <p>Extra panel</p>
  return {
    coreExtensionParts: [],
    extensions: mergeExtensions({
      agentMeta: [meta('plain-agent', 10), meta('other-agent', 20)],
      agentSections: [
        { agentId: 'plain-agent', id: 'alerts', label: 'Alerts', useCount: useTwo, Component: Alerts },
        { agentId: 'plain-agent', id: 'rules', label: 'Rules', after: 'decisions', Component: lazy(async () => ({ default: Rules })) },
        { agentId: 'plain-agent', id: 'runs', label: 'Runs', after: 'activity', useCount: useZero, Component: Runs },
      ],
      agentDetailTabs: [{ id: 'extra', label: 'Extra', icon: Activity, Component: Extra }],
    }),
  }
})

const NOW = '2026-06-01T12:00:00.000Z'
const FIVE_MIN_AGO = '2026-06-01T11:55:00.000Z'
const FORTY_MIN_AGO = '2026-06-01T11:20:00.000Z'

function agent(over: Partial<AgentInfo>): AgentInfo {
  return {
    id: 'plain-agent',
    name: 'Plain Agent',
    description: 'Does one thing',
    status: 'running',
    config: { loop_interval_seconds: 30, policy: 'require-approval', enabled: true, params: {} },
    last_run: FORTY_MIN_AGO,
    last_heartbeat: null,
    actions_today: 0,
    execution_summary: null,
    recent_actions: [],
    ...over,
  }
}

function setup(plain: Partial<AgentInfo> = {}) {
  vi.spyOn(api, 'listAgents').mockResolvedValue([agent(plain), agent({ id: 'other-agent', name: 'Other Agent' })])
  vi.spyOn(api, 'listApprovals').mockResolvedValue([])
  vi.spyOn(api, 'listProposalsByStatus').mockResolvedValue([])
  vi.spyOn(api, 'listAuditPage').mockResolvedValue({ data: [], meta: { total: 0, limit: 100, offset: 0, has_more: false, next_cursor: null } })
}

function Where() {
  return <output aria-label="search">{useLocation().search}</output>
}

function renderAt(path: string, page: ReactNode, extra?: ReactNode) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[path]}>
        <WriteAccessProvider readOnlyDemo={false} role="operator">
          <Routes>
            <Route path="/agents/:agentId" element={page} />
          </Routes>
          <Where />
          {extra}
        </WriteAccessProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const tabNames = () => screen.getAllByRole('tab').map(t => t.textContent)
const heading = (name: string) => screen.findByRole('heading', { level: 1, name })

afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('agent pages: sections an extension declares', () => {
  it("puts the agent's own sections after the tab each names, before the tabs every agent has", async () => {
    setup()
    renderAt('/agents/plain-agent', <AgentDetail />)
    await heading('Plain Agent')
    expect(tabNames()).toEqual(['Overview', 'Alerts2', 'Decisions', 'Rules', 'Activity', 'Runs', 'Extra', 'Settings'])
  })

  it("shows none of them on another agent's page", async () => {
    setup()
    renderAt('/agents/other-agent', <AgentDetail />)
    await heading('Other Agent')
    expect(tabNames()).toEqual(['Overview', 'Decisions', 'Activity', 'Extra', 'Settings'])
  })

  it('renders a lazy section, handed the agent', async () => {
    setup()
    renderAt('/agents/plain-agent?tab=rules', <AgentDetail />)
    expect(await screen.findByText('Rules for Plain Agent')).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: 'Rules' })).toHaveAttribute('aria-selected', 'true')
  })

  it("draws a section's count as the Decisions count is drawn, and none for 0", async () => {
    setup()
    renderAt('/agents/plain-agent', <AgentDetail />)
    await heading('Plain Agent')
    expect(within(screen.getByRole('tab', { name: /^Alerts/ })).getByText('2')).toHaveClass('bg-accent-soft', 'text-accent-text')
    expect(screen.getByRole('tab', { name: /^Runs/ })).toHaveTextContent(/^Runs$/)
  })

  // It starts on another tab, so the old page, which always has an Overview, fails on the tabs and never draws one
  it('has no Overview when the page gives none, and its first tab is the one the clean URL shows', async () => {
    setup()
    const user = userEvent.setup()
    renderAt('/agents/plain-agent?tab=activity', <AgentPage agentId="plain-agent" />)
    await heading('Plain Agent')
    expect(tabNames()).toEqual(['Alerts2', 'Decisions', 'Rules', 'Activity', 'Runs', 'Extra', 'Settings'])
    await user.click(screen.getByRole('tab', { name: /^Alerts/ }))
    expect(screen.getByRole('status', { name: 'search' })).toHaveTextContent(/^$/)
    expect(await screen.findByText('Alerts panel')).toBeInTheDocument()
    expect(screen.getByRole('tab', { name: /^Alerts/ })).toHaveAttribute('aria-selected', 'true')
  })

  describe('with a last check of its own', () => {
    const page = (lastCheck: string | null) => (
      <AgentPage agentId="plain-agent" lastCheck={lastCheck} overview={({ staleSince }) => <p>Overview panel{staleSince ? `: ${staleSince}` : ''}</p>} />
    )

    it("says when it last checked from it, not from the agent's last run", async () => {
      vi.useFakeTimers({ toFake: ['Date'], now: new Date(NOW) })
      setup()
      renderAt('/agents/plain-agent', page(FIVE_MIN_AGO))
      await heading('Plain Agent')
      expect(screen.getByText(/^last check 5 min ago/)).toBeInTheDocument()
      expect(screen.queryByText(/^last check 40 min ago/)).not.toBeInTheDocument()
    })

    it('leaves "last check" out when it is null', async () => {
      vi.useFakeTimers({ toFake: ['Date'], now: new Date(NOW) })
      setup()
      renderAt('/agents/plain-agent', page(null))
      await heading('Plain Agent')
      expect(screen.getByText(/^Running$/)).toBeInTheDocument()
      expect(screen.queryByText(/last check/)).not.toBeInTheDocument()
    })

    it("dates a stopped agent's answer from it", async () => {
      vi.useFakeTimers({ toFake: ['Date'], now: new Date(NOW) })
      setup({ status: 'stopped' })
      renderAt('/agents/plain-agent', page(FIVE_MIN_AGO))
      expect(await screen.findByText(/^Overview panel: Stopped\. This is the answer from its last check, 5 min ago/)).toBeInTheDocument()
    })
  })

  it('remounts for each agent, so going to one with fewer sections is fine', async () => {
    setup()
    const user = userEvent.setup()
    renderAt('/agents/plain-agent', <AgentDetail />, <Link to="/agents/other-agent">Go to other</Link>)
    await heading('Plain Agent')
    await user.click(screen.getByRole('link', { name: 'Go to other' }))
    await heading('Other Agent')
    await waitFor(() => expect(tabNames()).toEqual(['Overview', 'Decisions', 'Activity', 'Extra', 'Settings']))
  })

  it('hands a section the stale note while the agent is stopped', async () => {
    vi.useFakeTimers({ toFake: ['Date'], now: new Date(NOW) })
    setup({ status: 'stopped' })
    renderAt('/agents/plain-agent?tab=alerts', <AgentDetail />)
    expect(await screen.findByText(/^Alerts panel: Stopped\. This is the answer from its last check, 40 min ago/)).toBeInTheDocument()
  })
})
