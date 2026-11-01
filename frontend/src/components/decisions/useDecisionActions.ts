import { useMemo } from 'react'
import { useQueryClient, type QueryClient } from '@tanstack/react-query'
import { AccessError, api, type SloProposalInfo } from '../../api/client'
import { formatTarget, formatWhen } from '../../lib/format'
import { previewStatementShort } from '../slo/sloForm'
import { decide, DecisionFailed } from './held'
import { useAgentNames, type ApprovalItem, type ProposalItem } from './useDecisionQueue'

/**
 * Every decision goes out with keepalive: one sent as the tab closes (`pagehide`)
 * still reaches the server instead of being cancelled with the page.
 */
export const SEND: RequestInit = { keepalive: true }

/** "Not now" on a proposal (M2). */
export const SNOOZE_DAYS = 7

/** What the person typed in Change target, by proposal id, in the API's units: only what they changed. */
export type TargetChanges = Record<string, { target?: number; objective?: number }>

/** What a card does once its decision is taken, and after Undo puts it back. */
export interface DecideHooks {
  onUndo?: () => void
}

export function opLabel(item: Pick<ProposalItem, 'service' | 'operation'>) {
  return item.operation ? `${item.service} · ${item.operation}` : item.service
}

export function sloCount(n: number) {
  return `${n} SLO${n === 1 ? '' : 's'}`
}

/** "99.9% succeed", "99% under 725 ms": one target as a short phrase. */
function targetPhrase(p: SloProposalInfo, changes: TargetChanges = {}) {
  const changed = changes[p.id]
  if (p.slo_type === 'availability') return `${formatTarget('availability', changed?.target ?? p.proposed_target)} succeed`
  return changed ? previewStatementShort('latency', changed.target ?? p.proposed_target, changed.objective ?? p.objective) : p.statement_short
}

/** "99.9% succeed, 99% under 725 ms": the targets as a short phrase. */
export function targetsPhrase(proposals: SloProposalInfo[], changes: TargetChanges = {}) {
  return proposals.map(p => targetPhrase(p, changes)).join(', ')
}

/** Refreshes what a decision changed; waits for the queue itself, so a sent card doesn't flash back. */
function refresh(qc: QueryClient, queue: string, others: string[]) {
  others.forEach(key => void qc.invalidateQueries({ queryKey: [key] }))
  return qc.invalidateQueries({ queryKey: [queue] })
}

/**
 * Accepts each proposal in one request, a changed target included, every request in
 * the same tick: a page that's closing sends nothing after its first round.
 */
function acceptEach(proposals: SloProposalInfo[], changes: TargetChanges) {
  return Promise.allSettled(
    proposals.map(p => api.acceptProposal(p.id, changes[p.id], SEND)),
  )
}

/** Someone decided it first: the API answers 400 "Proposal is approved" (or rejected, snoozed). */
function decidedAs(err: unknown): string | null {
  const match = err instanceof Error ? /^Proposal is (approved|rejected|snoozed)$/.exec(err.message) : null
  if (!match) return null
  return { approved: 'accepted', rejected: 'turned down', snoozed: 'snoozed' }[match[1] as 'approved' | 'rejected' | 'snoozed']
}

/** Snooze and dismiss: a proposal someone already decided says so, not "Proposal is approved". */
function alreadyDecided(where: string) {
  return (err: unknown): never => {
    const already = decidedAs(err)
    if (already) throw new DecisionFailed(`Someone already decided this${where}`, `It was ${already} first, so nothing changed.`)
    throw err
  }
}

/**
 * Says what was created when some failed. When none was, a refusal or "someone
 * decided it first" reads as itself; anything else is rethrown for the card's headline.
 */
function partial(results: PromiseSettledResult<unknown>[], proposals: SloProposalInfo[], where: string, changes: TargetChanges = {}) {
  const failed = proposals.filter((_, i) => results[i]!.status === 'rejected')
  if (!failed.length) return
  const first = (results.find(r => r.status === 'rejected') as PromiseRejectedResult).reason
  if (first instanceof AccessError) throw first
  const already = decidedAs(first)
  if (failed.length === proposals.length) {
    if (already) throw new DecisionFailed(`Someone already decided this${where}`, `It was ${already} first, so nothing changed.`)
    throw first
  }
  const reason = already ? `: someone already ${already === 'accepted' ? 'accepted' : 'decided'} it` : first instanceof Error && first.message ? `: ${first.message}` : ''
  throw new DecisionFailed(
    `Created ${proposals.length - failed.length} of ${sloCount(proposals.length)}${where}`,
    `Couldn't create ${failed.map(p => targetPhrase(p, changes)).join(', ')}${reason}`,
  )
}

