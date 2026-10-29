import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { api, type ApprovalInfo, type SloProposalInfo } from '../../api/client'
import { formatWhen } from '../../lib/format'
import { Banner } from '@/ui/Banner'
import { Button } from '@/ui/Button'
import { EmptyState } from '@/ui/EmptyState'
import { opLabel, targetsPhrase } from './useDecisionActions'
import { useAgentNames } from './useDecisionQueue'

interface Row {
  key: string
  at: string
  title: string
  detail: string
  outcome: string
  by?: string | null
}

const ROWS = 50

/** One row per card decision: the proposals one Accept, snooze or dismiss decided together. */
function proposalRows(proposals: SloProposalInfo[]): Row[] {
  const groups = new Map<string, SloProposalInfo[]>()
  for (const p of proposals) {
    if (p.status === 'pending' || !p.updated_at) continue
    const key = `${p.service_name}|${p.operation_name}|${p.status}|${p.updated_at.slice(0, 16)}`
    groups.set(key, [...(groups.get(key) ?? []), p])
  }
  return [...groups.entries()].map(([key, ps]) => {
    const first = ps[0]!
    const outcome =
      first.status === 'approved'
        ? `Accepted${ps.some(p => p.target_edited) ? ', target changed' : ''}`
        : first.status === 'snoozed'
          ? `Not now · back ${formatWhen(first.snoozed_until)}`
          : "Won't propose again"
    return {
      key,
      at: first.updated_at!,
      title: opLabel({ service: first.service_name, operation: first.operation_name }),
      detail: targetsPhrase(ps),
      outcome,
    }
  })
}

function approvalRows(approvals: ApprovalInfo[], agentName: (id: string) => string): Row[] {
  return approvals
    .filter(a => a.status !== 'pending' && a.status !== 'pending_approval')
    .map(a => ({
      key: `approval|${a.id}`,
      at: a.resolved_at ?? a.created_at,
      title: a.description,
      detail: `Asked by the ${agentName(a.agent_id)}`,
      outcome:
        a.status === 'approved'
          ? a.execution_status === 'failed'
            ? "Approved, but it didn't run"
            : 'Approved'
          : a.status === 'rejected'
            ? 'Rejected'
            : 'Expired: nobody decided in time',
      by: a.resolved_by,
    }))
}

/** What people decided, newest first: accepted, snoozed and turned-down proposals, and agents' requests. */
export function DecisionHistory() {
  const agentName = useAgentNames()
  const proposals = useQuery({ queryKey: ['proposals', 'all'], queryFn: () => api.listProposalsByStatus('all', 200) })
  const approvals = useQuery({ queryKey: ['approvals', 'decided'], queryFn: api.listDecidedApprovals })

  const rows = useMemo(
    () =>
      [...proposalRows(proposals.data ?? []), ...approvalRows(approvals.data ?? [], agentName)]
        .sort((a, b) => b.at.localeCompare(a.at))
        .slice(0, ROWS),
    [proposals.data, approvals.data, agentName],
  )

  if (proposals.isLoading || approvals.isLoading) {
    return (
      <div role="status" aria-label="Loading history" className="h-[220px] animate-pulse rounded-token border border-line bg-surface-2" />
    )
  }
  if (proposals.isError && approvals.isError) {
    return (
      <Banner
        tone="warn"
        title="Couldn't load the history."
        action={
          <Button size="sm" onClick={() => void Promise.all([proposals.refetch(), approvals.refetch()])}>
            Try again
          </Button>
        }
      />
    )
  }
  if (rows.length === 0) {
    return (
      <EmptyState title="No decisions yet">
        What you accept, snooze or turn down here is listed with when you decided it.
      </EmptyState>
    )
  }

  return (
    <div className="grid gap-2">
      <p className="m-0 text-xs text-text-3">
        Every decision on an agent&apos;s proposal or request, newest first{rows.length === ROWS ? `; the latest ${ROWS}` : ''}.
      </p>
      <ul aria-label="Decision history" className="m-0 list-none rounded-token border border-line bg-surface p-0">
        {rows.map(r => (
          <li
            key={r.key}
            className="grid grid-cols-1 gap-x-4 gap-y-0.5 border-b border-line px-4 py-2.5 last:border-b-0 sm:grid-cols-[minmax(0,1fr)_220px]"
          >
            <div className="min-w-0">
              <b className="block break-words text-[13px] font-medium text-text">{r.title}</b>
              <span className="text-[12.5px] text-text-2">{r.detail}</span>
            </div>
            <div className="text-[12.5px] sm:text-right">
              <span className="block font-medium text-text">{r.outcome}</span>
              <span className="text-text-3">
                {r.by ? `by ${r.by} · ` : ''}
                {formatWhen(r.at)}
              </span>
            </div>
          </li>
        ))}
      </ul>
    </div>
  )
}
