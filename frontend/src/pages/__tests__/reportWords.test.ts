import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import {
  coverageText, listOf, needsYou, noteText, plain, resultOverRange, resultValue, rowNoDataText, rowNote, serviceSlos, sloKind,
  sloName, spanLabel, statusNowNote, tally, verdict, whatTheyDid,
} from '../report/words';
import { CSV_HEADERS, csvFilename, csvRows, csvSafe, mdEscape, reportLink, reportMarkdown } from '../report/exports';
import type { ReportResponse, SloInfo } from '@/api/client';
import { DEPLOYS, ME, NOW, PAYMENTS, SEARCH_Q, STOCK, audit, group, report, reportService, reportSlo } from './reportFixture';

// The Report's sentences.

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(NOW);
});
afterEach(() => {
  vi.useRealTimers();
});

describe('names and dates', () => {
  it('names an SLO by service and operation, and a service-wide one by its service', () => {
    expect(sloName(PAYMENTS)).toBe('checkout · POST /payments');
    expect(sloName({ service: 'search', operation: null })).toBe('search');
    expect(sloKind(PAYMENTS)).toBe('Availability, 99.9%');
    expect(sloKind({ type: 'availability', target: 0.99999 })).toBe('Availability, 99.999%');
    expect(sloKind(SEARCH_Q)).toBe('Latency, 99% < 300 ms');
  });

  it('spans the UTC days the range touches; the end is exclusive', () => {
    expect(spanLabel('2026-10-20T14:29:00Z', '2026-10-27T14:29:00Z')).toBe('20 Oct – 27 Oct 2026');
    expect(spanLabel('2026-10-19T00:00:00Z', '2026-10-26T00:00:00Z')).toBe('19 Oct – 25 Oct 2026');
  });

  it('says how much data the range rests on, only when the history starts inside it', () => {
    expect(coverageText(report())?.text).toMatch(/^Based on 5 d 13 h of data, since 22 Oct$/);
    expect(coverageText(report({ covered_from: null }))).toBeNull();
  });

  // A span of data never says more than it holds
  it('rounds the data the range rests on down, at every unit', () => {
    const to = Date.parse('2026-10-27T14:29:00Z');
    const from = (minutes: number) => new Date(to - minutes * 60_000).toISOString();
    expect(coverageText(report({ covered_from: from(23 * 60 + 40) }))?.text).toBe('Based on 23 h of data, since 26 Oct');
    expect(coverageText(report({ covered_from: from((9 * 24 + 23) * 60 + 40) }))?.text).toBe('Based on 9 d 23 h of data, since 17 Oct');
    expect(coverageText(report({ covered_from: from(59 + 40 / 60) }))?.text).toBe('Based on 59 min of data, since 27 Oct');
  });

  it('lists a few names, then how many more', () => {
    expect(listOf(['a'])).toBe('a');
    expect(listOf(['a', 'b'])).toBe('a and b');
    expect(listOf(['a', 'b', 'c', 'd', 'e'])).toBe('a, b, c and 2 more');
  });
});

describe('verdict and tally', () => {
  it('counts met of measured and names what missed', () => {
    expect(plain(verdict(report()))).toBe('2 of 3 measured SLOs met their target. search · GET /q missed 99% < 300 ms (97.80%).');
    const missed = verdict(report()).find(p => p.text === 'search · GET /q');
    expect(missed?.tone).toBe('bad');
  });

  it('says when everything measured met its target', () => {
    const r = report({ slos: [PAYMENTS, STOCK, ME], summary: { ...report().summary, met: 2, missed: 0 } });
    expect(plain(verdict(r))).toBe('Both measured SLOs met their target.');
  });

  it('never counts warming-up or quiet SLOs as met or missed', () => {
    const r = report({
      slos: [ME],
      summary: { ...report().summary, slos: 2, met: 0, missed: 0, not_counted: [{ slo_id: 'a', reason: 'warming_up' }, { slo_id: 'b', reason: 'no_data' }] },
    });
    expect(plain(verdict(r))).toBe('None of the 2 SLOs could be measured over this range: 1 is warming up and 1 had no requests.');
    expect(tally(r).map(t => `${t.count} ${t.label}`)).toContain('2 not counted (warming up, no data)');
  });

  it('tallies services and every decision waiting (proposals and agent requests)', () => {
    const r = report({ summary: { ...report().summary, pending_approvals: 1 } });
    expect(tally(r).map(t => `${t.count} ${t.label}`)).toEqual([
      '2 met', '1 missed', '1 not counted (warming up)', '4 services', '4 decisions waiting',
    ]);
  });

  it('has a sentence for no SLOs at all', () => {
    expect(plain(verdict(report({ slos: [], summary: { ...report().summary, slos: 0, met: 0, missed: 0, not_counted: [] } })))).toBe('No SLOs to report on yet.');
  });
});

