import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, screen, fireEvent } from '../../test/utils';
import type { SloInfo } from '../../api/client';

// The SLO page's "Modify Target" dialog saves through useEditSloTarget, which
// sends the reason the API requires (it sent none before, so every save failed).

const latencySlo: SloInfo = {
  id: 'slo-lat',
  name: 'Checkout latency',
  service_name: 'checkout',
  operation_name: 'POST /pay',
  slo_type: 'latency',
  target: 200,
  window_days: 30,
};

const mutate = vi.fn();

vi.mock('react-router-dom', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-router-dom')>()),
  useParams: () => ({ sloId: 'slo-lat' }),
}));
vi.mock('../../hooks/useSlos', () => ({
  useSlos: () => ({ data: [latencySlo], isLoading: false, isError: false }),
  useSloBudget: () => ({ data: { slo: latencySlo, budget: null }, isLoading: false }),
}));
vi.mock('../../hooks/useSloAgent', () => ({
  useEditSloTarget: () => ({ mutate, isPending: false }),
}));
vi.mock('../../hooks/useMetrics', () => ({
  useTimeseries: () => ({ data: [], isLoading: false }),
}));
vi.mock('../../hooks/useAgentInsights', () => ({
  useAgentInsights: () => ({ data: undefined, isLoading: false }),
}));
vi.mock('../../extensions/data', () => ({
  hasIncidents: () => false,
  useIncidentList: () => ({ data: [], isLoading: false }),
}));
vi.mock('../../contexts/ThemeContext', () => ({
  useTheme: () => ({ resolvedTheme: 'light' }),
}));
vi.mock('echarts-for-react/lib/core', () => ({ default: () => null }));

import { SloDetail } from '../SloDetail';

describe('SLO page: Modify Target', () => {
  beforeEach(() => mutate.mockClear());

  it('saves a latency target in ms with a reason', () => {
    render(<SloDetail />);
    fireEvent.click(screen.getByRole('button', { name: /modify target/i }));
    fireEvent.change(screen.getByLabelText(/new target/i), { target: { value: '300' } });
    fireEvent.click(screen.getByRole('button', { name: /save target/i }));

    expect(mutate).toHaveBeenCalledTimes(1);
    expect(mutate.mock.calls[0][0]).toEqual({
      sloId: 'slo-lat',
      body: { target: 300, reason: 'Changed on the SLO page' },
    });
  });

  it('says "No data" when there is no budget to report, not "Loading..."', () => {
    render(<SloDetail />);  // the budget query returned budget: null (no requests in the window)
    expect(screen.getAllByText('No data')).toHaveLength(3);
    expect(screen.queryByText('Loading...')).not.toBeInTheDocument();
  });
});
