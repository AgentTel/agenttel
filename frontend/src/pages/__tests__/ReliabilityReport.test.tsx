import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import userEvent from '@testing-library/user-event';
import { act, render as plainRender, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import { render } from '../../test/utils';
import { audit, DEPLOYS, group, NOW, report, reportService, reportSlo } from './reportFixture';

// The Report: from SLOs over the range, Needs you, SLO results, services,
// what the agents did, and the exports.

const { getReport, getAuditSummary, listDeployments, listSlos, listServices, copyText, copyWithToast, exportTableToCsv, toastDone } = vi.hoisted(() => ({
  listSlos: vi.fn(),
  listServices: vi.fn(),
  getReport: vi.fn(),
  getAuditSummary: vi.fn(),
  listDeployments: vi.fn(),
  copyText: vi.fn(async () => true),
  copyWithToast: vi.fn(async () => true),
  exportTableToCsv: vi.fn(),
  toastDone: vi.fn(),
}));

vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>();
  return { ...actual, api: { ...actual.api, getReport, getAuditSummary, listDeployments, listSlos, listServices } };
});
vi.mock('../../lib/clipboard', () => ({ copyText, copyWithToast }));
vi.mock('../../lib/export', () => ({ exportTableToCsv }));
vi.mock('../../ui/toast', () => ({ toastDone, toastFailed: vi.fn(), toastRefused: vi.fn() }));

import { ReliabilityReport } from '../ReliabilityReport';

/** At a URL, with a query client the test can drive. */
function renderAt(path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const view = plainRender(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <ReliabilityReport />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...view, client };
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(NOW);
  getReport.mockResolvedValue(report());
  getAuditSummary.mockResolvedValue(audit([group({})]));
  listDeployments.mockResolvedValue(DEPLOYS);
  // The install now: the report's SLOs and services, as GET /api/slos and /api/services list them
  listSlos.mockResolvedValue(report().slos.map(s => ({
    id: s.slo_id, name: s.slo_id, service_name: s.service, operation_name: s.operation, slo_type: s.type,
    target: s.target, window_days: s.window_days, created_at: s.created_at, budget_status: s.status_now,
  })));
  listServices.mockResolvedValue(report().services.map(s => ({ name: s.name, tier: 'standard', first_seen: s.first_seen, last_seen: s.last_seen, status: s.status, pending_proposals: s.pending_proposals })));
});
afterEach(() => {
  vi.useRealTimers();
});

