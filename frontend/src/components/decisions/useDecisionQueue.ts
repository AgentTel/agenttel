import { useMemo, useSyncExternalStore } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api, type ApprovalInfo, type SloProposalInfo, type SloProposalRisk } from '../../api/client'
import { useApprovals } from '../../hooks/useApprovals'
import { useAgents } from '../../hooks/useAgents'
import { getHeldIds, subscribeHeld } from './held'

/** One operation's waiting SLO proposals (availability and latency): one card, one Accept. */
export interface ProposalItem {
  kind: 'proposals'
  key: string
  agentId: string
  service: string
  operation: string
  /** Availability first, then latency. */
  proposals: SloProposalInfo[]
  /** The least safe of its proposals' risk words; null until the agent has re-checked them. */
  risk: SloProposalRisk | null
}

/** An agent's request to act, waiting for a person. */
export interface ApprovalItem {
  kind: 'approval'
  key: string
  agentId: string
  approval: ApprovalInfo
}

export type DecisionItem = ProposalItem | ApprovalItem

export interface DecisionFilter {
  /** Only this service's decisions (the service page). */
  service?: string
  /** Only this agent's decisions (an agent page). */
  agentId?: string
}

/** The one list of what the agents need from a person: Home's Decide tab, Decisions, agent and service pages. */
export const PENDING_PROPOSALS_KEY = ['proposals', 'pending'] as const

// A card's word goes to a known worry first: Risky, then Tight, then Provisional, then Roomy
const RISK_RANK: Record<SloProposalRisk, number> = { roomy: 0, provisional: 1, tight: 2, risky: 3 }
const TYPE_ORDER: Record<string, number> = { availability: 0, latency: 1 }

export function usePendingProposals() {
  return useQuery({
    queryKey: PENDING_PROPOSALS_KEY,
    queryFn: () => api.listProposalsByStatus('pending', 200),
    refetchInterval: 30_000,
  })
}

/** Ids decided in this tab but still inside their Undo window: out of the queue already. */
export function useHeldIds() {
  return useSyncExternalStore(subscribeHeld, getHeldIds)
}

function group(proposals: SloProposalInfo[], approvals: ApprovalInfo[], held: ReadonlySet<string>): DecisionItem[] {
  const ops = new Map<string, ProposalItem>()
  for (const p of proposals) {
    if (p.status !== 'pending' || held.has(p.id)) continue
    const key = `${p.agent_id}|${p.service_name}|${p.operation_name}`
    let item = ops.get(key)
    if (!item) {
      item = { kind: 'proposals', key, agentId: p.agent_id, service: p.service_name, operation: p.operation_name, proposals: [], risk: null }
      ops.set(key, item)
    }
    item.proposals.push(p)
  }
  for (const item of ops.values()) {
    item.proposals.sort((a, b) => (TYPE_ORDER[a.slo_type] ?? 9) - (TYPE_ORDER[b.slo_type] ?? 9))
    const risks = item.proposals.map(p => p.risk).filter((r): r is SloProposalRisk => !!r)
    item.risk = risks.length ? risks.reduce((a, b) => (RISK_RANK[b] > RISK_RANK[a] ? b : a)) : null
  }
  // Requests to act first, oldest first: an agent is waiting on them. Then proposals by service.
  const asks: ApprovalItem[] = approvals
    .filter(a => (a.status === 'pending' || a.status === 'pending_approval') && !held.has(a.id))
    .sort((a, b) => a.created_at.localeCompare(b.created_at))
    .map(a => ({ kind: 'approval', key: `approval|${a.id}`, agentId: a.agent_id, approval: a }))
  const proposed = [...ops.values()].sort(
    (a, b) => a.service.localeCompare(b.service) || a.operation.localeCompare(b.operation),
  )
  return [...asks, ...proposed]
}

/** How many decisions an item holds: proposals count one each, as Accept creates one SLO each. */
export function decisionCount(item: DecisionItem) {
  return item.kind === 'proposals' ? item.proposals.length : 1
}

export function useDecisionQueue(filter: DecisionFilter = {}) {
  const proposals = usePendingProposals()
  const approvals = useApprovals()
  const held = useHeldIds()
  const { service, agentId } = filter

  const items = useMemo(() => {
    const all = group(proposals.data ?? [], approvals.data ?? [], held)
    return all.filter(item => {
      if (agentId && item.agentId !== agentId) return false
      if (service) {
        const itemService = item.kind === 'proposals' ? item.service : approvalService(item.approval)
        if (itemService !== service) return false
      }
      return true
    })
  }, [proposals.data, approvals.data, held, service, agentId])

  return {
    items,
    count: items.reduce((n, item) => n + decisionCount(item), 0),
    isLoading: proposals.isLoading || approvals.isLoading,
    /** Neither source has loaded: there's nothing to show. One failing shows the other with a note. */
    isError: proposals.isError && approvals.isError && !proposals.data && !approvals.data,
    /** Sources that never loaded. */
    failed: [!proposals.data && proposals.isError && 'SLO proposals', !approvals.data && approvals.isError && 'agent requests'].filter(
      Boolean,
    ) as string[],
    /**
     * A refresh failed but what loaded before is still shown, cards and open edits
     * included: when it was last up to date.
     */
    staleSince:
      (proposals.data && proposals.isError) || (approvals.data && approvals.isError)
        ? new Date(Math.min(...[proposals, approvals].filter(q => q.data && q.isError).map(q => q.dataUpdatedAt))).toISOString()
        : null,
    refetch: () => Promise.all([proposals.refetch(), approvals.refetch()]),
  }
}

/** The number on the sidebar's Decisions item and Home's Decide tab: the same list. */
export function useDecisionCount(filter?: DecisionFilter) {
  return useDecisionQueue(filter).count
}

/** The service an agent's request is about, when its parameters name one. */
export function approvalService(approval: ApprovalInfo): string | null {
  const value = approval.params?.service ?? approval.params?.service_name
  return typeof value === 'string' ? value : null
}

/** Agents by their display name, as the API names them ("SLO Agent"). */
export function useAgentNames() {
  const agents = useAgents()
  return useMemo(() => {
    const names = new Map<string, string>()
    for (const a of agents.data ?? []) names.set(a.id, a.name)
    return (id: string) => names.get(id) ?? id
  }, [agents.data])
}
