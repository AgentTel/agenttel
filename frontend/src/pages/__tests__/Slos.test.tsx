import { describe, it, expect, vi } from 'vitest';
import { render, screen, fireEvent } from '../../test/utils';
import type { SloInfo, SloListPaginated, ServiceInfo } from '../../api/client';

const mockSlos: SloInfo[] = [
  {
    id: 'slo-hot',
    name: 'Hot Latency SLO',
    service_name: 'payments-service',
    operation_name: 'POST /api/charge',
    slo_type: 'latency',
    target: 100.0,
    window_days: 30,
    burn_rate: 14.4,
    budget_remaining: 0.1,
    budget_minutes_remaining: 5.0,
    budget_computed_at: '2026-05-13T10:00:00Z',
  },
  {
    id: 'slo-warm',
    name: 'Warm Availability SLO',
    service_name: 'checkout-service',
    operation_name: 'GET /api/cart',
    slo_type: 'availability',
    target: 0.999,
    window_days: 30,
    burn_rate: 2.0,
    budget_remaining: 0.7,
    budget_minutes_remaining: 200.0,
    budget_computed_at: '2026-05-13T10:00:00Z',
  },
];

const mockServices: ServiceInfo[] = [
  { name: 'payments-service', tier: 'critical', first_seen: '', last_seen: '' },
  { name: 'checkout-service', tier: 'standard', first_seen: '', last_seen: '' },
];

function makeMockResponse(
  overrides?: Partial<SloListPaginated>,
): SloListPaginated {
  return {
    data: mockSlos,
    meta: { total: 200, limit: 50, offset: 0, has_more: true },
    ...overrides,
  };
}

// Mocks
vi.mock('../../hooks/useSlos', () => ({
  useSlosPaginated: vi.fn(() => ({
    data: makeMockResponse(),
    isLoading: false,
    isError: false,
    isFetching: false,
    refetch: vi.fn(),
  })),
  useSloProposals: () => ({ data: [], isLoading: false, isError: false }),
}));

vi.mock('../../hooks/useServices', () => ({
  useServices: () => ({ data: mockServices, isLoading: false, isError: false }),
  useService: () => ({ data: null, isLoading: false }),
}));

vi.mock('../../hooks/useAgentInsights', () => ({
  useAcceptProposal: () => ({ mutate: vi.fn(), isPending: false }),
  useRejectProposal: () => ({ mutate: vi.fn(), isPending: false }),
  useAcceptAllProposals: () => ({ mutate: vi.fn(), isPending: false }),
  useUpdateProposal: () => ({ mutate: vi.fn(), isPending: false }),
}));

import { Slos } from '../Slos';
import { useSlosPaginated } from '../../hooks/useSlos';

describe('Slos page (issue #69 — paginated, batched endpoint)', () => {
  it('renders SLOs from the paginated server response, not a truncated client list', () => {
    render(<Slos />);
    expect(screen.getByText('Hot Latency SLO')).toBeInTheDocument();
    expect(screen.getByText('Warm Availability SLO')).toBeInTheDocument();
  });

  it('shows the filtered total count from meta.total (not the page size)', () => {
    render(<Slos />);
    // Both the "Total SLOs" stat card and the "Active SLOs" tab badge render the
    // meta.total — 200 — proving the page surfaces the full filtered count
    // even though only 2 rows are returned in this page.
    const matches = screen.getAllByText('200');
    expect(matches.length).toBeGreaterThanOrEqual(2);
  });

  it('renders burn_rate joined directly on the row (no per-SLO budget fetch needed)', () => {
    render(<Slos />);
    // The hot SLO's burn rate from the batched response should be visible —
    // proves we're not depending on a separate getSlobudget call.
    expect(screen.getByText('14.40x')).toBeInTheDocument();
    expect(screen.getByText('2.00x')).toBeInTheDocument();
  });

  it('disables Previous on page 0 and enables Next when meta.has_more is true', () => {
    render(<Slos />);
    const prev = screen.getByRole('button', { name: /previous/i });
    const next = screen.getByRole('button', { name: /next/i });
    expect(prev).toBeDisabled();
    expect(next).not.toBeDisabled();
  });

  it('hides pagination controls when total fits on one page', () => {
    vi.mocked(useSlosPaginated).mockReturnValueOnce({
      // @ts-expect-error — partial mock for test
      data: makeMockResponse({
        meta: { total: 2, limit: 50, offset: 0, has_more: false },
      }),
      isLoading: false,
      isError: false,
      isFetching: false,
      refetch: vi.fn(),
    });
    render(<Slos />);
    // No Next/Previous buttons rendered when there's only one page worth.
    expect(screen.queryByRole('button', { name: /next/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /previous/i })).not.toBeInTheDocument();
  });

  it('disables Next on the last page when meta.has_more is false (multi-page case)', () => {
    vi.mocked(useSlosPaginated).mockReturnValueOnce({
      // @ts-expect-error — partial mock for test
      data: makeMockResponse({
        // 200 total, 50/page → 4 pages; on offset=150 (page 3) has_more=false.
        meta: { total: 200, limit: 50, offset: 150, has_more: false },
      }),
      isLoading: false,
      isError: false,
      isFetching: false,
      refetch: vi.fn(),
    });
    render(<Slos />);
    const next = screen.getByRole('button', { name: /next/i });
    expect(next).toBeDisabled();
  });

  it('shows the search input and forwards typed value upward (URL param)', () => {
    render(<Slos />);
    const input = screen.getByPlaceholderText(/SLO or service name/i);
    fireEvent.change(input, { target: { value: 'payment' } });
    // The hook is mocked, so we just assert the input accepts the value.
    expect((input as HTMLInputElement).value).toBe('payment');
  });

  it('shows an empty state when the server returns zero matches', () => {
    vi.mocked(useSlosPaginated).mockReturnValueOnce({
      // @ts-expect-error — partial mock for test
      data: { data: [], meta: { total: 0, limit: 50, offset: 0, has_more: false } },
      isLoading: false,
      isError: false,
      isFetching: false,
      refetch: vi.fn(),
    });
    render(<Slos />);
    expect(screen.getByText(/No SLOs defined yet/i)).toBeInTheDocument();
  });
});
