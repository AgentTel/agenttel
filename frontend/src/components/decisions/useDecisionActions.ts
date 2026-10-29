import { useMemo } from 'react'
import { useQueryClient, type QueryClient } from '@tanstack/react-query'
import { api, type SloProposalInfo } from '../../api/client'
import { formatTarget, formatWhen } from '../../lib/format'
import { decide, DecisionFailed } from './held'
import { useAgentNames, type ApprovalItem, type ProposalItem } from './useDecisionQueue'

/**
 * Every decision goes out with keepalive: one sent as the tab closes (`pagehide`)
 * still reaches the server instead of being cancelled with the page.
 */
export const SEND: RequestInit = { keepalive: true }

/** "Not now" on a proposal (M2). */
export const SNOOZE_DAYS = 7

/** What the person typed in Change target, by proposal id, in the API's units. */
export type TargetChanges = Record<string, number>

export function opLabel(item: Pick<ProposalItem, 'service' | 'operation'>) {
  return item.operation ? `${item.service} · ${item.operation}` : item.service
}

export function sloCount(n: number) {
  return `${n} SLO${n === 1 ? '' : 's'}`
}

/** "99.9% succeed, p99 under 725 ms": the targets as a short phrase. */
export function targetsPhrase(proposals: SloProposalInfo[], changes: TargetChanges = {}) {
  return proposals
    .map(p => {
      const target = formatTarget(p.slo_type, changes[p.id] ?? p.proposed_target)
      return p.slo_type === 'availability' ? `${target} succeed` : `p99 under ${target}`
    })
    .join(', ')
}

/** Refreshes what a decision changed; waits for the queue itself, so a sent card doesn't flash back. */
function refresh(qc: QueryClient, queue: string, others: string[]) {
  others.forEach(key => void qc.invalidateQueries({ queryKey: [key] }))
  return qc.invalidateQueries({ queryKey: [queue] })
}

async function acceptAll(proposals: SloProposalInfo[], changes: TargetChanges) {
  // One at a time per card, so a failure leaves the rest waiting rather than half-made
  for (const p of proposals) {
    const target = changes[p.id]
    if (target != null && target !== p.proposed_target) await api.updateProposal(p.id, target, SEND)
    await api.acceptProposal(p.id, SEND)
  }
}

/**
 * The verbs on a decision card, the same everywhere the queue is shown: Accept,
 * Change target, Not now (Ask again in 7 days, or Don't propose this again), and
 * Approve or Reject an agent's request. Each one takes the card out of the queue
 * with Undo; the person's decision reaches the audit log as theirs once it's sent.
 */
export function useDecisionActions() {
  const qc = useQueryClient()
  const agentName = useAgentNames()

  return useMemo(() => {
    const proposalsDone = () => refresh(qc, 'proposals', ['slos', 'services', 'agent-insights', 'audit'])
    const approvalsDone = () => refresh(qc, 'approvals', ['agents', 'slos', 'audit'])

    return {
      accept(item: ProposalItem, changes: TargetChanges = {}) {
        const n = item.proposals.length
        const changed = Object.keys(changes).length > 0
        decide({
          ids: item.proposals.map(p => p.id),
          run: () => acceptAll(item.proposals, changes).finally(proposalsDone),
          done: changed
            ? `Created ${sloCount(n)} for ${opLabel(item)}: ${targetsPhrase(item.proposals, changes)}.`
            : `Created ${sloCount(n)} for ${opLabel(item)}.`,
          failed: `Couldn't create the SLOs for ${opLabel(item)}`,
        })
      },

      acceptMany(items: ProposalItem[]) {
        const proposals = items.flatMap(i => i.proposals)
        decide({
          ids: proposals.map(p => p.id),
          run: () =>
            Promise.allSettled(items.map(i => acceptAll(i.proposals, {})))
              .then(results => {
                const failed = results.filter(r => r.status === 'rejected').length
                if (failed) throw new Error(`${failed} of ${items.length} operations are still waiting.`)
              })
              .finally(proposalsDone),
          done: `Created ${sloCount(proposals.length)} on ${items.length} operation${items.length === 1 ? '' : 's'}.`,
          failed: "Couldn't create every SLO",
        })
      },

      snooze(item: ProposalItem) {
        const until = new Date(Date.now() + SNOOZE_DAYS * 86_400_000).toISOString()
        decide({
          ids: item.proposals.map(p => p.id),
          run: () =>
            Promise.all(item.proposals.map(p => api.snoozeProposal(p.id, SNOOZE_DAYS, SEND)))
              .then(() => undefined)
              .finally(proposalsDone),
          done: `Snoozed until ${formatWhen(until)}.`,
          detail: `The ${agentName(item.agentId)} asks again then, with the targets re-checked.`,
          failed: `Couldn't snooze the proposals for ${opLabel(item)}`,
        })
      },

      dismiss(item: ProposalItem) {
        decide({
          ids: item.proposals.map(p => p.id),
          run: () =>
            Promise.all(item.proposals.map(p => api.dismissProposal(p.id, SEND)))
              .then(() => undefined)
              .finally(proposalsDone),
          done: `The ${agentName(item.agentId)} won't propose these SLOs for ${opLabel(item)} again.`,
          detail: 'You can still create one by hand.',
          failed: `Couldn't turn down the proposals for ${opLabel(item)}`,
        })
      },

      approve(item: ApprovalItem) {
        const { approval } = item
        decide({
          ids: [approval.id],
          run: () =>
            api
              .resolveApproval(approval.id, true, undefined, SEND)
              .then(result => {
                // Approved, but the action didn't run: say so, with the reason
                if (result.execution_status === 'failed') {
                  throw new DecisionFailed(
                    `Approved, but the ${agentName(item.agentId)} couldn't do it`,
                    result.execution_result || undefined,
                  )
                }
              })
              .finally(approvalsDone),
          done: `Approved: ${approval.description}`,
          failed: "Couldn't approve the request",
        })
      },

      reject(item: ApprovalItem) {
        const { approval } = item
        decide({
          ids: [approval.id],
          run: () =>
            api
              .resolveApproval(approval.id, false, undefined, SEND)
              .then(() => undefined)
              .finally(approvalsDone),
          done: `Rejected: ${approval.description}`,
          detail: `The ${agentName(item.agentId)} won't do this.`,
          failed: "Couldn't reject the request",
        })
      },
    }
  }, [qc, agentName])
}