/**
 * The verbs on a decision card, the same everywhere the queue is shown: Accept,
 * Change target, Not now (Ask again in 7 days, or Don't propose this again), and
 * Approve or Reject an agent's request. Each one takes the card out of the queue
 * with Undo and says whether it did: a repeat within a moment is ignored. The
 * person's decision reaches the audit log as theirs once it's sent.
 */
export function useDecisionActions() {
  const qc = useQueryClient()
  const agentName = useAgentNames()

  return useMemo(() => {
    const proposalsDone = () =>
      refresh(qc, 'proposals', ['slos', 'slos-paginated', 'slo-proposals', 'services', 'agent-insights', 'audit'])
    // A freeze decision changes the Error Budget agent's answer: its insights too
    const approvalsDone = () => refresh(qc, 'approvals', ['agents', 'agent-insights', 'slos', 'slos-paginated', 'audit'])

    return {
      accept(item: ProposalItem, changes: TargetChanges = {}, hooks: DecideHooks = {}) {
        const n = item.proposals.length
        const changed = Object.keys(changes).length > 0
        return decide({
          ids: item.proposals.map(p => p.id),
          run: () =>
            acceptEach(item.proposals, changes)
              .then(results => partial(results, item.proposals, ` for ${opLabel(item)}`, changes))
              .finally(proposalsDone),
          done: changed
            ? `Created ${sloCount(n)} for ${opLabel(item)}: ${targetsPhrase(item.proposals, changes)}.`
            : `Created ${sloCount(n)} for ${opLabel(item)}.`,
          failed: `Couldn't create the SLOs for ${opLabel(item)}`,
          onUndo: hooks.onUndo,
        })
      },

      acceptMany(items: ProposalItem[]) {
        const proposals = items.flatMap(i => i.proposals)
        return decide({
          ids: proposals.map(p => p.id),
          run: () =>
            acceptEach(proposals, {})
              .then(results => partial(results, proposals, ''))
              .finally(proposalsDone),
          done: `Created ${sloCount(proposals.length)} on ${items.length} operation${items.length === 1 ? '' : 's'}.`,
          failed: "Couldn't create the SLOs",
        })
      },

      snooze(item: ProposalItem, hooks: DecideHooks = {}) {
        const until = new Date(Date.now() + SNOOZE_DAYS * 86_400_000).toISOString()
        return decide({
          ids: item.proposals.map(p => p.id),
          run: () =>
            Promise.all(item.proposals.map(p => api.snoozeProposal(p.id, SNOOZE_DAYS, SEND)))
              .then(() => undefined, alreadyDecided(` for ${opLabel(item)}`))
              .finally(proposalsDone),
          done: `Snoozed until ${formatWhen(until)}.`,
          detail: `The ${agentName(item.agentId)} asks again then, with the targets re-checked.`,
          failed: `Couldn't snooze the proposals for ${opLabel(item)}`,
          onUndo: hooks.onUndo,
        })
      },

      dismiss(item: ProposalItem, hooks: DecideHooks = {}) {
        return decide({
          ids: item.proposals.map(p => p.id),
          run: () =>
            Promise.all(item.proposals.map(p => api.dismissProposal(p.id, SEND)))
              .then(() => undefined, alreadyDecided(` for ${opLabel(item)}`))
              .finally(proposalsDone),
          done: `The ${agentName(item.agentId)} won't propose these SLOs for ${opLabel(item)} again.`,
          detail: 'You can still create one by hand.',
          failed: `Couldn't turn down the proposals for ${opLabel(item)}`,
          onUndo: hooks.onUndo,
        })
      },

      approve(item: ApprovalItem, hooks: DecideHooks = {}) {
        const { approval } = item
        return decide({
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
          onUndo: hooks.onUndo,
        })
      },

      reject(item: ApprovalItem, hooks: DecideHooks = {}) {
        const { approval } = item
        return decide({
          ids: [approval.id],
          run: () =>
            api
              .resolveApproval(approval.id, false, undefined, SEND)
              .then(() => undefined)
              .finally(approvalsDone),
          done: `Rejected: ${approval.description}`,
          detail: `The ${agentName(item.agentId)} won't do this.`,
          failed: "Couldn't reject the request",
          onUndo: hooks.onUndo,
        })
      },
    }
  }, [qc, agentName])
}