describe('one SLO', () => {
  it('reads availability as its SLI, latency as the share under its threshold, with p99 to read', () => {
    expect(resultValue(PAYMENTS)).toBe('99.91%');
    expect(resultValue(SEARCH_Q)).toBe('97.80% under 300 ms · p99 455 ms');
  });

  it('exports latency as availability: its budget, and no hours over target', () => {
    const md = reportMarkdown(report(), [], [], 'https://x.test/report');
    expect(md).toContain('| search · GET /q | Latency, 99% \\< 300 ms | Missed · 97.80% under 300 ms · p99 455 ms | 0% | Breached |');
    expect(CSV_HEADERS).not.toContain('hours_over_target');
    expect(CSV_HEADERS).not.toContain('hours_measured');
    const row = csvRows(report({ slos: [SEARCH_Q] }))[0]!;
    expect(row).toHaveLength(CSV_HEADERS.length);
    expect(row[CSV_HEADERS.indexOf('target')]).toBe(300);
    expect(row[CSV_HEADERS.indexOf('objective')]).toBe(0.99);
    expect(row[CSV_HEADERS.indexOf('errors')]).toBe('');
    expect(row[CSV_HEADERS.indexOf('bad')]).toBe(53083);
    expect(row[CSV_HEADERS.indexOf('sli')]).toBe(0.978);
    expect(row[CSV_HEADERS.indexOf('budget_left_now')]).toBe(0);
  });

  it('writes each note in words', () => {
    expect(noteText(STOCK.note, STOCK)).toBe('no requests after 24 Oct');
    expect(noteText({ code: 'target_changed', at: '2026-10-24T10:00:00Z', previous_target: 250 }, SEARCH_Q)).toBe('target changed on 24 Oct from 99% under 250 ms');
    expect(noteText({ code: 'target_changed', at: '2026-10-24T10:00:00Z', previous_objective: 0.995 }, SEARCH_Q)).toBe('target changed on 24 Oct from 99.5% under 300 ms');
    expect(noteText({ code: 'target_changed', at: '2026-10-24T10:00:00Z', previous_target: 0.995 }, PAYMENTS)).toBe('target changed on 24 Oct from 99.5%');
    expect(noteText({ code: 'first_span_after_range', at: '2026-10-27T05:31:00Z' }, ME)).toBe('first span 27 Oct, after this range');
    expect(noteText({ code: 'no_requests_since', at: null }, ME)).toBe('no requests in this range');
    expect(noteText(null, ME)).toBeNull();
  });
});

describe('a saved service-wide latency SLO', () => {
  const WIDE = reportSlo({
    slo_id: 'wide', service: 'search', operation: null, type: 'latency', target: 300, threshold_ms: 300, objective: 0.99,
    result: 'no_data', requests: 0, bad: 0, sli: null, p99_ms: null, budget_used_in_range: null, budget_left_now: null,
    status_now: 'no_data', status_reason: 'needs_operation', status_since: null,
    note: { code: 'no_requests_since', at: null },
  });
  const notCounted = (over: Partial<ReportResponse['summary']> = {}) => ({
    ...report().summary, slos: 1, met: 0, missed: 0, not_counted: [{ slo_id: 'wide', reason: 'no_data' as const }], ...over,
  });

  it('words the note code, and never says "no requests" on the row, whichever note it carries', () => {
    expect(noteText({ code: 'needs_operation', at: null }, WIDE)).toBe('needs an operation');
    expect(rowNote(WIDE)).toBe('needs an operation');
    expect(rowNote({ ...WIDE, note: { code: 'needs_operation', at: null } })).toBe('needs an operation');
    expect(rowNote({ ...WIDE, note: null })).toBeNull();
    // Still true of it, so it stays
    expect(rowNote({ ...WIDE, note: { code: 'first_span_after_range', at: '2026-11-01T00:00:00Z' } })).toMatch(/^first span 1 Nov/);
    // Any other row keeps its words
    expect(rowNote({ ...WIDE, status_reason: 'no_requests' })).toBe('no requests in this range');
  });

  it('reads the row\u2019s own reason too, when no budget is saved to give a status reason', () => {
    expect(rowNote({ ...WIDE, status_reason: null, unmeasurable_reason: 'needs_operation' })).toBe('needs an operation');
  });

  it('takes a null p99', () => {
    expect(resultValue(WIDE)).toBe('');
    expect(resultOverRange(WIDE, report().to)).toBe('');
  });

  it('raises no story sentence: no "had no requests" in the verdict, nothing in Needs you', () => {
    const alone = report({ slos: [WIDE], summary: notCounted() });
    expect(plain(verdict(alone))).toBe('The one SLO could not be measured over this range.');
    expect(tally(alone)[2]).toEqual({ count: 1, label: 'not counted (no data)' });
    expect(needsYou(alone).filter(n => n.key.includes('wide'))).toEqual([]);

    const beside = report({
      slos: [WIDE, reportSlo({ slo_id: 'quiet', result: 'no_data', status_now: 'no_data', status_reason: 'no_requests' })],
      summary: notCounted({ slos: 2, not_counted: [{ slo_id: 'wide', reason: 'no_data' }, { slo_id: 'quiet', reason: 'no_data' }] }),
    });
    expect(plain(verdict(beside))).toBe('None of the 2 SLOs could be measured over this range: 1 had no requests.');
  });

  it('says the same in Markdown', () => {
    const r = report({ slos: [WIDE], summary: notCounted() });
    const md = reportMarkdown(r, needsYou(r), [], 'https://x.test/report');
    expect(md).toContain('| Not counted: no data · needs an operation | No data · needs an operation | No data · needs an operation |');
    expect(md).not.toMatch(/no requests/i);
  });

  it('says the same in the CSV, leaving the number columns empty', () => {
    const row = csvRows(report({ slos: [WIDE] }))[0]!;
    const cell = (name: string) => row[CSV_HEADERS.indexOf(name)];
    expect(cell('note')).toBe('needs an operation');
    expect(cell('status_now')).toBe('no_data');
    expect(cell('budget_left_now')).toBe('');
    expect(cell('p99_ms')).toBe('');
    expect(row.join(',')).not.toMatch(/no requests/i);
    // Traffic may be flowing: a 0 would say it had none
    expect(cell('requests')).toBe('');
    expect(cell('bad')).toBe('');
    // A quiet SLO that is measured keeps its 0
    const quiet = csvRows(report({ slos: [{ ...WIDE, status_reason: 'no_requests' }] }))[0]!;
    expect(quiet[CSV_HEADERS.indexOf('requests')]).toBe(0);
  });
});

