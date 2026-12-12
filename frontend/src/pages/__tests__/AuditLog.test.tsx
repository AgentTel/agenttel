import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, useLocation } from 'react-router-dom';
import type { AuditEntryInfo, AuditListParams, AuditPage } from '../../api/client';

// Settings → Audit log: newest first, paged with the server's cursor,
// plain-verb labels, filters in the URL, routine entries hidden unless asked for.

const { listAuditPage } = vi.hoisted(() => ({ listAuditPage: vi.fn() }));

vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>();
  return { ...actual, api: { ...actual.api, listAuditPage } };
});

import { AuditLog } from '../AuditLog';
import { LATENCY_WAITS, LIFTED, ONE_ASK_THREE_WAYS, OTHER_ENDINGS, POLICY_REFUSED, STORED_AS_THE_AGENTS } from './auditRows';

function entry(over: Partial<AuditEntryInfo>): AuditEntryInfo {
  return {
    id: over.id ?? 'e1',
    agent_id: 'slo-agent',
    action_type: 'burn_rate_alert',
    description: '',
    status: 'executed',
    timestamp: '2026-10-29T13:42:00Z',
    actor_kind: 'agent',
    actor: 'slo-agent',
    actor_label: 'SLO agent',
    action_label: 'Raised a burn-rate alert',
    outcome: 'executed',
    outcome_detail: null,
    service: 'checkout',
    operation: 'POST /payments',
    routine: false,
    ...over,
  };
}

function page(data: AuditEntryInfo[], total: number, next: string | null = null): AuditPage {
  return { data, meta: { total, limit: 50, offset: 0, has_more: next != null, next_cursor: next } };
}

function Probe() {
  const { search } = useLocation();
  return <output data-testid="search">{search}</output>;
}