describe('Reliability report', () => {
  it('asks for the last 7 days by default, the same range from all three endpoints', async () => {
    render(<ReliabilityReport />);
    await screen.findByLabelText('Verdict');
    expect(getReport).toHaveBeenCalledWith({ from: 'now-7d', to: 'now' });
    expect(getAuditSummary).toHaveBeenCalledWith({ from: 'now-7d', to: 'now' });
    expect(listDeployments).toHaveBeenCalledWith({ from: 'now-7d', to: 'now', limit: 500 });
  });

  it('leads with the verdict from SLOs, the range and how much data it rests on', async () => {
    render(<ReliabilityReport />);
    const card = await screen.findByLabelText('Verdict');
    expect(card).toHaveTextContent('2 of 3 measured SLOs met their target. search · GET /q missed 99% < 300 ms (97.80%).');
    expect(card).toHaveTextContent('1 not counted (warming up)');
    expect(screen.getByText('20 Oct – 27 Oct 2026')).toBeInTheDocument();
    expect(screen.getByText(/^Based on 5 d 13 h of data, since 22 Oct$/)).toHaveAttribute('title', expect.stringContaining('The store had no data before 22 Oct'));
    expect(screen.queryByText(/score|grade/i)).not.toBeInTheDocument();
  });

  it('lists what needs you, each with a link to where you act', async () => {
    render(<ReliabilityReport />);
    const needs = within((await screen.findByRole('heading', { name: 'Needs you' })).closest('section')!);
    expect(needs.getByRole('link', { name: 'Open Decisions →' })).toHaveAttribute('href', '/decisions');
    expect(needs.getByRole('link', { name: 'Open the SLO →' })).toHaveAttribute('href', '/slos/slo-search');
    expect(needs.getByText(/SLO proposals are waiting/)).toBeInTheDocument();
  });

  it('shows each SLO: met or missed over the range, each day, budget left now and status now', async () => {
    render(<ReliabilityReport />);
    const table = await screen.findByRole('table', { name: 'SLO results' });
    const rows = within(table).getAllByRole('row').slice(1);
    expect(rows).toHaveLength(4);
    const search = within(rows[0]!);
    expect(search.getByText('Missed')).toBeInTheDocument();
    expect(search.getByText('97.80% under 300 ms · p99 455 ms')).toBeInTheDocument();
    expect(search.getByText('0%')).toBeInTheDocument();
    expect(search.getByRole('img', { name: /search · GET \/q, each day\. 20 Oct: No data, .*27 Oct: Breached/ })).toBeInTheDocument();
    const me = within(rows[3]!);
    expect(me.getByText('Not counted')).toBeInTheDocument();
    expect(me.getByText('Warming up', { selector: 'span.ml-1\\.5' })).toBeInTheDocument();
    // Warm-up days are drawn as warming up
    expect(me.getByRole('img', { name: /27 Oct: Warming up$/ })).toBeInTheDocument();
    expect(screen.getByText(/Each cell is a UTC day.*before the store had data, or no requests that day/)).toBeInTheDocument();
  });

  it('shows a removed SLO with a dash for its status and budget, and the page still renders', async () => {
    getReport.mockResolvedValue(report({ slos: [reportSlo({
      slo_id: 'gone', status_now: null, budget_left_now: null, status_since: null, status_reason: null,
      burn_rate_now: null, removed_at: '2026-10-25T09:17:00Z',
    })] }));
    render(<ReliabilityReport />);
    const table = await screen.findByRole('table', { name: 'SLO results' });
    const row = within(table).getAllByRole('row')[1]!;
    expect(within(row).getByText('Met')).toBeInTheDocument();
    expect(within(row).getAllByText('—')).toHaveLength(2);
    expect(within(row).queryByText(/no requests in the window/)).not.toBeInTheDocument();
  });

  it('says a saved service-wide SLO needs an operation in both cells, never "no requests"', async () => {
    getReport.mockResolvedValue(report({ slos: [reportSlo({
      service: 'search', operation: null, result: 'no_data', requests: 0, sli: null, p99_ms: null, budget_left_now: null,
      status_now: 'no_data', status_reason: 'needs_operation', status_since: null, note: { code: 'no_requests_since', at: null },
    })] }));
    render(<ReliabilityReport />);
    const table = await screen.findByRole('table', { name: 'SLO results' });
    const row = within(table).getAllByRole('row')[1]!;
    const cells = within(row).getAllByRole('cell');
    for (const cell of [cells[3]!, cells[4]!]) {
      expect(within(cell).getByText('No data')).toBeInTheDocument();
      expect(within(cell).getByText('needs an operation')).toBeInTheDocument();
    }
    expect(within(row).queryByText(/no requests/i)).not.toBeInTheDocument();
    expect(screen.getByText(/Hatched days have no data: before the store had data, no requests that day, or the SLO needs an operation\./)).toBeInTheDocument();
  });

  it('shows a removed service-wide SLO with dashes, not as needing an operation now', async () => {
    getReport.mockResolvedValue(report({ slos: [reportSlo({
      operation: null, result: 'no_data', unmeasurable_reason: 'needs_operation', note: { code: 'needs_operation', at: null },
      status_now: null, status_reason: null, budget_left_now: null, removed_at: '2026-10-25T09:17:00Z',
    })] }));
    render(<ReliabilityReport />);
    const table = await screen.findByRole('table', { name: 'SLO results' });
    const cells = within(within(table).getAllByRole('row')[1]!).getAllByRole('cell');
    expect(cells[3]).toHaveTextContent(/^—$/);
    expect(cells[4]).toHaveTextContent(/^—$/);
    expect(cells[1]).toHaveTextContent('needs an operation');
  });

  it('lists the services with the status words from the API', async () => {
    render(<ReliabilityReport />);
    const table = await screen.findByRole('table', { name: 'Services' });
    expect(within(table).getByRole('link', { name: 'search' })).toHaveAttribute('href', '/services/search');
    expect(within(table).getByText('No SLO · 2 proposals')).toBeInTheDocument();
  });

  it('says what the agents did, and how many routine entries it left out', async () => {
    render(<ReliabilityReport />);
    expect(await screen.findByText('Raised 3 burn alerts')).toBeInTheDocument();
    expect(screen.getByText('Raised no budget warnings')).toBeInTheDocument();
    expect(screen.getByText(/343 routine entries left out/)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Open the audit log for this range' }))
      .toHaveAttribute('href', '/settings/audit?routine=1&from=2026-10-20T14%3A29%3A00Z&to=2026-10-27T14%3A29%3A00Z');
  });

  it('exports: a link to this range, Markdown, a CSV of SLO results, and the browser’s print', async () => {
    const print = vi.spyOn(window, 'print').mockImplementation(() => {});
    const user = userEvent.setup();
    render(<ReliabilityReport />);
    await screen.findByLabelText('Verdict');
    const open = async () => user.click(screen.getByRole('button', { name: 'Export' }));

    await open();
    await user.click(screen.getByRole('menuitem', { name: /Copy link/ }));
    expect(copyWithToast).toHaveBeenCalledWith(`${window.location.origin}/report?from=2026-10-20T14%3A29%3A00Z&to=2026-10-27T14%3A29%3A00Z`, 'link to this range', { hint: null });

    await open();
    await user.click(screen.getByRole('menuitem', { name: /Copy as Markdown/ }));
    expect(copyText).toHaveBeenCalledWith(expect.stringContaining('# Reliability report: 20 Oct – 27 Oct 2026'));

    await open();
    await user.click(screen.getByRole('menuitem', { name: /Download CSV/ }));
    expect(exportTableToCsv).toHaveBeenCalledWith('slo-results-2026-10-20-to-2026-10-27', expect.arrayContaining(['service', 'result']), expect.any(Array));

    await open();
    await user.click(screen.getByRole('menuitem', { name: /Save as PDF/ }));
    expect(print).toHaveBeenCalled();
    print.mockRestore();
  });

  it('on a fresh install says what the report will show, and offers no export', async () => {
    getReport.mockResolvedValue(report({ services: [], slos: [], covered_from: null }));
    listServices.mockResolvedValue([]);
    listSlos.mockResolvedValue([]);
    render(<ReliabilityReport />);
    expect(await screen.findByRole('heading', { name: 'The report starts with your first day of data' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Connect your app' })).toHaveAttribute('href', '/settings/connect');
    expect(screen.queryByRole('button', { name: 'Export' })).not.toBeInTheDocument();
  });

  it('says so while loading, and offers to try again when it fails', async () => {
    getReport.mockReturnValueOnce(new Promise(() => {}));
    const { unmount } = render(<ReliabilityReport />);
    expect(screen.getByText('Loading the report…')).toBeInTheDocument();
    unmount();

    getReport.mockRejectedValueOnce(new Error("The telemetry store isn't answering."));
    render(<ReliabilityReport />);
    expect(await screen.findByText("The telemetry store isn't answering.")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByLabelText('Verdict')).toBeInTheDocument();
  });

  it('keeps the page when only the activity counts fail', async () => {
    getAuditSummary.mockRejectedValue(new Error('API error: 500'));
    render(<ReliabilityReport />);
    expect(await screen.findByText(/The agents’ counts couldn’t load/)).toBeInTheDocument();
    expect(screen.getByLabelText('Verdict')).toBeInTheDocument();
  });

  it('has no SLO table, only a pointer to Decisions, when there are no SLOs yet', async () => {
    getReport.mockResolvedValue(report({ slos: [], summary: { ...report().summary, slos: 0, met: 0, missed: 0, not_counted: [] }, services: [reportService({ status: 'no_slo' })] }));
    listSlos.mockResolvedValue([]);
    render(<ReliabilityReport />);
    expect(await screen.findByText('No SLOs yet')).toBeInTheDocument();
    expect(screen.queryByRole('table', { name: 'SLO results' })).not.toBeInTheDocument();
  });

  it('names a fixed range by its preset, or by its UTC days, in the section notes', async () => {
    render(<ReliabilityReport />);
    expect(await screen.findByText('met over last 7 days · budget left now, over each SLO’s own window')).toBeInTheDocument();
    expect(screen.getByText('last 7 days · routine bookkeeping left out')).toBeInTheDocument();
  });

  describe('a past range, and what came after it', () => {
    const empty = { ...report().summary, slos: 0, met: 0, missed: 0, not_counted: [], pending_proposals: 0, pending_proposal_subjects: [] };

    it('says no services had sent data by then, and when the first did, keeping Export', async () => {
      getReport.mockResolvedValue(report({ services: [], slos: [], summary: { ...empty, services: 0 } }));
      render(<ReliabilityReport />);
      expect(await screen.findByRole('heading', { name: 'Nothing to report in this range' })).toBeInTheDocument();
      expect(screen.getByText(/No services had sent data by 27 Oct\. The first arrived 1 Oct/)).toBeInTheDocument();
      expect(screen.queryByText(/connect an app/)).not.toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Export' })).toBeInTheDocument();
    });

    it('says no SLOs existed by then, and when the first was created, rather than "none yet"', async () => {
      getReport.mockResolvedValue(report({ slos: [], summary: empty }));
      render(<ReliabilityReport />);
      expect(await screen.findByLabelText('Verdict')).toHaveTextContent('No SLOs existed by 27 Oct. The first was created 1 Oct.');
      expect(screen.getByText('No SLOs in this range')).toBeInTheDocument();
      expect(screen.queryByText(/accept one in/)).not.toBeInTheDocument();
    });

    it('lists an SLO created after the range when it is breached now', async () => {
      getReport.mockResolvedValue(report({ slos: [], summary: empty }));
      listSlos.mockResolvedValue([{
        id: 'slo-new', name: 'n', service_name: 'billing', operation_name: 'POST /invoice', slo_type: 'availability', target: 0.999,
        window_days: 30, created_at: '2026-10-29T09:00:00Z', budget_status: 'breached', budget_remaining: 0, burn_rate: 3,
        budget_status_since: '2026-10-29T10:00:00Z',
      }]);
      render(<ReliabilityReport />);
      const needs = within((await screen.findByRole('heading', { name: 'Needs you' })).closest('section')!);
      expect(needs.getByText('billing · POST /invoice is breached:')).toBeInTheDocument();
      expect(needs.getByRole('link', { name: 'Open the SLO →' })).toHaveAttribute('href', '/slos/slo-new');
    });
  });

  it('keeps the report and says so when a background refresh fails', async () => {
    const { client } = renderAt('/report');
    await screen.findByLabelText('Verdict');
    getReport.mockRejectedValue(new Error('API error: 503'));
    await act(async () => { await client.refetchQueries({ queryKey: ['report'] }); });
    expect(await screen.findByText('Couldn’t refresh the report.')).toBeInTheDocument();
    expect(screen.getByLabelText('Verdict')).toHaveTextContent('2 of 3 measured SLOs met their target');
  });

  it('says when deploys or the agents’ counts couldn’t load, and holds Export until both have answered', async () => {
    listDeployments.mockRejectedValue(new Error('API error: 500'));
    let answer: (v: unknown) => void = () => {};
    getAuditSummary.mockReturnValue(new Promise(r => { answer = r; }));
    render(<ReliabilityReport />);
    await screen.findByLabelText('Verdict');
    expect(screen.getByRole('button', { name: 'Export' })).toBeDisabled();
    answer(audit([group({})]));
    expect(await screen.findByText('Deploys couldn’t load.')).toBeInTheDocument();
    await vi.waitFor(() => expect(screen.getByRole('button', { name: 'Export' })).toBeEnabled());
  });

  it('names the range Last week when the URL is last week, and its UTC days otherwise', async () => {
    const lastWeek = renderAt('/report?from=2026-10-19&to=2026-10-26');
    expect(await screen.findByText('last week · the same numbers as the Services page')).toBeInTheDocument();
    expect(screen.getByText('· UTC')).toBeInTheDocument();
    lastWeek.unmount();

    renderAt('/report?from=2026-10-20&to=2026-10-25');
    expect(await screen.findByText('20 Oct – 27 Oct 2026 · the same numbers as the Services page')).toBeInTheDocument();
  });

  it('shows a no-data availability SLO’s budget as No data, never a full bar', async () => {
    getReport.mockResolvedValue(report({ slos: [reportSlo({ slo_id: 'quiet', result: 'no_data', status_now: 'no_data', budget_left_now: null, sli: null })] }));
    render(<ReliabilityReport />);
    const row = within((await screen.findByRole('table', { name: 'SLO results' })).querySelectorAll('tbody tr')[0] as HTMLElement);
    expect(row.getAllByText('No data').length).toBeGreaterThan(0);
    expect(row.getByText('no requests in the window')).toBeInTheDocument();
  });

  // Every budget cell gives its span when that's shorter than the window, in short units, with the SLO page's explanation on it
  it.each([
    ['1.1 of 30 days', 26.4, 'measured over 1.1 of 30 d'],
    ['18 hours of 30 days', 18.2, 'measured over 18 h of 30 d'],
    ['the whole window', null, null],
  ])('says what each budget left now covers: %s', async (_, hours, span) => {
    const coveredFrom = hours === null ? null : new Date(NOW.getTime() - hours * 3_600_000).toISOString();
    getReport.mockResolvedValue(report({ slos: [reportSlo({ slo_id: 'pay', status_now: 'at_risk', budget_covered_from: coveredFrom })] }));
    render(<ReliabilityReport />);
    const row = (await screen.findByRole('table', { name: 'SLO results' })).querySelectorAll('tbody tr')[0] as HTMLElement;
    expect(within(row).getByText('14.2%')).toBeInTheDocument();
    if (span === null) {
      expect(within(row).getByText('of 30 d · at risk')).toBeInTheDocument();
      expect(row).not.toHaveTextContent('measured over');
    } else {
      const text = within(row).getByText(span);
      expect(text).toHaveClass('cursor-help', 'border-dotted');
      expect(text).not.toHaveAttribute('tabindex'); // not a Tab stop: the row keeps the ones it had
      expect(text).toHaveAttribute('title', expect.stringMatching(/^The telemetry store holds .+ of history for this SLO\. Older requests aren't counted\.$/));
      expect(row).toHaveTextContent(new RegExp(`${span.replace('.', '\\.')}\\. .* · at risk`)); // the span, then its screen-reader text, then the status
    }
  });

  it('says an SLO whose operation stopped serving served no requests, over the range and in its budget cell', async () => {
    // Its outgoing calls go on, so "no requests" would be wrong beside its charts
    getReport.mockResolvedValue(report({ slos: [reportSlo({
      slo_id: 'stopped', result: 'no_data', requests: 0, sli: null, budget_left_now: null,
      status_now: 'no_data', status_reason: 'stopped_serving', note: { code: 'no_requests_since', at: null },
    })] }));
    render(<ReliabilityReport />);
    const row = within((await screen.findByRole('table', { name: 'SLO results' })).querySelectorAll('tbody tr')[0] as HTMLElement);
    expect(row.getByText('no requests served in this range')).toBeInTheDocument();
    expect(row.getByText('no requests served in the window')).toBeInTheDocument();
    expect(row.queryByText(/no requests in (this range|the window)/)).not.toBeInTheDocument();
  });

  it('says under its status now when an operation that stopped serving last served, not when it last called out', async () => {
    getReport.mockResolvedValue(report({ slos: [reportSlo({
      slo_id: 'stopped', status_now: 'healthy', stopped_serving: true, last_served: '2026-10-24T18:00:00Z',
      quiet_since: '2026-10-26T09:12:00Z',
    })] }));
    render(<ReliabilityReport />);
    const row = within((await screen.findByRole('table', { name: 'SLO results' })).querySelectorAll('tbody tr')[0] as HTMLElement);
    expect(row.getByText('no requests served since 24 Oct, 18:00')).toBeInTheDocument();
    expect(row.queryByText(/^no requests since/)).not.toBeInTheDocument();
  });
});