describe('an SLO whose operation stopped serving', () => {
  // Its outgoing calls go on, and its charts show them, so "no requests" would read as an idle operation
  const STOPPED = reportSlo({
    slo_id: 'stopped', result: 'no_data', requests: 0, bad: 0, sli: null, budget_used_in_range: null, budget_left_now: null,
    status_now: 'no_data', status_reason: 'stopped_serving', note: { code: 'no_requests_since', at: null },
  });

  it('says it served no requests, in its note and its budget cell, as the SLO list does', () => {
    expect(rowNote(STOPPED)).toBe('no requests served in this range');
    // Its last span before the range is one of its calls, not a request it served
    expect(rowNote({ ...STOPPED, note: { code: 'no_requests_since', at: '2026-10-19T08:00:00Z' } })).toBe('no requests served in this range');
    expect(rowNoDataText(STOPPED)).toBe('no requests served in the window');
    // Its other notes keep their words
    expect(rowNote({ ...STOPPED, note: { code: 'first_span_after_range', at: '2026-11-01T00:00:00Z' } })).toMatch(/^first span 1 Nov/);
  });

  it('says it in the Markdown and the CSV too', () => {
    const r = report({ slos: [STOPPED] });
    expect(reportMarkdown(r, needsYou(r), [], 'https://x.test/report')).toContain('no requests served in this range');
    expect(csvRows(r)[0]![CSV_HEADERS.indexOf('note')]).toBe('no requests served in this range');
  });

  it('says under its status now when it last served, from the day it stopped, while its calls go on', () => {
    expect(statusNowNote({ stopped_serving: true, last_served: '2026-10-24T18:00:00Z', quiet_since: null })).toBe(
      'no requests served since 24 Oct, 18:00',
    );
    // In UTC, as the Report's other times, wherever it's read: the end of the hour 23:00 to 00:00 UTC
    expect(statusNowNote({ stopped_serving: true, last_served: '2026-10-25T00:00:00Z', quiet_since: null })).toBe(
      'no requests served since 25 Oct, 00:00',
    );
    // Its calls out stopped a day ago too: still the last request it served, not its last call
    expect(statusNowNote({ stopped_serving: true, last_served: '2026-10-24T18:00:00Z', quiet_since: '2026-10-26T09:12:00Z' })).toBe(
      'no requests served since 24 Oct, 18:00',
    );
    expect(statusNowNote({ stopped_serving: true, last_served: null, quiet_since: null })).toBe('no requests served');
  });

  it('keeps the status now line of a quiet row, and says nothing of one that serves', () => {
    expect(statusNowNote({ stopped_serving: false, last_served: null, quiet_since: '2026-10-26T09:12:00Z' })).toBe('no requests since 26 Oct, 09:12');
    expect(statusNowNote({ quiet_since: '2026-10-26T09:12:00Z' })).toBe('no requests since 26 Oct, 09:12');
    expect(statusNowNote({ stopped_serving: false, last_served: null, quiet_since: null })).toBeNull();
  });

  it('keeps the words of a row nothing called, and of one that needs an operation', () => {
    const quiet = { ...STOPPED, status_reason: 'no_requests' as const };
    expect(rowNote(quiet)).toBe('no requests in this range');
    expect(rowNote({ ...quiet, note: { code: 'no_requests_since', at: '2026-10-19T08:00:00Z' } })).toMatch(/^no requests since 19 Oct/);
    expect(rowNoDataText(quiet)).toBeUndefined();
    expect(rowNoDataText({ ...STOPPED, status_reason: 'needs_operation' })).toBe('needs an operation');
    expect(rowNoDataText({ ...quiet, unmeasurable_reason: 'needs_operation' })).toBe('needs an operation');
  });
});

describe('Needs you', () => {
  it('lists waiting proposals, then breached and at-risk SLOs, then quiet services, each with where to act', () => {
    const items = needsYou(report());
    expect(items.map(i => plain(i.parts))).toEqual([
      'SLO proposals are waiting for checkout · POST /cart and fastapi-qa · GET /items',
      'search · GET /q is breached: 97.20% of requests under 300 ms against 99% since 26 Oct, 12:10',
      'checkout · POST /payments is at risk: 14.2% of its budget left, failing 0.64% since 27 Oct, 13:42',
      'inventory has sent nothing since 24 Oct, 18:02. If it was retired, remove it and its SLO',
    ]);
    expect(items.map(i => i.count)).toEqual([3, 1, 1, 1]);
    expect(items.map(i => i.link.to)).toEqual(['/decisions', '/slos/slo-search', '/services/checkout', '/services/inventory']);
    expect(items[1]!.tone).toBe('bad');
    expect(items[2]!.tone).toBe('warn');
  });

  it('names a service with no SLO and nothing proposed', () => {
    const r = report({ services: [reportService({ name: 'billing', status: 'no_slo', slo_counts: {}, pending_proposals: 0 })] });
    expect(needsYou(r).map(i => plain(i.parts))).toContain('billing has no SLO');
  });

  it('is empty when nothing needs anyone', () => {
    const r = report({ slos: [reportSlo({})], services: [reportService({})], summary: { ...report().summary, pending_proposals: 0, pending_proposal_subjects: [] } });
    expect(needsYou(r)).toEqual([]);
  });
});