function renderAt(search = '') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/settings/audit${search}`]}>
        <AuditLog />
        <Probe />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const lastParams = (): AuditListParams => listAuditPage.mock.calls.at(-1)![0];
const search = () => screen.getByTestId('search').textContent;

beforeEach(() => {
  listAuditPage.mockReset();
});

describe('Audit log', () => {
  it('lists what happened in plain words: who, what, where and the outcome', async () => {
    listAuditPage.mockResolvedValue(page([
      entry({ id: 'a' }),
      entry({
        id: 'b', actor_kind: 'person', actor: 'sam', actor_label: 'sam', action_label: 'Accepted an SLO proposal',
        service: null, operation: null, outcome_detail: 'Approved by sam',
      }),
      entry({ id: 'c', action_label: 'Proposed an SLO', outcome: 'pending', service: 'fastapi-qa', operation: null }),
    ], 3));
    renderAt();

    const table = await screen.findByRole('table', { name: 'Audit log' });
    const rows = within(table).getAllByRole('row').slice(1);
    expect(rows).toHaveLength(3);
    expect(within(rows[0]!).getByText('SLO agent')).toBeInTheDocument();
    expect(within(rows[0]!).getByText('Raised a burn-rate alert')).toBeInTheDocument();
    expect(within(rows[0]!).getByText('checkout · POST /payments')).toBeInTheDocument();
    expect(within(rows[0]!).getByText('Done')).toBeInTheDocument();
    expect(within(rows[1]!).getByText('sam')).toBeInTheDocument();
    expect(within(rows[1]!).getByText('Approved by sam')).toBeInTheDocument();
    expect(within(rows[1]!).getByText('—')).toBeInTheDocument();
    expect(within(rows[2]!).getByText('Asked you')).toBeInTheDocument();
    expect(screen.getByText(/Showing 3 of 3, routine entries hidden/)).toBeInTheDocument();
  });

  it('never shows the raw action type when the server has a label', async () => {
    listAuditPage.mockResolvedValue(page([entry({ action_type: 'generate_slo_report', action_label: 'Wrote the SLO report', routine: true })], 1));
    renderAt('?routine=1');
    expect(await screen.findByText('Wrote the SLO report')).toBeInTheDocument();
    expect(screen.queryByText('generate_slo_report')).not.toBeInTheDocument();
    expect(screen.getByText('Routine')).toBeInTheDocument();
  });

  it('asks for the newest page without routine entries by default', async () => {
    listAuditPage.mockResolvedValue(page([], 0));
    renderAt();
    await screen.findByText('Nothing recorded yet');
    expect(lastParams()).toEqual({ actor: undefined, include_routine: undefined, limit: 50, cursor: undefined });
  });

  it('filters by who acted, kept in the URL', async () => {
    listAuditPage.mockResolvedValue(page([entry({})], 1));
    renderAt();
    await screen.findByRole('table', { name: 'Audit log' });
    const group = screen.getByRole('group', { name: 'Who acted' });
    expect(within(group).getByRole('button', { name: 'All' })).toHaveAttribute('aria-pressed', 'true');

    fireEvent.click(within(group).getByRole('button', { name: 'People' }));
    expect(within(group).getByRole('button', { name: 'People' })).toHaveAttribute('aria-pressed', 'true');
    expect(search()).toBe('?actor=person');
    await vi.waitFor(() => expect(lastParams().actor).toBe('person'));

    fireEvent.click(within(group).getByRole('button', { name: 'All' }));
    expect(search()).toBe('');
  });

  it('shows routine entries when ticked, kept in the URL', async () => {
    listAuditPage.mockResolvedValue(page([entry({})], 1));
    renderAt('?actor=agent');
    await screen.findByRole('table', { name: 'Audit log' });
    expect(lastParams().actor).toBe('agent');

    const box = screen.getByRole('checkbox', { name: 'Show routine entries' });
    expect(box).not.toBeChecked();
    fireEvent.click(box);
    expect(search()).toBe('?actor=agent&routine=1');
    await vi.waitFor(() => expect(lastParams().include_routine).toBe(true));
    expect(await screen.findByText('Showing 1 of 1')).toBeInTheDocument();
  });

  it('reads past the first page with the cursor the server returned', async () => {
    listAuditPage.mockImplementation(async (params: AuditListParams) => params.cursor === 'next-1'
      ? page([entry({ id: 'older', action_label: 'Proposed an SLO' })], 51)
      : page(Array.from({ length: 50 }, (_, i) => entry({ id: `e${i}` })), 51, 'next-1'));
    renderAt();

    expect(await screen.findByText('Showing 50 of 51, routine entries hidden')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Show 50 more' }));
    expect(await screen.findByText('Proposed an SLO')).toBeInTheDocument();
    expect(lastParams().cursor).toBe('next-1');
    expect(screen.getByText('Showing 51 of 51, routine entries hidden')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /more/ })).not.toBeInTheDocument();
  });

  it('says so while loading', () => {
    listAuditPage.mockReturnValue(new Promise(() => {}));
    renderAt();
    expect(screen.getByText('Loading the audit log…')).toHaveAttribute('role', 'status');
  });

  it('says when a filter matches nothing, rather than that nothing happened', async () => {
    listAuditPage.mockResolvedValue(page([], 0));
    renderAt('?actor=person');
    expect(await screen.findByText('Nothing matches these filters')).toBeInTheDocument();
  });

  it('offers to try again when the log fails to load', async () => {
    listAuditPage.mockRejectedValueOnce(new Error('API error: 500'));
    renderAt();
    expect(await screen.findByText("The audit log didn't load")).toBeInTheDocument();
    listAuditPage.mockResolvedValue(page([entry({})], 1));
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('table', { name: 'Audit log' })).toBeInTheDocument();
  });

  it('has nothing to change: no write actions', async () => {
    listAuditPage.mockResolvedValue(page([entry({})], 1));
    renderAt();
    await screen.findByRole('table', { name: 'Audit log' });
    const buttons = screen.getAllByRole('button').map(b => b.textContent);
    expect(buttons).toEqual(['All', 'Agents', 'People']);
  });

  it('marks what needs a look by weight, not by a status colour', async () => {
    listAuditPage.mockResolvedValue(page([
      entry({ id: 'p', outcome: 'pending', action_label: 'Proposed an SLO' }),
      entry({ id: 'f', outcome: 'failed', outcome_detail: 'Policy store unavailable' }),
      entry({ id: 'd', outcome: 'executed', action_label: 'Raised a budget warning' }),
    ], 3));
    renderAt();
    const asked = await screen.findByText('Asked you');
    const failed = screen.getByText('Policy store unavailable');
    const done = screen.getByText('Done');
    for (const el of [asked, failed]) {
      expect(el).toHaveClass('font-medium', 'text-text');
      expect(el.className).not.toMatch(/warn|bad|ok-/);
    }
    expect(done).toHaveClass('text-text-3');
  });

  it('reads a record-only entry as "Recorded only"', async () => {
    listAuditPage.mockResolvedValue(page([entry({ outcome: 'skipped' as AuditEntryInfo['outcome'], action_label: 'Would have recorded a freeze' })], 1));
    renderAt();
    expect(await screen.findByText('Recorded only')).toBeInTheDocument();
  });

  it('refreshes while one page is loaded, and stops once you read further back', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      listAuditPage.mockImplementation(async (params: AuditListParams) => params.cursor
        ? page([entry({ id: 'older' })], 51)
        : page(Array.from({ length: 50 }, (_, i) => entry({ id: `e${i}` })), 51, 'next-1'));
      renderAt();
      await screen.findByText('Showing 50 of 51, routine entries hidden');
      const first = listAuditPage.mock.calls.length;
      await vi.advanceTimersByTimeAsync(30_000);
      await vi.waitFor(() => expect(listAuditPage.mock.calls.length).toBe(first + 1));

      fireEvent.click(screen.getByRole('button', { name: 'Show 50 more' }));
      await screen.findByText('Showing 51 of 51, routine entries hidden');
      const paged = listAuditPage.mock.calls.length;
      await vi.advanceTimersByTimeAsync(90_000);
      expect(listAuditPage.mock.calls.length).toBe(paged);
    } finally {
      vi.useRealTimers();
    }
  });

  it('narrows to the range the Report links with, and can show everything again', async () => {
    listAuditPage.mockResolvedValue(page([entry({})], 1));
    renderAt('?routine=1&from=2026-10-20T14:29:00Z&to=2026-10-27T14:29:00Z');
    await screen.findByRole('table', { name: 'Audit log' });
    expect(lastParams()).toMatchObject({ from: '2026-10-20T14:29:00Z', to: '2026-10-27T14:29:00Z', include_routine: true });
    expect(screen.getByText(/In the range 20 Oct – 27 Oct 2026 \(UTC\)/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Show all entries' }));
    expect(search()).toBe('?routine=1');
  });
});

describe('Audit log: what each row says happened', () => {
  /** [Who, What, Outcome] for each row, in the table's order. */
  async function cells(rows: AuditEntryInfo[]) {
    listAuditPage.mockResolvedValue(page(rows, rows.length));
    renderAt();
    const table = await screen.findByRole('table', { name: 'Audit log' });
    return within(table).getAllByRole('row').slice(1).map(r => {
      const tds = within(r).getAllByRole('cell');
      return [tds[1]!.textContent, tds[2]!.textContent, tds[4]!.textContent];
    });
  }

  it('reads one ask to lift a freeze three ways: asked, approved and tried, rejected', async () => {
    expect(await cells(ONE_ASK_THREE_WAYS)).toEqual([
      ['priya', 'Rejected a request to lift a freeze', 'Rejected by priya'],
      ['priya', 'Approved a request to lift a freeze', 'Done'],
      ['Error Budget agent', 'Tried to lift a freeze', 'Nothing lifted: the freeze on checkout had already ended.'],
      ['Error Budget agent', 'Asked to lift a freeze', 'Waiting for approval'],
    ]);
    // What came of it stands out by weight; the person's Done and Rejected don't
    expect(screen.getByText('Nothing lifted: the freeze on checkout had already ended.')).toHaveClass('font-medium', 'text-text');
    expect(screen.getByText('Done')).toHaveClass('text-text-3');
    expect(screen.getByText('Rejected by priya')).toHaveClass('text-text-3');
  });

  it('reads an approved lift that lifted as done, twice', async () => {
    expect(await cells(LIFTED)).toEqual([
      ['priya', 'Approved a request to lift a freeze', 'Done'],
      ['Error Budget agent', 'Lifted a freeze', 'Done'],
    ]);
  });

  it('reads a run that errored, an approval with no run row, record-only and an unlabelled action', async () => {
    expect(await cells(OTHER_ENDINGS)).toEqual([
      ['Error Budget agent', 'Tried to lift a freeze', 'The action failed'],
      ['priya', 'Approved a request to create an SLO', "stopped-agent isn't running, so the action wasn't carried out"],
      ['Error Budget agent', 'Would have lifted a freeze', 'Recorded only'],
      ['Quiet agent', 'Tried to: scale service', 'Service not found'],
    ]);
  });

  it('reads a row policy refused as tried, the policy saying why', async () => {
    expect(await cells(POLICY_REFUSED)).toEqual([
      ['SLO agent', 'Tried to: delete service', 'Denied by policy'],
      ['Error Budget agent', 'Tried to lift a freeze', 'Denied by policy'],
    ]);
    for (const why of screen.getAllByText('Denied by policy')) expect(why).toHaveClass('text-text-3');
  });

  it('reads a latency wait as done under every policy: a wait isn\'t gated by policy, so only recorded it\'s still done', async () => {
    expect(await cells(LATENCY_WAITS)).toEqual([
      ['SLO agent', 'Waiting to propose a latency SLO', 'Done'],
      ['SLO agent', 'Waiting to propose a latency SLO', 'Done'],
      // Every other row only recorded reads as it did: nothing was done
      ['SLO agent', 'Would have skipped proposing an SLO', 'Recorded only'],
      ['SLO agent', 'Would have proposed an SLO', 'Recorded only'],
      // A wait refused or failed reads as it does under a policy that acts
      ['SLO agent', 'Tried to skip proposing an SLO', 'Denied by policy'],
      ['SLO agent', 'Tried to skip proposing an SLO', 'Failed'],
    ]);
    for (const done of screen.getAllByText('Done')) expect(done).toHaveClass('text-text-3');
  });

  it('names the approver of a decision stored as the agent\'s; a rejection stored then stays the agent\'s', async () => {
    expect(await cells(STORED_AS_THE_AGENTS)).toEqual([
      ['Error Budget agent', 'Rejected a request to lift a freeze', 'Rejected by priya'],
      ['priya', 'Approved a request to lift a freeze', 'Approved by priya'],
    ]);
  });
});
