import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import postcss from 'postcss';
import tailwindcss from 'tailwindcss';
import tailwindConfig from '../../../tailwind.config.js';
import { render } from '../../test/utils';
import type { LlmUsageByAgent, LlmUsageSummary } from '../../hooks/useLlmUsage';

// Settings → LLM usage: this month, not all time. No calls is one sentence,
// never a row of zero cards, and the hidden budget compares with this month's spend.

const { usage, getLlmBudget, getLLMConfig } = vi.hoisted(() => ({
  usage: {
    summary: undefined as unknown,
    byAgent: [] as unknown[],
    since: [] as unknown[],
    failed: false,
    refetch: vi.fn(),
  },
  getLlmBudget: vi.fn(),
  getLLMConfig: vi.fn(),
}));

vi.mock('../../hooks/useLlmUsage', () => ({
  useLlmUsageSummary: (since: string) => {
    usage.since.push(since);
    return usage.failed
      ? { isPending: false, isError: true, refetch: usage.refetch }
      : { data: usage.summary, isPending: usage.summary === undefined, isError: false };
  },
  useLlmUsageByAgent: (since: string) => {
    usage.since.push(since);
    return { data: usage.byAgent, isError: false };
  },
}));
vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>();
  return { ...actual, api: { ...actual.api, getLlmBudget, getLLMConfig } };
});

import { LlmUsage, monthSoFar, monthStart } from '../LlmUsage';

function summary(fields: Partial<LlmUsageSummary>): LlmUsageSummary {
  return {
    total_calls: 0, total_cost_usd: 0, total_input_tokens: 0, total_output_tokens: 0, total_tokens: 0,
    avg_latency_ms: 0, successful_calls: 0, failed_calls: 0, success_rate: null,
    month_to_date_calls: 0, month_to_date_cost_usd: 0, ...fields,
  };
}
const SOME = summary({ total_calls: 1284, successful_calls: 1276, failed_calls: 8, success_rate: 99.4, total_tokens: 2_100_000, total_cost_usd: 3.12, month_to_date_calls: 1284, month_to_date_cost_usd: 3.12 });
const row = (agent_id: string, call_count: number, total_tokens: number, total_cost_usd: number): LlmUsageByAgent => ({ agent_id, call_count, total_tokens, total_cost_usd });
const mode = (m: string, extra = {}) => ({ status: { mode: m, ...extra } });

/** What a class list declares, rule by rule, in the CSS the app's Tailwind (its own theme) makes of it. */
async function classRules(className: string): Promise<Record<string, string>[]> {
  const tailwind = tailwindcss({ ...tailwindConfig, content: [{ raw: `<input class="${className}">`, extension: 'html' }] });
  const css = (await postcss([tailwind]).process('@tailwind utilities;', { from: undefined })).css;
  const rules: Record<string, string>[] = [];
  postcss.parse(css).walkRules((rule) => {
    const declared: Record<string, string> = { selector: rule.selector };
    rule.walkDecls((decl) => {
      declared[decl.prop] = decl.value;
    });
    rules.push(declared);
  });
  return rules;
}

