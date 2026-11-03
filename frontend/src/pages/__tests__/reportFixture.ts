import type { AuditSummary, AuditSummaryGroup, Deployment, ReportDay, ReportResponse, ReportService, ReportSlo } from '../../api/client';

// An example: now is 27 Oct 2026, 14:29 UTC, and the store's
// history starts on 22 Oct at 01:05.

export const NOW = new Date(Date.UTC(2026, 9, 27, 14, 29));

const d = (status: ReportDay['status'], warming_up = false): ReportDay => ({ status, warming_up });

export function reportSlo(over: Partial<ReportSlo>): ReportSlo {
  return {
    slo_id: 'slo-1', service: 'checkout', operation: 'POST /payments', type: 'availability',
    target: 0.999, objective: 0.999, threshold_ms: null, statement: '99.9% availability', statement_short: '99.9%',
    window_days: 30, created_at: '2026-10-01T10:00:00Z', result: 'met',
    requests: 1204331, errors: 1033, bad: 1033, sli: 0.999142, p99_ms: null,
    budget_used_in_range: 0.8577, budget_left_now: 0.1423,
    status_now: 'healthy', status_since: '2026-10-23T01:10:00Z', status_reason: 'within_target',
    burn_rate_now: 0.2, p99_ms_now: null, warming_up_until: null, quiet_since: null,
    days: [d('no_data'), d('no_data'), d('healthy', true), d('healthy', true), d('healthy'), d('healthy'), d('healthy'), d('healthy')],
    note: null,
    removed_at: null,
    ...over,
  };
}

export function reportService(over: Partial<ReportService>): ReportService {
  return {
    name: 'checkout', status: 'healthy', status_since: '2026-10-24T09:30:00Z',
    from: '2026-10-20T14:29:00Z', to: '2026-10-27T14:29:00Z', window: null,
    requests_per_second: 37.6, error_rate: 0.0007, p50_ms: 41, p99_ms: 498,
    slo_counts: { healthy: 1 }, pending_proposals: 0,
    first_seen: '2026-10-01T09:00:00Z', last_seen: '2026-10-27T14:28:59Z', quiet_since: null,
    slo_results: { met: 1, missed: 0, warming_up: 0, no_data: 0 },
    ...over,
  };
}

export const SEARCH_Q = reportSlo({
  slo_id: 'slo-search', service: 'search', operation: 'GET /q', type: 'latency', target: 300,
  objective: 0.99, threshold_ms: 300, statement: '99% of requests under 300 ms', statement_short: '99% under 300 ms',
  result: 'missed', requests: 2412880, errors: null, bad: 53083, sli: 0.978, sli_now: 0.972, p99_ms: 455.2,
  budget_used_in_range: 1.8, budget_left_now: 0, status_now: 'breached', status_since: '2026-10-26T12:10:00Z',
  status_reason: 'budget_spent', burn_rate_now: 2.13, p99_ms_now: 640,
  days: [d('no_data'), d('no_data'), d('healthy'), d('healthy'), d('healthy'), d('healthy'), d('at_risk'), d('breached')],
});

export const PAYMENTS = reportSlo({
  slo_id: 'slo-payments', status_now: 'at_risk', status_since: '2026-10-27T13:42:00Z', status_reason: 'alert_firing', burn_rate_now: 6.4,
});

export const STOCK = reportSlo({
  slo_id: 'slo-stock', service: 'inventory', operation: 'GET /stock', target: 0.995, requests: 40722, errors: 24, sli: 0.999411,
  budget_used_in_range: 0.1179, budget_left_now: 0.8821, quiet_since: '2026-10-24T18:02:11Z',
  note: { code: 'no_requests_after', at: '2026-10-24T18:02:11Z' },
});

