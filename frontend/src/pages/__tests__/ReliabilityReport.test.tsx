import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import userEvent from '@testing-library/user-event';
import { render, screen, within } from '../../test/utils';
import { audit, DEPLOYS, group, NOW, report, reportService } from './reportFixture';

// The Report (mock 8): from SLOs over the range, Needs you, SLO results, services,
// what the agents did, and the exports.

const { getReport, getAuditSummary, listDeployments, copyText, copyWithToast, exportTableToCsv, toastDone } = vi.hoisted(() => ({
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
  return { ...actual, api: { ...actual.api, getReport, getAuditSummary, listDeployments } };
});
vi.mock('../../lib/clipboard', () => ({ copyText, copyWithToast }));
vi.mock('../../lib/export', () => ({ exportTableToCsv }));
vi.mock('../../ui/toast', () => ({ toastDone, toastFailed: vi.fn(), toastRefused: vi.fn() }));

import { ReliabilityReport } from '../ReliabilityReport';

beforeEach(() => {
  vi.clearAllMocks();
  vi.useFakeTimers({ toFake: ['Date'] });
  vi.setSystemTime(NOW);
  getReport.mockResolvedValue(report());
  getAuditSummary.mockResolvedValue(audit([group({})]));
  listDeployments.mockResolvedValue(DEPLOYS);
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
    expect(card).toHaveTextContent('2 of 3 measured SLOs met their target. search · GET /q missed p99 < 300 ms (p99 455 ms).');
    expect(card).toHaveTextContent('1 not counted (warming up)');
    expect(screen.getByText('20 Oct – 27 Oct 2026')).toBeInTheDocument();
    expect(screen.getByText(/^Based on 5 d 13 h of data, since 22 Oct$/)).toHaveAttribute('title', expect.stringContaining("isn't in the store"));
    expect(screen.queryByText(/Reliability score|grade/i)).not.toBeInTheDocument();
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
    expect(search.getByText('p99 455 ms · 31 of 134 h over target')).toBeInTheDocument();
    // Latency has no window budget until request-based budgets land (Q10)
    expect(search.getByTitle(/hours over target/)).toHaveTextContent('—');
    expect(search.getByRole('img', { name: /search · GET \/q, each day\. 20 Oct: No data, .*27 Oct: Breached/ })).toBeInTheDocument();
    const me = within(rows[3]!);
    expect(me.getByText('Not counted')).toBeInTheDocument();
    expect(me.getByText('Warming up', { selector: 'span.ml-1\\.5' })).toBeInTheDocument();
    // Warm-up days are drawn as warming up (M8 API, Q12)
    expect(me.getByRole('img', { name: /27 Oct: Warming up$/ })).toBeInTheDocument();
    expect(screen.getByText(/Each day is a UTC day/)).toBeInTheDocument();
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
    expect(screen.getByRole('link', { name: 'Open the audit log' })).toHaveAttribute('href', '/settings/audit?routine=1');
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

  it('on a fresh install says what the report will show, and offers no export (E7)', async () => {
    getReport.mockResolvedValue(report({ services: [], slos: [], covered_from: null }));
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

    getReport.mockRejectedValueOnce(new Error('Telemetry store unavailable'));
    render(<ReliabilityReport />);
    expect(await screen.findByText('Telemetry store unavailable')).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByLabelText('Verdict')).toBeInTheDocument();
  });

  it('keeps the page when only the activity counts fail', async () => {
    getAuditSummary.mockRejectedValue(new Error('API error: 500'));
    render(<ReliabilityReport />);
    expect(await screen.findByText(/activity counts didn’t load/)).toBeInTheDocument();
    expect(screen.getByLabelText('Verdict')).toBeInTheDocument();
  });

  it('has no SLO table, only a pointer to Decisions, when there are no SLOs yet', async () => {
    getReport.mockResolvedValue(report({ slos: [], summary: { ...report().summary, slos: 0, met: 0, missed: 0, not_counted: [] }, services: [reportService({ status: 'no_slo' })] }));
    render(<ReliabilityReport />);
    expect(await screen.findByText('No SLOs yet')).toBeInTheDocument();
    expect(screen.queryByRole('table', { name: 'SLO results' })).not.toBeInTheDocument();
  });

  it('names a fixed range by its preset, or by its UTC days, in the section notes', async () => {
    render(<ReliabilityReport />);
    expect(await screen.findByText('met over last 7 days · budget left now, over each SLO’s own window')).toBeInTheDocument();
    expect(screen.getByText('last 7 days · routine bookkeeping left out')).toBeInTheDocument();
  });
});