// A budget left measured over less than its SLO's window says its span, as the agents' messages do
describe('the budget left with its span', () => {
  const since = (hours: number) => new Date(NOW.getTime() - hours * 3_600_000).toISOString();
  const SPANS = [
    ['1.1 of 30 days', since(26.4), ' (measured over 1.1 of 30 days)'],
    ['18 hours of 30 days', since(18.2), ' (measured over 18 hours of 30 days)'],
    ['the whole window', null, ''],
  ] as const;

  it.each(SPANS)("gives the Needs-you detail of an SLO in the report its span: %s", (_, coveredFrom, measured) => {
    const r = report({ slos: [{ ...PAYMENTS, budget_covered_from: coveredFrom }] });
    expect(needsYou(r).map(i => plain(i.parts))).toContain(
      `checkout · POST /payments is at risk: 14.2% of its budget left${measured}, failing 0.64% since 27 Oct, 13:42`,
    );
  });

  it.each(SPANS)("gives the Needs-you detail of an SLO from the list now its span: %s", (_, coveredFrom, measured) => {
    const later = {
      id: 'slo-new', name: 'n', service_name: 'billing', operation_name: 'POST /invoice', slo_type: 'availability', target: 0.999,
      window_days: 30, created_at: '2026-10-27T09:00:00Z', budget_status: 'at_risk', budget_remaining: 0.177, burn_rate: null,
      budget_status_since: null, budget_covered_from: coveredFrom,
    } as unknown as SloInfo;
    expect(needsYou(report({ slos: [] }), { slos: [later] }).map(i => plain(i.parts))).toContain(
      `billing · POST /invoice is at risk: 17.7% of its budget left${measured}`,
    );
  });

  it.each(SPANS)('exports the budget left now with its span: %s', (_, coveredFrom, measured) => {
    const md = reportMarkdown(report({ slos: [{ ...PAYMENTS, budget_covered_from: coveredFrom }] }), [], [], 'https://x.test/report');
    expect(md).toContain(`| 14.2%${mdEscape(measured)} | At risk |`);
  });

  it('gives no span while a budget warms up or has no data', () => {
    const md = reportMarkdown(report({ slos: [
      { ...PAYMENTS, status_now: 'warming_up', budget_covered_from: since(18.2) },
      { ...PAYMENTS, slo_id: 'quiet', status_now: 'no_data', budget_left_now: null, budget_covered_from: since(18.2) },
    ] }), [], [], 'https://x.test/report');
    expect(md).not.toContain('measured over');
  });
});

describe('services', () => {
  it('sums each service’s SLO results over the range', () => {
    expect(serviceSlos(reportService({ slo_results: { met: 1, missed: 1, warming_up: 0, no_data: 0 } }))).toBe('1 missed · 1 met');
    expect(serviceSlos(reportService({ status: 'no_slo', pending_proposals: 2, slo_results: { met: 0, missed: 0, warming_up: 0, no_data: 0 } }))).toBe('No SLO · 2 proposals');
  });
});

