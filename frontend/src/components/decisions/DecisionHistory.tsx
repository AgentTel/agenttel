import { useMemo, useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api, type ApprovalInfo, type SloProposalInfo } from '../../api/client'
import { formatWhen } from '../../lib/format'
import { Banner } from '@/ui/Banner'
import { Button } from '@/ui/Button'
import { EmptyState } from '@/ui/EmptyState'
import { toastDone, toastFailed } from '@/ui/toast'
import { FullAuditLogLink } from '../FullAuditLogLink'
import { opLabel, targetsPhrase } from './useDecisionActions'
import { useAgentNames } from './useDecisionQueue'

interface Row {
  key: string
  at: string
  title: string
  detail: string
  outcome: string
  /** A line under the outcome that says what it means, when the outcome alone doesn't. */
  note?: string
  by?: string | null
  /** The proposals this row decided together, for Bring back and Open SLO. */
  proposals?: SloProposalInfo[]
}

const ROWS = 50
/** An approved request whose run saved no outcome (the backend marks it unknown and never runs it again). */
const OUTCOME_UNKNOWN = 'Outcome unknown'
const OUTCOME_UNKNOWN_NOTE = "Approved, but AgentTel couldn't confirm the action ran. Check before asking again."
const TYPE_NAME: Record<string, string> = { availability: 'Availability', latency: 'Latency' }
const TYPE_ORDER: Record<string, number> = { availability: 0, latency: 1 }

/** When it was decided; older proposals, decided before the API kept it, by their last change. */
const decidedAt = (p: SloProposalInfo) => p.decided_at ?? p.updated_at ?? null

/** One row per card decision: the proposals one Accept, snooze or dismiss decided together. */
function proposalRows(proposals: SloProposalInfo[], agentName: (id: string) => string): Row[] {
  const groups = new Map<string, SloProposalInfo[]>()
  for (const p of proposals) {
    const at = decidedAt(p)
    if (p.status === 'pending' || !at) continue
    const key = `${p.service_name}|${p.operation_name}|${p.status}|${p.decided_by ?? ''}|${at.slice(0, 16)}`
    groups.set(key, [...(groups.get(key) ?? []), p])
  }
  return [...groups.entries()].map(([key, group]) => {
    // Availability first, as on the cards
    const ps = [...group].sort((a, b) => (TYPE_ORDER[a.slo_type] ?? 9) - (TYPE_ORDER[b.slo_type] ?? 9))
    const first = ps[0]!
    const outcome =
      first.status === 'approved'
        ? `Accepted${ps.some(p => p.target_edited) ? ', target changed' : ''}`
        : first.status === 'snoozed'
          ? `Not now · back ${formatWhen(first.snoozed_until)}`
          : first.status === 'expired'
            ? `Closed: ${first.closed_reason ?? 'no longer needed'}`
            : "Won't propose again"
    return {
      key,
      at: decidedAt(first)!,
      title: opLabel({ service: first.service_name, operation: first.operation_name }),
      detail: targetsPhrase(ps),
      outcome,
      // "agent": the SLO agent's own re-check changed it, not a person
      by: first.decided_by === 'agent' ? `the ${agentName(first.agent_id)}` : first.decided_by,
      proposals: ps,
    }
  })
}

function approvalRows(approvals: ApprovalInfo[], agentName: (id: string) => string): Row[] {
  return approvals
    .filter(a => a.status !== 'pending' && a.status !== 'pending_approval')
    .map(a => {
      const unknown = a.status === 'approved' && a.execution_status === 'unknown'
      return {
        key: `approval|${a.id}`,
        at: a.resolved_at ?? a.created_at,
        title: a.description,
        detail: `Asked by the ${agentName(a.agent_id)}`,
        outcome:
          a.status === 'approved'
            ? a.execution_status === 'failed'
              ? "Approved, but it didn't run"
              : unknown
                ? OUTCOME_UNKNOWN
                : 'Approved'
            : a.status === 'rejected'
              ? 'Rejected'
              : `Closed: ${a.closed_reason || 'no longer needed'}`,
        note: unknown ? OUTCOME_UNKNOWN_NOTE : undefined,
        // "agent": it closed by itself, as its figures no longer held
        by: a.resolved_by === 'agent' ? `the ${agentName(a.agent_id)}` : a.resolved_by,
      }
    })
}

