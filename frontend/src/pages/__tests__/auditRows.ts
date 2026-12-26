import type { AuditEntryInfo } from '../../api/client'

// Rows as GET /api/audit returns them for each way an action can end, written by the Error Budget agent,
// the approval workflow and the audit logger (backend tests/test_audit_row_labels.py writes the same).

/** When every row here was written. A test that reads them as today's sets the clock to it, so it passes on any day. */
export const ROWS_WRITTEN_AT = '2026-11-04T09:40:00Z'
const ENDED = 'Nothing lifted: the freeze on checkout had already ended.'

/** A person's approve or reject decision is their own row, filed under the agent that asked. */
const PRIYA = { actor_kind: 'person', actor: 'priya', actor_label: 'priya' } as const

function row(over: Partial<AuditEntryInfo> & Pick<AuditEntryInfo, 'id'>): AuditEntryInfo {
  return {
    agent_id: 'error-budget-agent',
    action_type: 'lift_deploy_freeze',
    description: 'Lift the deployment freeze on checkout?',
    status: 'executed',
    timestamp: ROWS_WRITTEN_AT,
    actor_kind: 'agent',
    actor: 'error-budget-agent',
    actor_label: 'Error Budget agent',
    outcome: 'executed',
    outcome_detail: null,
    service: 'checkout',
    operation: null,
    routine: false,
    approved_by: null,
    input_data: { service: 'checkout', freeze_id: 'f1' },
    output_data: {},
    ...over,
  }
}

/** One ask to lift a freeze, three ways: asked; approved once the freeze had ended; rejected. Newest first. */
export const ONE_ASK_THREE_WAYS: AuditEntryInfo[] = [
  row({
    id: 'rejected', ...PRIYA, status: 'rejected', action_label: 'Rejected a request to lift a freeze', outcome: 'denied', outcome_detail: 'Rejected by priya',
    description: 'Rejected by priya: Lift the deployment freeze on checkout?', input_data: { service: 'checkout', freeze_id: 'f2' },
    output_data: { approval_id: 'ap-2', comment: '', execution_status: null, execution_result: null },
  }),
  row({
    id: 'approved', ...PRIYA, status: 'approved', action_label: 'Approved a request to lift a freeze', approved_by: 'priya',
    description: 'Approved by priya: Lift the deployment freeze on checkout?',
    output_data: { approval_id: 'ap-1', comment: '', run_logged: true, execution_status: 'failed', execution_result: ENDED },
  }),
  row({
    id: 'tried', status: 'failed', action_label: 'Tried to lift a freeze', outcome: 'failed', outcome_detail: ENDED,
    output_data: { service: 'checkout', freeze_active: false, result: ENDED },
  }),
  row({ id: 'asked', status: 'pending_approval', action_label: 'Asked to lift a freeze', outcome: 'pending', outcome_detail: 'Waiting for approval' }),
]

/** An approved lift that lifted: the person's row and the run's, both Done. */
export const LIFTED: AuditEntryInfo[] = [
  row({
    id: 'approved-lifted', ...PRIYA, status: 'approved', action_label: 'Approved a request to lift a freeze', approved_by: 'priya',
    description: 'Approved by priya: Lift the deployment freeze on checkout?',
    output_data: { approval_id: 'ap-3', comment: '', run_logged: true, execution_status: 'executed', execution_result: 'Deployment freeze lifted on checkout' },
  }),
  row({
    id: 'lifted', action_label: 'Lifted a freeze', approved_by: 'priya', description: 'Lifted the deployment freeze on checkout: approved by priya.',
    output_data: { service: 'checkout', freeze_active: false },
  }),
]

/** A run that errored; an approval whose run wrote no row; record-only; an action nobody labelled. */
export const OTHER_ENDINGS: AuditEntryInfo[] = [
  row({
    id: 'errored', action_type: 'lift_deployment_freeze', status: 'failed', action_label: 'Tried to lift a freeze', outcome: 'failed',
    outcome_detail: 'The action failed', description: 'Lift the deployment freeze on checkout', input_data: { service: 'checkout' }, output_data: { result: 'The action failed' },
  }),
  row({
    id: 'no-run-row', ...PRIYA, agent_id: 'stopped-agent', action_type: 'create_slo', status: 'approved',
    action_label: 'Approved a request to create an SLO', outcome: 'failed', outcome_detail: "stopped-agent isn't running, so the action wasn't carried out",
    approved_by: 'priya', description: 'Approved by priya: Create an SLO for checkout', input_data: { service: 'checkout' },
    output_data: { approval_id: 'ap-4', comment: '', run_logged: false, execution_status: 'failed', execution_result: "stopped-agent isn't running, so the action wasn't carried out" },
  }),
  row({
    id: 'recorded', status: 'skipped', action_label: 'Would have lifted a freeze', outcome: 'skipped', input_data: { service: 'checkout' },
    output_data: { action_id: 'a1', result: "Recorded only: the agent's policy is record-only, so nothing was done" },
  }),
  row({
    id: 'unlabelled', agent_id: 'quiet-agent', actor: 'quiet-agent', actor_label: 'Quiet agent', action_type: 'rotate_keys', status: 'failed',
    action_label: 'Tried to: rotate keys', outcome: 'failed', outcome_detail: 'Service not found', description: "Rotate checkout's keys",
    service: null, input_data: {}, output_data: { result: 'Service not found' },
  }),
]