beforeEach(() => {
  getLlmBudget.mockReset();
  getLLMConfig.mockReset().mockResolvedValue(mode('on'));
  usage.summary = undefined;
  usage.byAgent = [];
  usage.since = [];
  usage.failed = false;
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('Settings → LLM usage', () => {
  it('counts from the 1st of this month, UTC', () => {
    expect(monthStart(new Date('2026-10-27T12:00:00Z'))).toBe('2026-10-01T00:00:00.000Z');
    expect(monthSoFar(new Date('2026-10-27T12:00:00Z'))).toBe('1–27 Oct');
    expect(monthSoFar(new Date('2026-11-01T00:10:00Z'))).toBe('1 Nov');
    usage.summary = SOME;
    render(<LlmUsage />);
    expect(new Set(usage.since)).toEqual(new Set([monthStart()]));
  });

  it('shows calls, spend, what succeeded and tokens, and who used them, biggest spend first', () => {
    usage.summary = SOME;
    usage.byAgent = [row('chat', 171, 300_000, 0.47), row('slo-agent', 802, 1_300_000, 1.94)];
    render(<LlmUsage />);
    expect(screen.getByText('$3.12')).toBeInTheDocument();
    expect(screen.getByText('99.4%')).toBeInTheDocument();
    expect(screen.getByText('1,276 of 1,284')).toBeInTheDocument();
    expect(screen.getByText('2.1 M')).toBeInTheDocument();
    const rows = within(screen.getByRole('table', { name: 'LLM usage by agent' })).getAllByRole('row').slice(1);
    expect(rows[0]).toHaveTextContent('SLO agent');
    expect(rows[1]).toHaveTextContent('Chat');
    expect(rows[1]).toHaveTextContent('$0.47');
  });

  it('says why it’s empty on rules, with no zero cards', async () => {
    getLLMConfig.mockResolvedValue(mode('rules'));
    usage.summary = summary({});
    render(<LlmUsage />);
    expect(await screen.findByText('No LLM calls: agents are running on rules')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'LLM' })).toHaveAttribute('href', '/settings/llm');
    expect(screen.getByRole('link', { name: 'LLM' }).parentElement).toHaveTextContent(
      /^Add a key in LLM to let them explain their reasoning and answer any question in chat\. Calls and spend appear here from the first one\.$/,
    );
    expect(screen.queryByText('Spend')).not.toBeInTheDocument();
  });

  it('says none yet with a key and no calls this month', async () => {
    usage.summary = summary({});
    render(<LlmUsage />);
    expect(await screen.findByText('No LLM calls this month')).toBeInTheDocument();
  });

  it('says it’s paused, why, and where to fix it', async () => {
    getLLMConfig.mockResolvedValue(mode('paused', { message: 'The provider rejected the API key', first_failed_at: '2026-10-31T14:02:00Z' }));
    usage.summary = SOME;
    render(<LlmUsage />);
    expect(await screen.findByText(/^Paused since /)).toBeInTheDocument();
    expect(screen.getByText(/No calls since then\. The provider rejected the API key\./)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Fix it in LLM' })).toHaveAttribute('href', '/settings/llm');
  });

  it('says it’s paused with no calls this month too: that’s what’s stopping them', async () => {
    getLLMConfig.mockResolvedValue(mode('paused', { message: 'The provider rejected the API key', first_failed_at: '2026-11-01T00:02:00Z' }));
    usage.summary = summary({});
    render(<LlmUsage />);
    expect(await screen.findByText(/^Paused since /)).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Fix it in LLM' })).toHaveAttribute('href', '/settings/llm');
    expect(screen.getByText('No LLM calls this month')).toBeInTheDocument();
  });

  it('leaves the server’s sentence as written: its case, and one full stop', async () => {
    getLLMConfig.mockResolvedValue(mode('paused', { message: 'OpenAI rejected the API key.' }));
    usage.summary = SOME;
    render(<LlmUsage />);
    expect(await screen.findByText(/^No calls since then\. OpenAI rejected the API key\.$/)).toBeInTheDocument();
  });

  it('offers Try again when it doesn’t load', () => {
    usage.failed = true;
    render(<LlmUsage />);
    expect(screen.getByText('The usage didn’t load')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });

  it('compares the hidden monthly budget with this month, not all time', async () => {
    vi.stubEnv('VITE_SHOW_HIDDEN', 'true'); // the budget is hidden
    getLlmBudget.mockResolvedValue({ monthly_budget_usd: 100, alert_threshold_pct: 80 });
    usage.summary = summary({ total_calls: 40, total_cost_usd: 500, month_to_date_calls: 40, month_to_date_cost_usd: 12.5 });
    render(<LlmUsage />);
    expect(await screen.findByText('Current month')).toBeInTheDocument();
    expect(screen.getByText('12.5% used')).toBeInTheDocument();
    expect(screen.queryByText('Cost Alert')).not.toBeInTheDocument(); // $500 all time would be 500%
  });

  it('puts focus back on Configure budget when its dialog closes with Escape', async () => {
    vi.stubEnv('VITE_SHOW_HIDDEN', 'true'); // the budget is hidden
    getLlmBudget.mockResolvedValue({ monthly_budget_usd: 100, alert_threshold_pct: 80 });
    usage.summary = SOME;
    const user = userEvent.setup();
    render(<LlmUsage />);
    const opener = await screen.findByRole('button', { name: 'Configure budget' });
    await user.click(opener);
    expect(screen.getByRole('dialog', { name: 'Configure Budget' })).toBeInTheDocument();
    await user.keyboard('{Escape}');
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument());
    await waitFor(() => expect(opener).toHaveFocus());
  });

  it('gives the budget’s two fields the ring the other fields have, on keyboard focus: 2 px of accent on the edge, no shadow ring', async () => {
    vi.stubEnv('VITE_SHOW_HIDDEN', 'true'); // the budget is hidden
    getLlmBudget.mockResolvedValue({ monthly_budget_usd: 100, alert_threshold_pct: 80 });
    usage.summary = SOME;
    const user = userEvent.setup();
    render(<LlmUsage />);
    (await screen.findByRole('button', { name: 'Configure budget' })).focus();
    await user.keyboard('{Enter}');
    const dialog = await screen.findByRole('dialog', { name: 'Configure Budget' });
    await waitFor(() => expect(within(dialog).getByRole('button', { name: 'Close' })).toHaveFocus());
    const [budget, threshold] = within(dialog).getAllByRole('spinbutton');
    // Tab, from the dialog's Close, to each field in turn
    for (const field of [budget!, threshold!]) {
      await user.tab();
      expect(field).toHaveFocus();
      const rules = await classRules(field.className);
      // What its classes draw on focus: one outline, with every part of it set, so none of the design system's ring
      // for a control with none of its own (2 px out) is left under it
      const onFocus = Object.assign({}, ...rules.filter((rule) => /:focus/.test(rule.selector!)));
      delete onFocus.selector;
      expect(onFocus).toEqual({ 'outline-style': 'solid', 'outline-width': '2px', 'outline-offset': '0px', 'outline-color': 'var(--accent)' });
      // No ring drawn as a shadow, on focus or ever
      expect(rules.flatMap(Object.keys).filter((prop) => prop === 'box-shadow' || prop.startsWith('--tw-ring'))).toEqual([]);
    }
  }, 30_000);

  it('keeps the budget hidden', () => {
    usage.summary = SOME;
    render(<LlmUsage />);
    expect(screen.queryByText('Current month')).not.toBeInTheDocument();
    expect(getLlmBudget).not.toHaveBeenCalled();
  });
});
