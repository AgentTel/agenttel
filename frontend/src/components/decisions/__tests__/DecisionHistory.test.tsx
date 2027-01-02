import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { screen } from '@testing-library/react'
import { api, type ApprovalInfo, type SloProposalInfo } from '@/api/client'
import { render } from '../../../test/utils'
import { DecisionHistory } from '../DecisionHistory'

const AT = '2026-10-27T10:00:00Z'

function proposal(over: Partial<SloProposalInfo>): SloProposalInfo {
  return {
    id: 'p',
    agent_id: 'slo-agent',
    service_name: 'checkout',
    operation_name: 'POST /pay',
    slo_type: 'availability',
    proposed_target: 0.999,
    reasoning: '',
    observed_baseline: 0.9995,
    headroom_pct: 0.05,
    created_at: AT,
    decided_at: AT,
    decided_by: 'sam',
    ...over,
  } as SloProposalInfo
}

function approval(over: Partial<ApprovalInfo>): ApprovalInfo {
  return {
    id: 'a',
    agent_id: 'slo-agent',
    action_type: 'recommend_target_adjustment',
    description: 'Tighten checkout',
    reasoning: '',
    risk_level: 'medium',
    created_at: AT,
    resolved_at: AT,
    resolved_by: 'sam',
    ...over,
  } as ApprovalInfo
}

function history(proposals: SloProposalInfo[], approvals: ApprovalInfo[]) {
  vi.spyOn(api, 'listProposalsByStatus').mockResolvedValue(proposals)
  vi.spyOn(api, 'listDecidedApprovals').mockResolvedValue(approvals)
  render(<DecisionHistory />)
}

beforeEach(() => {
  vi.spyOn(api, 'listAgents').mockResolvedValue([])
})
afterEach(() => {
  vi.restoreAllMocks()
})

describe('Decision history: what a removed SLO closed', () => {
  it('gives the reason on a proposal, with no way back the API would refuse', async () => {
    history([proposal({ status: 'expired', closed_reason: 'SLO removed' })], [])
    expect(await screen.findByText('Closed: SLO removed')).toBeInTheDocument()
    expect(screen.queryByText("Won't propose again")).not.toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })

  it('keeps Allow again on a proposal a person turned down', async () => {
    history([proposal({ status: 'rejected' })], [])
    expect(await screen.findByText("Won't propose again")).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Allow again' })).toBeInTheDocument()
  })

  it('gives the reason on an approval', async () => {
    history([], [approval({ status: 'expired', closed_reason: 'SLO removed' })])
    expect(await screen.findByText('Closed: SLO removed')).toBeInTheDocument()
    expect(screen.queryByText(/nobody decided in time/)).not.toBeInTheDocument()
  })

  it.each(['budget recovered', 'SLO changed'])('words a freeze request closed as "%s" from its reason, with no action buttons', async reason => {
    history([], [approval({ status: 'expired', action_type: 'enforce_deployment_freeze', description: 'Freeze deploys to checkout', closed_reason: reason })])
    expect(await screen.findByText(`Closed: ${reason}`)).toBeInTheDocument()
    expect(screen.queryByText(/nobody decided in time/)).not.toBeInTheDocument()
    expect(screen.queryByRole('button')).not.toBeInTheDocument()
  })

  it('says the agent closed it, not a person called "agent"', async () => {
    history([], [approval({ status: 'expired', closed_reason: 'budget recovered', resolved_by: 'agent' })])
    const closed = await screen.findByText('Closed: budget recovered')
    expect(closed.parentElement).toHaveTextContent(/by the .+ · /)
    expect(closed.parentElement).not.toHaveTextContent('by agent')
  })

  // Requests have no time limit, so one never closes for want of an answer
  it.each([
    ['no reason', {}],
    ['an empty reason', { closed_reason: '' }],
  ])('says an approval closed with %s was no longer needed', async (_name, over) => {
    history([], [approval({ status: 'expired', ...over })])
    const row = (await screen.findByText('Tighten checkout')).closest('li')!
    expect(row).toHaveTextContent('Closed: no longer needed')
    expect(row).not.toHaveTextContent('nobody decided in time')
  })
})

describe('Decision history: what came of an approval', () => {
  it.each([
    ['executed', 'Approved'],
    ['failed', "Approved, but it didn't run"],
    [null, 'Approved'],
  ] as const)('reads an approval whose run %s as "%s", with no note', async (execution_status, outcome) => {
    history([], [approval({ status: 'approved', execution_status })])
    const row = (await screen.findByText('Tighten checkout')).closest('li')!
    expect(row).toHaveTextContent(outcome)
    expect(row).not.toHaveTextContent('Outcome unknown')
    expect(row).not.toHaveTextContent("couldn't confirm")
  })

  it('says an approval whose outcome is unknown may not have run, and to check before asking again', async () => {
    history([], [approval({ status: 'approved', execution_status: 'unknown' })])
    const row = (await screen.findByText('Tighten checkout')).closest('li')!
    expect(screen.getByText('Outcome unknown')).toBeInTheDocument()
    expect(screen.getByText("Approved, but AgentTel couldn't confirm the action ran. Check before asking again.")).toBeInTheDocument()
    expect(row).not.toHaveTextContent("it didn't run")
    expect(row).toHaveTextContent(/by sam · /)
  })
})