/** Refused by policy, newest first: a type on the deny list (the SLO agent's), and an override on the Error Budget agent's lift. */
export const POLICY_REFUSED: AuditEntryInfo[] = [
  row({
    id: 'denied-unlabelled', agent_id: 'slo-agent', actor: 'slo-agent', actor_label: 'SLO agent', action_type: 'delete_service', status: 'denied',
    action_label: 'Tried to: delete service', outcome: 'denied', outcome_detail: 'Denied by policy', description: 'Delete checkout', input_data: { service: 'checkout' },
  }),
  row({
    id: 'denied', status: 'denied', action_label: 'Tried to lift a freeze', outcome: 'denied', outcome_detail: 'Denied by policy', input_data: { service: 'checkout' },
  }),
]

/** Stored before a decision row was the person's own, under the agent that asked; read now. Newest first. */
export const STORED_AS_THE_AGENTS: AuditEntryInfo[] = [
  row({
    id: 'old-rejected', status: 'rejected', action_label: 'Rejected a request to lift a freeze', outcome: 'denied', outcome_detail: 'Rejected by priya',
    description: 'Rejected by priya: Lift the deployment freeze on checkout?', input_data: { service: 'checkout', freeze_id: 'f2' },
    output_data: { approval_id: 'ap-5', comment: '', execution_status: null, execution_result: null },
  }),
  row({
    id: 'old-approved', ...PRIYA, status: 'approved', action_label: 'Approved a request to lift a freeze', outcome_detail: 'Approved by priya', approved_by: 'priya',
    description: 'Approved by priya: Lift the deployment freeze on checkout?',
    output_data: { approval_id: 'ap-6', comment: '', run_logged: true, execution_status: 'executed', execution_result: 'Deployment freeze lifted on checkout' },
  }),
]

const SLO_AGENT = { agent_id: 'slo-agent', actor: 'slo-agent', actor_label: 'SLO agent' } as const
const RECORDED = { action_id: 'a2', result: "Recorded only: the agent's policy is record-only, so nothing was done" }
const TOO_FEW_HOURS = "it has too few hours with requests to tell its normal p99 from a slow start. It'll be looked at again once it has 5 hours with requests in the last 14 days."
const STOPPED_SERVING = 'it served no requests in the last 7 days, so there is nothing to base a target on.'
/** The SLO agent's latency wait on checkout · POST /pay: a skip_slo_proposal with its hourly_readings (audit_facts.is_latency_wait). */
const WAIT = {
  ...SLO_AGENT, action_type: 'skip_slo_proposal', action_label: 'Waiting to propose a latency SLO', operation: 'POST /pay',
  description: `No latency SLO proposed for POST /pay on checkout: ${TOO_FEW_HOURS}`,
  input_data: { service: 'checkout', operation: 'POST /pay', target: null, slo_type: 'latency', hourly_readings: 0, reason: TOO_FEW_HOURS },
} as const

/**
 * The SLO agent's rows as GET /api/audit returns them (the head backend's own answers), newest first: a latency wait
 * only recorded under record-only, then done under a policy that acts; a skip that isn't a wait and a proposal, each
 * only recorded; a wait a policy rule refused; and one that failed with no words on why (outcome_detail null).
 */
export const LATENCY_WAITS: AuditEntryInfo[] = [
  row({ id: 'wait-recorded', ...WAIT, status: 'skipped', outcome: 'skipped', output_data: RECORDED }),
  row({ id: 'wait-done', ...WAIT, input_data: { ...WAIT.input_data, hourly_readings: 2 }, output_data: { action_id: 'a3' } }),
  row({
    id: 'skip-recorded', ...SLO_AGENT, action_type: 'skip_slo_proposal', status: 'skipped', action_label: 'Would have skipped proposing an SLO',
    outcome: 'skipped', operation: 'POST /pay', description: `No latency SLO proposed for POST /pay on checkout: ${STOPPED_SERVING}`,
    input_data: { service: 'checkout', operation: 'POST /pay', target: null, slo_type: 'latency', reason: STOPPED_SERVING }, output_data: RECORDED,
  }),
  row({
    id: 'proposal-recorded', ...SLO_AGENT, action_type: 'propose_slo', status: 'skipped', action_label: 'Would have proposed an SLO', outcome: 'skipped',
    operation: 'POST /cart', service: 'storefront', description: 'Propose availability SLO for POST /cart on storefront: 99.9% availability (baseline: 100.00%)',
    input_data: { service: 'storefront', operation: 'POST /cart', slo_type: 'availability', target: 0.999 }, output_data: RECORDED,
  }),
  row({
    id: 'wait-denied', ...WAIT, status: 'denied', action_label: 'Tried to skip proposing an SLO', outcome: 'denied', outcome_detail: 'Denied by policy',
  }),
  row({ id: 'wait-failed', ...WAIT, status: 'failed', action_label: 'Tried to skip proposing an SLO', outcome: 'failed', output_data: {} }),
]