/** What people decided, newest first: accepted, snoozed and turned-down proposals, and agents' requests. */
export function DecisionHistory() {
  const agentName = useAgentNames()
  const proposals = useQuery({
    queryKey: ['proposals', 'all', 'decided_at'],
    // Latest decisions first, so an old proposal decided today is in the first page
    queryFn: () => api.listProposalsByStatus('all', 200, 'decided_at'),
  })
  const approvals = useQuery({ queryKey: ['approvals', 'decided'], queryFn: api.listDecidedApprovals })

  const rows = useMemo(
    () =>
      [...proposalRows(proposals.data ?? [], agentName), ...approvalRows(approvals.data ?? [], agentName)]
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
      <EmptyState title="No decisions yet" action={<FullAuditLogLink className="text-[13px]" />}>
        What you accept, snooze or turn down here is listed with who decided it and when.
      </EmptyState>
    )
  }

  return (
    <div className="grid gap-2">
      <p className="m-0 text-xs text-text-3">
        Every decision on an agent&apos;s proposal or request, newest first{rows.length === ROWS ? `; the latest ${ROWS}` : ''}. <FullAuditLogLink />
      </p>
      <ul aria-label="Decision history" className="m-0 list-none rounded-token border border-line bg-surface p-0">
        {rows.map(r => (
          <li
            key={r.key}
            className="grid grid-cols-1 gap-x-4 gap-y-1 border-b border-line px-4 py-2.5 last:border-b-0 sm:grid-cols-[minmax(0,1fr)_220px_auto]"
          >
            <div className="min-w-0">
              <b className="block break-words text-[13px] font-medium text-text">{r.title}</b>
              <span className="text-[12.5px] text-text-2">{r.detail}</span>
            </div>
            <div className="text-[12.5px] sm:text-right">
              <span className="block font-medium text-text">{r.outcome}</span>
              {r.note && <span className="block text-text-2">{r.note}</span>}
              <span className="text-text-3">
                {r.by ? `by ${r.by} · ` : ''}
                {formatWhen(r.at)}
              </span>
            </div>
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 sm:justify-end">{r.proposals && <RowActions proposals={r.proposals} />}</div>
          </li>
        ))}
      </ul>
    </div>
  )
}

/** Open SLO for what an accept created; Bring back or Allow again for what wasn't accepted. */
function RowActions({ proposals }: { proposals: SloProposalInfo[] }) {
  const qc = useQueryClient()
  const agentName = useAgentNames()
  const [busy, setBusy] = useState(false)
  const first = proposals[0]!

  // Closed without a decision: the API won't bring it back.
  if (first.status === 'expired') return null

  if (first.status === 'approved') {
    const made = proposals.filter((p): p is SloProposalInfo & { slo_id: string } => !!p.slo_id)
    return (
      <>
        {made.map(p => (
          <Link key={p.id} to={`/slos/${encodeURIComponent(p.slo_id)}`} className="text-[13px] text-accent-text hover:underline">
            {made.length === 1 ? 'Open SLO' : `${TYPE_NAME[p.slo_type] ?? p.slo_type} SLO`}
          </Link>
        ))}
      </>
    )
  }

  const label: ReactNode = first.status === 'snoozed' ? 'Bring back' : 'Allow again'
  const restore = async () => {
    setBusy(true)
    const results = await Promise.allSettled(proposals.map(p => api.restoreProposal(p.id)))
    setBusy(false)
    void qc.invalidateQueries({ queryKey: ['proposals'] })
    void qc.invalidateQueries({ queryKey: ['audit'] })
    const where = opLabel({ service: first.service_name, operation: first.operation_name })
    // The API's 409: someone else brought it back, or it was accepted, first
    const alreadyBack = (r: PromiseSettledResult<unknown>) =>
      r.status === 'rejected' && r.reason instanceof Error && /^Proposal is (pending|approved)$/.test(r.reason.message)
    const back = proposals.filter((_, i) => results[i]!.status === 'fulfilled')
    const already = proposals.filter((_, i) => alreadyBack(results[i]!))
    const failed = proposals.filter((_, i) => results[i]!.status === 'rejected' && !alreadyBack(results[i]!))
    const firstError = results.find(r => r.status === 'rejected' && !alreadyBack(r)) as PromiseRejectedResult | undefined
    const error = firstError?.reason instanceof Error ? firstError.reason.message : undefined
    // What the restore route does: pending at once; the agent re-checks it on its next run
    const recheck = `The ${agentName(first.agent_id)} re-checks it against the latest data on its next run.`
    const notes = [
      already.length && `${targetsPhrase(already)} ${already.length === 1 ? 'was' : 'were'} already back in the queue, or accepted.`,
      failed.length && `Couldn't bring back ${targetsPhrase(failed)}${error ? `: ${error}` : ''}.`,
    ].filter(Boolean)

    if (back.length) toastDone(`Back in the queue: ${where}`, { detail: notes.length ? notes.join(' ') : recheck })
    else if (!failed.length) toastFailed(`${where} is already back in the queue, or accepted`, 'Nothing changed here.')
    else toastFailed(`Couldn't bring back ${where}`, notes.join(' '))
  }
  return (
    <Button size="sm" write disabled={busy} onClick={() => void restore()}>
      {label}
    </Button>
  )
}
