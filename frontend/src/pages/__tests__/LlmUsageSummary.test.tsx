import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { screen } from '@testing-library/react';
import { render } from '../../test/utils';
import type { LlmUsageSummary } from '../../hooks/useLlmUsage';

// LLM Usage reads the success rate the server computes (null with no calls), and
// the monthly budget compares with month_to_date_cost_usd, not the all-time total.

const { usage, getLlmBudget } = vi.hoisted(() => ({
  usage: { summary: undefined as unknown },
  getLlmBudget: vi.fn(),
}));

vi.mock('../../hooks/useLlmUsage', () => {
  const none = { data: undefined, isLoading: false };
  return {
    useLlmUsageSummary: () => ({ data: usage.summary, isLoading: false }),
    useLlmUsageByAgent: () => none,
    useLlmUsageByModel: () => none,
    useLlmUsageDaily: () => none,
    useLlmUsageList: () => none,
    useLlmOptimizationStats: () => none,
  };
});
vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      getLlmBudget,
      getLlmUsageByService: vi.fn(() => Promise.resolve([])),
      getLlmRecommendations: vi.fn(() => Promise.resolve([])),
    },
  };
});

import { LlmUsage } from '../LlmUsage';

function summary(fields: Partial<LlmUsageSummary>): LlmUsageSummary {
  return {
    total_calls: 0, total_cost_usd: 0, total_input_tokens: 0, total_output_tokens: 0, total_tokens: 0,
    avg_latency_ms: 0, successful_calls: 0, failed_calls: 0, success_rate: null,
    month_to_date_calls: 0, month_to_date_cost_usd: 0, ...fields,
  };
}

beforeEach(() => {
  getLlmBudget.mockReset();
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('LLM Usage summary', () => {
  it('shows the success rate the server computed', () => {
    usage.summary = summary({ total_calls: 4, successful_calls: 3, failed_calls: 1, success_rate: 75 });
    render(<LlmUsage />);

    expect(screen.getByText('75.0% success rate')).toBeInTheDocument();
  });

  it('shows no success rate without calls', () => {
    usage.summary = summary({});
    render(<LlmUsage />);

    expect(screen.getByText('— success rate')).toBeInTheDocument();
    expect(screen.queryByText('100.0% success rate')).not.toBeInTheDocument();
  });

  it('compares the hidden monthly budget with this month, not all time', async () => {
    vi.stubEnv('VITE_SHOW_HIDDEN', 'true'); // the budget is hidden for launch (#247)
    getLlmBudget.mockResolvedValue({ monthly_budget_usd: 100, alert_threshold_pct: 80 });
    usage.summary = summary({ total_calls: 900, total_cost_usd: 500, month_to_date_calls: 40, month_to_date_cost_usd: 12.5 });
    render(<LlmUsage />);

    expect(await screen.findByText('Current month')).toBeInTheDocument();
    expect(screen.getByText('$12.50')).toBeInTheDocument();
    expect(screen.getByText('12.5% used')).toBeInTheDocument();
    expect(screen.queryByText('Cost Alert')).not.toBeInTheDocument(); // $500 all time would be 500%
  });

  it('keeps the budget hidden for launch', () => {
    usage.summary = summary({ total_cost_usd: 500, month_to_date_cost_usd: 12.5 });
    render(<LlmUsage />);

    expect(screen.queryByText('Current month')).not.toBeInTheDocument();
    expect(getLlmBudget).not.toHaveBeenCalled();
  });
});