export const ME = reportSlo({
  slo_id: 'slo-me', service: 'accounts', operation: 'GET /me', type: 'latency', target: 46, created_at: '2026-10-27T09:12:00Z',
  objective: 0.99, threshold_ms: 46, statement: '99% of requests under 46 ms', statement_short: '99% under 46 ms',
  result: 'warming_up', requests: 7320, errors: null, bad: 40, sli: 0.9945, p99_ms: 41.2,
  budget_used_in_range: 0.55, budget_left_now: 0.45, status_now: 'warming_up', status_reason: 'warming_up',
  p99_ms_now: 47.8, warming_up_until: '2026-10-28T05:31:00Z',
  days: [d('no_data'), d('no_data'), d('no_data'), d('no_data'), d('no_data'), d('no_data'), d('no_data'), d('healthy', true)],
  note: { code: 'first_span', at: '2026-10-27T05:31:00Z' },
});

export function report(over: Partial<ReportResponse> = {}): ReportResponse {
  return {
    from: '2026-10-20T14:29:00Z',
    to: '2026-10-27T14:29:00Z',
    covered_from: '2026-10-22T01:05:00Z',
    days: ['2026-10-20', '2026-10-21', '2026-10-22', '2026-10-23', '2026-10-24', '2026-10-25', '2026-10-26', '2026-10-27'],
    summary: {
      slos: 4, met: 2, missed: 1,
      not_counted: [{ slo_id: 'slo-me', reason: 'warming_up' }],
      services: 4,
      pending_proposals: 3,
      pending_proposal_subjects: [
        { service: 'checkout', operation: 'POST /cart', type: 'availability', count: 1 },
        { service: 'fastapi-qa', operation: 'GET /items', type: 'availability', count: 1 },
        { service: 'fastapi-qa', operation: 'GET /items', type: 'latency', count: 1 },
      ],
      pending_approvals: 0,
      proposals: { made: 7, accepted: 4, waiting: 3, snoozed: 0, dismissed: 0 },
    },
    slos: [SEARCH_Q, PAYMENTS, STOCK, ME],
    services: [
      reportService({ name: 'search', status: 'breached', status_since: '2026-10-26T12:10:00Z', requests_per_second: 63.1, error_rate: 0.0002, p99_ms: 371, slo_counts: { breached: 1 }, slo_results: { met: 0, missed: 1, warming_up: 0, no_data: 0 } }),
      reportService({ name: 'checkout', status: 'at_risk', status_since: '2026-10-27T13:42:00Z', slo_counts: { at_risk: 1 } }),
      reportService({ name: 'inventory', quiet_since: '2026-10-24T18:02:11Z', last_seen: '2026-10-24T18:02:11Z', requests_per_second: 0.0848 }),
      reportService({ name: 'fastapi-qa', status: 'no_slo', slo_counts: {}, pending_proposals: 2, first_seen: '2026-10-25T15:58:00Z', slo_results: { met: 0, missed: 0, warming_up: 0, no_data: 0 } }),
    ],
    ...over,
  };
}

export function group(over: Partial<AuditSummaryGroup>): AuditSummaryGroup {
  return {
    actor_kind: 'agent', actor: 'slo-agent', actor_label: 'SLO agent', action_label: 'Raised a burn-rate alert',
    action_types: ['burn_rate_alert'], routine: false, count: 3,
    outcomes: { executed: 3, failed: 0, denied: 0 },
    approvals: { asked: 0, approved: 0, rejected: 0, waiting_now: 0, closed: 0 },
    subjects: [{ service: 'search', operation: 'GET /q' }, { service: 'checkout', operation: 'POST /payments' }],
    subjects_total: 2,
    ...over,
  };
}

export function audit(groups: AuditSummaryGroup[] = [], over: Partial<AuditSummary['meta']> = {}): AuditSummary {
  return {
    data: groups,
    meta: {
      from: '2026-10-20T14:29:00Z', to: '2026-10-27T14:29:00Z', routine_left_out: 343,
      agents: [
        { actor: 'slo-agent', actor_label: 'SLO agent', running: true },
        { actor: 'error-budget-agent', actor_label: 'Error Budget agent', running: true },
      ],
      ...over,
    },
  };
}

export const DEPLOYS: Deployment[] = [
  { id: 'd1', service: 'checkout', version: 'v2.3.1', previous_version: 'v2.3.0', deployed_at: '2026-10-26T10:00:00Z', source: 'api' },
  { id: 'd2', service: 'storefront', version: 'v1.9.0', previous_version: null, deployed_at: '2026-10-24T10:00:00Z', source: 'detected' },
];
