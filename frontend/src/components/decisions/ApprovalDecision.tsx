import type { ReactNode } from 'react'
import { SERVICE_WIDE_ACTIONS } from '../../api/client'
import { formatRelativeTime, formatWhen } from '../../lib/format'
import { AgentMarkdown } from '../AgentMarkdown'
import { DecisionCard } from '@/ui/DecisionCard'
import { WordedBy } from '@/ui/WordedBy'
import type { DecisionItemProps } from './ProposalDecision'
import { useDecisionActions } from './useDecisionActions'
import { approvalService, useAgentNames, type ApprovalItem } from './useDecisionQueue'

/** "freeze_deploys" → "Freeze deploys": the action's own name, readable. */
function actionName(actionType: string) {
  const words = actionType.replace(/[_-]+/g, ' ').trim()
  return words.charAt(0).toUpperCase() + words.slice(1)
}

/**
 * Params kept for the agent's own bookkeeping, not for the person deciding: what a freeze recorded of
 * what each SLO counted, and which freeze a lift is about. The "Why" row says what they mean. A freeze's
 * or budget warning's slo_id too (SERVICE_WIDE_ACTIONS): it only places its rows on an SLO's drill-down.
 * And the note a person's freeze or lift through the chat's tool keeps of the reason they gave, for its
 * rows on an SLO's drill-down: the reason row shows it already. And a proposal's agent_target, the agent's
 * own target beside the model's, which only its re-check reads. And how much of its window the budget it
 * was decided on covers (budget_span), which its notices say after the budget left. And how long a burn alert
 * takes to clear (clears_within_minutes), which its notice gives as a time.
 */
const NOT_SHOWN = new Set([
  'sli_sets', 'recorded_sli_sets', 'freeze_id', 'note', 'agent_target', 'budget_span', 'clears_within_minutes',
])

function shown(actionType: string, key: string) {
  return !NOT_SHOWN.has(key) && !(key === 'slo_id' && SERVICE_WIDE_ACTIONS.has(actionType))
}

function paramValue(value: unknown): string {
  if (value == null) return '—'
  if (typeof value === 'object') return JSON.stringify(value)
  return String(value)
}

/** An agent asking to act. Approve runs the action once; Reject means it won't. */
export function ApprovalDecision({ item, onDecided, onRestored, as }: { item: ApprovalItem } & DecisionItemProps) {
  const raw = useDecisionActions()
  const hooks = { onUndo: onRestored }
  const then = (taken: boolean) => {
    if (taken) onDecided?.()
  }
  const actions = {
    approve: (i: ApprovalItem) => then(raw.approve(i, hooks)),
    reject: (i: ApprovalItem) => then(raw.reject(i, hooks)),
  }
  const agentName = useAgentNames()
  const { approval } = item
  const service = approvalService(approval)
  const incident = approval.incident_id || approval.related_incident_id

  const evidence: { term: string; detail: ReactNode }[] = [
    { term: 'Action', detail: actionName(approval.action_type) },
    { term: 'Asked', detail: formatWhen(approval.created_at) },
  ]
  if (approval.reasoning) {
    evidence.push({ term: 'Why', detail: <AgentMarkdown className="[&_p]:text-[12.5px] [&_p]:text-text-2">{approval.reasoning}</AgentMarkdown> })
  }
  for (const [key, value] of Object.entries(approval.params ?? {})) {
    if (!shown(approval.action_type, key)) continue
    evidence.push({ term: key, detail: <span className="break-all font-mono text-xs">{paramValue(value)}</span> })
  }

  const meta = (
    <>
      {approval.risk_level} risk · asked {formatRelativeTime(approval.created_at)}
      {service && <> · {service}</>}
      {incident && <> · linked to an incident</>}
      {approval.worded_by && <> · <WordedBy by={approval.worded_by} /></>}
    </>
  )

  return (
    <DecisionCard
      as={as}
      agent={agentName(item.agentId)}
      meta={meta}
      title={approval.description}
      evidence={evidence}
      // Approving takes the role the action itself needs; rejecting any of them, an operator
      accept={{ label: 'Approve', write: approval.approver_role, onClick: () => actions.approve(item) }}
      // Reject is final, so it's a button of its own, not under "Not now". Requests have no
      // snooze in the API yet, so there's no "Not now" for them.
      secondary={{ label: 'Reject', onClick: () => actions.reject(item) }}
    />
  )
}