describe('what the agents did', () => {
  const lines = (r = report(), a = audit([group({})]), deploys = DEPLOYS, live = true) =>
    whatTheyDid(r, a, deploys, live).map(l => `${l.who}${l.paused ? ' (paused)' : ''}: ${plain(l.parts)}`);

  it('writes counts as plain verbs, with where, and the proposals from the report', () => {
    const a = audit([
      group({ action_label: 'Proposed an SLO', action_types: ['propose_slo'], count: 7 }),
      group({}),
      group({ actor: 'error-budget-agent', actor_label: 'Error Budget agent', action_label: 'Recorded a freeze', action_types: ['enforce_deploy_freeze'], count: 1,
        approvals: { asked: 1, approved: 1, rejected: 0, waiting_now: 0, closed: 0 }, subjects: [{ service: 'search', operation: null }], subjects_total: 1 }),
      group({ actor_kind: 'person', actor: 'rohit', actor_label: 'rohit', action_label: 'Accepted an SLO proposal', action_types: ['accept_slo_proposal'], count: 4,
        subjects: [{ service: 'checkout', operation: 'POST /checkout' }], subjects_total: 4 }),
    ]);
    expect(lines(report(), a)).toEqual([
      'SLO agent: Proposed 7 SLOs · you accepted 4; 3 are waiting',
      'SLO agent: Raised 3 burn alerts (search · GET /q and checkout · POST /payments)',
      'Error Budget agent: Recorded 1 freeze (search) · asked you once: 1 approved',
      'Error Budget agent: Raised no budget warnings',
      'AgentTel: Saw 1 new service (fastapi-qa), and 2 deploys (checkout v2.3.1 and storefront v1.9.0), and inventory went quiet on 24 Oct',
      'People: Accepted 4 SLO proposals (checkout · POST /checkout and 3 more)',
    ]);
  });

  it('counts cleared burn alerts beside the ones raised, and only raised ones answer "Raised no burn alerts"', () => {
    const cleared = { action_label: 'Cleared a burn-rate alert', action_types: ['burn_rate_alert_cleared'], subjects: [{ service: 'search', operation: 'GET /q' }], subjects_total: 1 };
    expect(lines(report(), audit([group({}), group({ ...cleared, count: 2 })])).filter(l => l.startsWith('SLO agent:'))).toEqual([
      'SLO agent: Raised 3 burn alerts (search · GET /q and checkout · POST /payments)',
      'SLO agent: Cleared 2 burn alerts (search · GET /q)',
      'SLO agent: Proposed 7 SLOs · you accepted 4; 3 are waiting',
    ]);
    expect(lines(report(), audit([group({ ...cleared, count: 1 })])).filter(l => l.startsWith('SLO agent:'))).toEqual([
      'SLO agent: Cleared 1 burn alert (search · GET /q)',
      'SLO agent: Proposed 7 SLOs · you accepted 4; 3 are waiting',
      'SLO agent: Raised no burn alerts',
    ]);
    const recorded = group({ ...cleared, action_label: 'Would have cleared a burn-rate alert', count: 0, outcomes: { executed: 0, failed: 0, denied: 0, skipped: 2 } });
    expect(lines(report(), audit([recorded]), [])).toContain('SLO agent: Would have cleared 2 burn alerts (search · GET /q) · Off: record only');
  });

  it('counts corrections a person added and removed', () => {
    const person = { actor_kind: 'person', actor: 'rohit', actor_label: 'rohit', subjects: [{ service: 'checkout', operation: 'POST /checkout' }], subjects_total: 1 } as const;
    const a = audit([
      group({ ...person, action_label: 'Added a correction window', action_types: ['correction_window_created'], count: 2 }),
      group({ ...person, action_label: 'Removed a correction', action_types: ['correction_window_removed'], count: 1 }),
    ]);
    expect(lines(report(), a).filter(l => l.startsWith('People:'))).toEqual([
      'People: Added 2 corrections (checkout · POST /checkout)',
      'People: Removed 1 correction (checkout · POST /checkout)',
    ]);
  });

  it('says a freeze request closed as the API labels it, with no reason in a group', () => {
    const label = 'Closed a freeze request';
    const line = (count: number) => plain(whatTheyDid(report(), audit([group({ actor: 'error-budget-agent', action_label: label, action_types: ['close_freeze_request'], count })]), [], true).find(l => l.key.includes(label))!.parts);
    expect(line(1)).toMatch(new RegExp(`^${label}`));
    expect(line(2)).toMatch(new RegExp(`^${label} · twice`));
  });

  it('keeps a record-only freeze close as "would have", as the API labels it', () => {
    const a = audit([group({ actor: 'error-budget-agent', actor_label: 'Error Budget agent', action_label: 'Would have closed a freeze request', action_types: ['close_freeze_request'], count: 0,
      outcomes: { executed: 0, failed: 0, denied: 0, skipped: 2 }, subjects: [{ service: 'search', operation: null }], subjects_total: 1 })]);
    expect(lines(report(), a, [])).toContain('Error Budget agent: Would have closed a freeze request · twice (search) · Off: record only');
  });

  it('counts skipped proposals', () => {
    const line = (count: number) => whatTheyDid(report(), audit([group({ actor: 'slo-agent', action_label: 'Skipped proposing an SLO', action_types: ['skip_slo_proposal'], count })]), [], true);
    expect(plain(line(1).find(l => l.key.includes('Skipped'))!.parts)).toMatch(/^Skipped proposing an SLO/);
    expect(plain(line(3).find(l => l.key.includes('Skipped'))!.parts)).toMatch(/^Skipped proposing 3 SLOs/);
  });

  it('says the latency SLOs that wait for hours with requests are waiting, apart from the skips', () => {
    const subjects = [
      { service: 'accounts', operation: 'GET /me' }, { service: 'accounts', operation: 'POST /login' },
      { service: 'checkout', operation: 'GET /orders/{id}' }, { service: 'checkout', operation: 'POST /checkout' },
      { service: 'checkout', operation: 'POST /payments' },
    ];
    const waits = (count: number) => group({
      action_label: 'Waiting to propose a latency SLO', action_types: ['skip_slo_proposal'], latency_wait: true, count,
      outcomes: { executed: count, failed: 0, denied: 0 }, subjects: subjects.slice(0, count), subjects_total: count,
    });
    const skips = group({
      action_label: 'Skipped proposing an SLO', action_types: ['skip_slo_proposal'], latency_wait: false, count: 2,
      outcomes: { executed: 2, failed: 0, denied: 0 }, subjects: [{ service: 'checkout', operation: 'POST /pay' }], subjects_total: 1,
    });
    const said = (count: number) => lines(report(), audit([waits(count), skips])).filter(l => /Waiting|Skipped/.test(l));
    expect(said(8)).toEqual([
      'SLO agent: Waiting to propose 8 latency SLOs until each has 5 hours with requests (accounts · GET /me, accounts · POST /login, checkout · GET /orders/{id}, checkout · POST /checkout, checkout · POST /payments and 3 more)',
      'SLO agent: Skipped proposing 2 SLOs (checkout · POST /pay)',
    ]);
    expect(said(1)[0]).toBe('SLO agent: Waiting to propose 1 latency SLO until it has 5 hours with requests (accounts · GET /me)');
  });

  it('says the availability SLOs that wait for enough requests to set a target, apart from the latency ones', () => {
    const waits = group({
      action_label: 'Waiting to propose an availability SLO', action_types: ['skip_slo_proposal'], availability_wait: true, count: 3,
      outcomes: { executed: 3, failed: 0, denied: 0 }, subjects_total: 3,
      subjects: [
        { service: 'shop-api', operation: 'GET /users/:id' }, { service: 'shop-api', operation: 'GET /users/:id/orders' },
        { service: 'items-api', operation: 'GET /items/{item_id}' },
      ],
    });
    const said = lines(report(), audit([waits])).filter(l => l.includes('Waiting'));
    expect(said).toEqual([
      'SLO agent: Waiting to propose 3 availability SLOs until each has enough requests to set a target (shop-api · GET /users/:id, shop-api · GET /users/:id/orders and items-api · GET /items/{item_id})',
    ]);
    const one = group({ ...waits, count: 1, subjects: waits.subjects.slice(0, 1), subjects_total: 1 });
    expect(lines(report(), audit([one])).find(l => l.includes('Waiting'))).toBe(
      'SLO agent: Waiting to propose 1 availability SLO until it has enough requests to set a target (shop-api · GET /users/:id)',
    );
  });

  it('counts the latency SLOs that wait by operation, not by the rows that say it again each week', () => {
    const waits = (count: number, subjects: { service: string; operation: string }[], subjects_total: number) => group({
      action_label: 'Waiting to propose a latency SLO', action_types: ['skip_slo_proposal'], latency_wait: true, count,
      outcomes: { executed: count, failed: 0, denied: 0 }, subjects, subjects_total,
    });
    const said = (g: ReturnType<typeof group>) => lines(report(), audit([g])).find(l => l.includes('Waiting'));
    expect(said(waits(4, [{ service: 'admin', operation: 'GET /export' }], 1)))
      .toBe('SLO agent: Waiting to propose 1 latency SLO until it has 5 hours with requests (admin · GET /export)');
    const five = [
      { service: 'accounts', operation: 'GET /me' }, { service: 'accounts', operation: 'POST /login' },
      { service: 'checkout', operation: 'GET /orders/{id}' }, { service: 'checkout', operation: 'POST /checkout' },
      { service: 'checkout', operation: 'POST /payments' },
    ];
    expect(said(waits(11, five, 8))).toBe(
      'SLO agent: Waiting to propose 8 latency SLOs until each has 5 hours with requests (accounts · GET /me, accounts · POST /login, checkout · GET /orders/{id}, checkout · POST /checkout, checkout · POST /payments and 3 more)',
    );
  });

  it('says only the operations still waiting, as GET /api/audit/summary counts them, and no line when none is', () => {
    // The approved design's mixed Report: 7 still wait; checkout · POST /pay waited, then was skipped, so the API
    // leaves it out of the wait group, and with nothing still waiting it returns no wait group at all.
    const skip = group({
      action_label: 'Skipped proposing an SLO', action_types: ['skip_slo_proposal'], latency_wait: false, count: 1,
      outcomes: { executed: 1, failed: 0, denied: 0 }, subjects: [{ service: 'checkout', operation: 'POST /pay' }], subjects_total: 1,
    });
    const seven = group({
      action_label: 'Waiting to propose a latency SLO', action_types: ['skip_slo_proposal'], latency_wait: true, count: 7,
      outcomes: { executed: 7, failed: 0, denied: 0 }, subjects_total: 7,
      subjects: [
        { service: 'accounts', operation: 'GET /me' }, { service: 'accounts', operation: 'POST /login' },
        { service: 'checkout', operation: 'GET /orders/{id}' }, { service: 'checkout', operation: 'POST /checkout' },
        { service: 'storefront', operation: 'GET /products' },
      ],
    });
    const said = (groups: ReturnType<typeof group>[]) => lines(report(), audit(groups)).filter(l => /Waiting|Skipped/.test(l));
    expect(said([seven, skip])).toEqual([
      'SLO agent: Waiting to propose 7 latency SLOs until each has 5 hours with requests (accounts · GET /me, accounts · POST /login, checkout · GET /orders/{id}, checkout · POST /checkout, storefront · GET /products and 2 more)',
      'SLO agent: Skipped proposing an SLO (checkout · POST /pay)',
    ]);
    expect(said([skip])).toEqual(['SLO agent: Skipped proposing an SLO (checkout · POST /pay)']);
  });

  it('says the latency SLOs still waiting at the end of a range that ended before now in the past tense', () => {
    // A range that ends before now isn't live (its end isn't "now"), as for "N still waiting" on the Proposed line.
    const waits = (subjects: { service: string; operation: string }[], subjects_total: number) => group({
      action_label: 'Waiting to propose a latency SLO', action_types: ['skip_slo_proposal'], latency_wait: true,
      count: subjects_total, outcomes: { executed: subjects_total, failed: 0, denied: 0 }, subjects, subjects_total,
    });
    const said = (g: ReturnType<typeof group>, live: boolean) =>
      lines(report(), audit([g]), DEPLOYS, live).find(l => l.includes('Waiting'));
    const one = waits([{ service: 'admin', operation: 'GET /export' }], 1);
    const eight = waits([
      { service: 'accounts', operation: 'GET /me' }, { service: 'accounts', operation: 'POST /login' },
      { service: 'checkout', operation: 'GET /orders/{id}' }, { service: 'checkout', operation: 'POST /checkout' },
      { service: 'checkout', operation: 'POST /payments' },
    ], 8);
    expect(said(eight, false)).toBe(
      'SLO agent: Waiting at the end of this range to propose 8 latency SLOs until each had 5 hours with requests (accounts · GET /me, accounts · POST /login, checkout · GET /orders/{id}, checkout · POST /checkout, checkout · POST /payments and 3 more)',
    );
    expect(said(one, false)).toBe(
      'SLO agent: Waiting at the end of this range to propose 1 latency SLO until it had 5 hours with requests (admin · GET /export)',
    );
    expect(said(eight, true)).toMatch(/^SLO agent: Waiting to propose 8 latency SLOs until each has 5 hours with requests \(/);
    expect(said(one, true)).toBe('SLO agent: Waiting to propose 1 latency SLO until it has 5 hours with requests (admin · GET /export)');
  });

  it('says a wait only recorded under record-only as a wait: a wait is not gated by policy', () => {
    // GET /api/audit/summary counts a wait only recorded in the wait group, as only recorded (outcomes.skipped).
    const recorded = group({
      action_label: 'Waiting to propose a latency SLO', action_types: ['skip_slo_proposal'], latency_wait: true, count: 0,
      outcomes: { executed: 0, failed: 0, denied: 0, skipped: 3 }, subjects_total: 2,
      subjects: [{ service: 'admin', operation: 'GET /export' }, { service: 'admin', operation: 'GET /report' }],
    });
    const both = group({
      action_label: 'Waiting to propose a latency SLO', action_types: ['skip_slo_proposal'], latency_wait: true, count: 1,
      outcomes: { executed: 1, failed: 0, denied: 0, skipped: 1 }, subjects_total: 1,
      subjects: [{ service: 'admin', operation: 'GET /export' }],
    });
    const said = (g: ReturnType<typeof group>, live = true) =>
      lines(report(), audit([g]), DEPLOYS, live).filter(l => /Waiting|Would have|record only/.test(l));
    expect(said(recorded)).toEqual([
      'SLO agent: Waiting to propose 2 latency SLOs until each has 5 hours with requests (admin · GET /export and admin · GET /report)',
    ]);
    expect(said(recorded, false)).toEqual([
      'SLO agent: Waiting at the end of this range to propose 2 latency SLOs until each had 5 hours with requests (admin · GET /export and admin · GET /report)',
    ]);
    expect(said(both)).toEqual(['SLO agent: Waiting to propose 1 latency SLO until it has 5 hours with requests (admin · GET /export)']);
    // Rows that name no operation are counted by row, the ones only recorded too
    const unnamed = group({
      action_label: 'Waiting to propose a latency SLO', action_types: ['skip_slo_proposal'], latency_wait: true, count: 1,
      outcomes: { executed: 1, failed: 0, denied: 0, skipped: 2 }, subjects: [], subjects_total: 0,
    });
    expect(said(unnamed)).toEqual(['SLO agent: Waiting to propose 3 latency SLOs until each has 5 hours with requests']);
  });

  it('says "Raised no …" for an agent with none, and "Paused now" when it is not running', () => {
    const a = audit([], { agents: [{ actor: 'slo-agent', actor_label: 'SLO agent', running: false }] });
    expect(lines(report({ summary: { ...report().summary, proposals: { made: 0, accepted: 0, waiting: 0, snoozed: 0, dismissed: 0 } } }), a, []))
      .toEqual(['SLO agent (paused): Raised no burn alerts', 'AgentTel: Saw 1 new service (fastapi-qa), and inventory went quiet on 24 Oct']);
  });

  it('words a past range as of now', () => {
    const a = audit([group({ action_label: 'Proposed an SLO', action_types: ['propose_slo'], count: 7 })]);
    expect(lines(report(), a, [], false)[0]).toBe('SLO agent: Proposed 7 SLOs · 4 accepted since; 3 still waiting');
  });

  it('writes a record-only agent’s actions as "would have", never as actions taken', () => {
    const a = audit([group({ actor: 'error-budget-agent', actor_label: 'Error Budget agent', action_label: 'Would have recorded a freeze',
      action_types: ['enforce_deploy_freeze'], count: 0, outcomes: { executed: 0, failed: 0, denied: 0, skipped: 2 },
      subjects: [{ service: 'search', operation: null }], subjects_total: 1 })]);
    expect(lines(report(), a, [])).toContain('Error Budget agent: Would have recorded 2 freezes (search) · Off: record only');
  });

  it('uses the participle for an irregular verb, and leaves the real action’s sentence alone', () => {
    const override = { actor: 'error-budget-agent', actor_label: 'Error Budget agent', action_types: ['override_deployment_freeze'],
      subjects: [{ service: 'accounts', operation: null }], subjects_total: 1 };
    const skipped = audit([group({ ...override, action_label: 'Would have overridden a freeze', count: 0,
      outcomes: { executed: 0, failed: 0, denied: 0, skipped: 1 } })]);
    expect(lines(report(), skipped, [])).toContain('Error Budget agent: Would have overridden 1 freeze (accounts) · Off: record only');
    const real = audit([group({ ...override, action_label: 'Overrode a freeze', count: 1,
      outcomes: { executed: 1, failed: 0, denied: 0 } })]);
    expect(lines(report(), real, [])).toContain('Error Budget agent: Overrode 1 freeze (accounts)');
  });

  it('keeps a record-only proposal group as "would have", beside the proposals really made', () => {
    const a = audit([group({ action_label: 'Would have proposed an SLO', action_types: ['propose_slo'], count: 0,
      outcomes: { executed: 0, failed: 0, denied: 0, skipped: 2 } })]);
    const said = lines(report(), a, []).filter(l => l.startsWith('SLO agent'));
    expect(said.filter(l => l.includes('Would have proposed')).length).toBe(1);
    expect(said.filter(l => l.startsWith('SLO agent: Proposed')).length).toBe(1);
  });

  it('caps the deploys line at the endpoint’s limit', () => {
    const many = Array.from({ length: 500 }, (_, i) => ({ ...DEPLOYS[0]!, id: `d${i}` }));
    expect(lines(report(), audit([]), many).find(l => l.startsWith('AgentTel'))).toContain('500+ deploys');
  });

  it('leaves out routine groups', () => {
    const a = audit([group({ action_label: 'Wrote the SLO report', action_types: ['generate_slo_report'], routine: true, count: 194 })]);
    expect(lines(report(), a).join('\n')).not.toContain('report');
  });
});

describe('exports', () => {
  it('links to the instants the report covered, so a forwarded link shows the same week', () => {
    expect(reportLink('http://agenttel.local', report())).toBe('http://agenttel.local/report?from=2026-10-20T14%3A29%3A00Z&to=2026-10-27T14%3A29%3A00Z');
  });

  it('escapes names in Markdown, so a service name can’t break the table or add a link', () => {
    expect(mdEscape('a|b [x](http://evil) *y*')).toBe('a\\|b \\[x\\]\\(http://evil\\) \\*y\\*');
    const r = report({ slos: [reportSlo({ service: 'pay|ments', operation: 'GET /[id]' })], services: [reportService({ name: 'pay|ments' })] });
    const md = reportMarkdown(r, needsYou(r), [], 'http://x/report?from=a&to=b');
    expect(md).toContain('pay\\|ments · GET /\\[id\\]');
    expect(md).toContain('# Reliability report: 20 Oct – 27 Oct 2026');
    expect(md).toContain('## Needs you (as of now)');
  });

  it('keeps a spreadsheet from running a cell as a formula', () => {
    expect(csvSafe('=HYPERLINK("x")')).toBe('\'=HYPERLINK("x")');
    expect(csvSafe('-cmd')).toBe("'-cmd");
    expect(csvSafe(-0.5)).toBe(-0.5);
    expect(csvSafe(null)).toBe('');
    const rows = csvRows(report({ slos: [reportSlo({ service: '@evil' })] }));
    expect(rows[0]![0]).toBe("'@evil");
  });

  it('names the CSV by the range’s UTC days', () => {
    expect(csvFilename(report())).toBe('slo-results-2026-10-20-to-2026-10-27');
  });
});

describe('review: the gaps', () => {
  const lines = (a: ReturnType<typeof audit>, deploysFailed = false) =>
    whatTheyDid(report(), a, [], true, 500, deploysFailed).map(l => `${l.who}: ${plain(l.parts)}`);

  it('writes requests alone as what was asked, never as an action taken', () => {
    const asked = (approvals: { asked: number; approved: number; rejected: number; waiting_now: number; closed: number }) => audit([group({
      actor: 'error-budget-agent', actor_label: 'Error Budget agent', action_label: 'Recorded a freeze', action_types: ['enforce_deploy_freeze'],
      count: 0, outcomes: { executed: 0, failed: 0, denied: 0 }, approvals, subjects: [{ service: 'search', operation: null }], subjects_total: 1,
    })]);
    expect(lines(asked({ asked: 1, approved: 0, rejected: 1, waiting_now: 0, closed: 0 }))).toContain('Error Budget agent: Asked you once to record a freeze (search) · 1 rejected');
    expect(lines(asked({ asked: 2, approved: 0, rejected: 0, waiting_now: 2, closed: 0 }))).toContain('Error Budget agent: Asked you twice to record a freeze (search) · 2 waiting for you');
    expect(lines(asked({ asked: 1, approved: 0, rejected: 0, waiting_now: 0, closed: 1 }))).toContain('Error Budget agent: Asked you once to record a freeze (search) · 1 closed');
    expect(lines(asked({ asked: 3, approved: 1, rejected: 0, waiting_now: 1, closed: 1 }))).toContain('Error Budget agent: Asked you 3 times to record a freeze (search) · 1 approved, 1 waiting for you, 1 closed');
    expect(lines(asked({ asked: 1, approved: 0, rejected: 1, waiting_now: 0, closed: 0 })).join('\n')).not.toMatch(/Recorded/);
  });

  it('counts a closed request beside an action taken', () => {
    const a = audit([group({
      actor: 'error-budget-agent', actor_label: 'Error Budget agent', action_label: 'Recorded a freeze', action_types: ['enforce_deploy_freeze'], count: 1,
      approvals: { asked: 2, approved: 1, rejected: 0, waiting_now: 0, closed: 1 }, subjects: [{ service: 'search', operation: null }], subjects_total: 1,
    })]);
    expect(lines(a).join('\n')).toContain('(search) · asked you twice: 1 approved, 1 closed');
  });

  it('says deploys couldn’t load rather than leaving them out', () => {
    expect(lines(audit([]), true).find(l => l.startsWith('AgentTel'))).toMatch(/Deploys couldn’t load\.$/);
  });

  it('has no "1 min of data" for a range wholly before the store’s history', () => {
    const before = report({ covered_from: '2026-10-27T14:29:00Z' });
    expect(coverageText(before, '2026-10-28T09:00:00Z')?.text).toBe('No data in this range: the first arrived 28 Oct');
    expect(coverageText(before)?.text).toBe('No data in this range');
  });

  it('pins a link to whole UTC days as dates, and to other instants as they are', () => {
    expect(reportLink('http://x', { from: '2026-10-19T00:00:00Z', to: '2026-10-26T00:00:00Z' })).toBe('http://x/report?from=2026-10-19&to=2026-10-26');
  });

  it('reads one measured SLO in the singular, and counts with formatCount', () => {
    const one = report({ slos: [SEARCH_Q], summary: { ...report().summary, slos: 1, met: 0, missed: 1, not_counted: [] } });
    expect(plain(verdict(one))).toBe('The one measured SLO missed its target: search · GET /q missed 99% < 300 ms (97.80%).');
  });
});
