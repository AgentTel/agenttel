import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';

// Settings → General: the theme, and what this server runs.

const state = vi.hoisted(() => ({
  theme: 'system',
  setTheme: vi.fn(),
  llm: { configured: false as boolean | null, mode: 'rules' as 'rules' | 'paused' | null, disabledAt: null as string | null },
  agents: { data: undefined as { status: string }[] | undefined, isPending: true, isError: false },
  getHealthDetail: vi.fn(),
}));

vi.mock('../../contexts/ThemeContext', () => ({ useTheme: () => ({ theme: state.theme, setTheme: state.setTheme }) }));
vi.mock('../../contexts/LLMStatusContext', () => ({ useLLMStatus: () => state.llm }));
vi.mock('../../contexts/PreferencesContext', () => ({
  usePreferences: () => ({ preferences: { density: 'comfortable', dateFormat: 'relative', timezone: 'UTC' }, setPreference: vi.fn() }),
}));
vi.mock('../../hooks/useAgents', () => ({ useAgents: () => state.agents }));
vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>();
  return { ...actual, api: { ...actual.api, getHealthDetail: state.getHealthDetail } };
});

import { GeneralSection } from '../settings/GeneralSection';

function renderGeneral() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <GeneralSection />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const platform = () => within(screen.getByRole('heading', { name: 'Platform' }).closest('div')!.parentElement!);
/** The <dd> after the <dt> with this label. */
const factOf = (label: string) => platform().getByText(label).nextElementSibling as HTMLElement;

beforeEach(() => {
  state.theme = 'system';
  state.setTheme.mockReset();
  state.llm = { configured: false, mode: 'rules', disabledAt: null };
  state.agents = { data: [{ status: 'running' }, { status: 'running' }, { status: 'stopped' }], isPending: false, isError: false };
  state.getHealthDetail.mockResolvedValue({
    status: 'ok', version: '0.1.0',
    database: { status: 'connected', backend: 'postgres' },
    telemetry_store: { status: 'connected', backend: 'clickhouse' },
  });
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ uptime_seconds: 3 * 86400 + 4 * 3600 }) })));
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('Settings → General', () => {
  it('sets the theme with one control, saved in this browser', () => {
    renderGeneral();
    const theme = screen.getByRole('group', { name: 'Theme' });
    expect(within(theme).getByRole('button', { name: 'System' })).toHaveAttribute('aria-pressed', 'true');
    expect(screen.getByText('saved in this browser')).toBeInTheDocument();
    fireEvent.click(within(theme).getByRole('button', { name: 'Dark' }));
    expect(state.setTheme).toHaveBeenCalledWith('dark');
  });

  it('says what this server runs: version, storage, LLM mode, agents and uptime', async () => {
    renderGeneral();
    expect(await platform().findByText('0.1.0')).toBeInTheDocument();
    expect(factOf('Storage')).toHaveTextContent('PostgreSQL + ClickHouse');
    expect(factOf('Agents')).toHaveTextContent('2 running');
    expect(await platform().findByText('3 d 4 h')).toBeInTheDocument();
    expect(platform().getByRole('link', { name: 'Rules mode' })).toHaveAttribute('href', '/settings/llm');
  });

  // Uptime is time elapsed, like a span of data, so it rounds down as formatDataSpan does and never claims more
  it.each([
    [23 * 3600 + 40 * 60, '23 h'],
    [59 * 60 + 40, '59 min'],
    [9 * 86400 + 23 * 3600 + 40 * 60, '9 d 23 h'],
  ])('rounds the uptime down: %i s up reads %s', async (seconds, text) => {
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ uptime_seconds: seconds }) })));
    renderGeneral();
    expect(await platform().findByText('0.1.0')).toBeInTheDocument();
    expect(await platform().findByText(text)).toBe(factOf('Up'));
  });

  it('reads the uptime of a server that answers 503 because its database or Redis does not', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => ({
      ok: false, status: 503, json: async () => ({ status: 'degraded', uptime_seconds: 23 * 3600 + 40 * 60 }),
    })));
    renderGeneral();
    expect(await platform().findByText('23 h')).toBe(factOf('Up'));
  });

  it('names the LLM mode: on, or paused since when', () => {
    state.llm = { configured: true, mode: null, disabledAt: null };
    const { unmount } = renderGeneral();
    expect(platform().getByRole('link', { name: 'LLM reasoning on' })).toBeInTheDocument();
    unmount();

    state.llm = { configured: true, mode: 'paused', disabledAt: new Date(Date.now() - 5 * 60_000).toISOString() };
    renderGeneral();
    expect(platform().getByRole('link', { name: /^Paused since 5 min ago/ })).toBeInTheDocument();
  });

  it('says Unavailable when the server cannot say, never a made-up value', async () => {
    state.getHealthDetail.mockRejectedValue(new Error('API error: 500'));
    state.agents = { data: undefined, isPending: false, isError: true };
    vi.stubGlobal('fetch', vi.fn(async () => ({ ok: false, status: 503, json: async () => ({}) })));
    renderGeneral();
    await vi.waitFor(() => expect(platform().getAllByText('Unavailable')).toHaveLength(5));
    expect(factOf('Version')).toHaveTextContent('Unavailable');
    expect(factOf('Up')).toHaveTextContent('Unavailable');
    expect(factOf('Telemetry history')).toHaveTextContent('Unavailable');
  });

  it('shows a placeholder while loading', () => {
    state.getHealthDetail.mockReturnValue(new Promise(() => {}));
    renderGeneral();
    expect(factOf('Version')).toHaveTextContent('…');
    expect(factOf('Telemetry history')).toHaveTextContent('…');
  });

  describe('telemetry history', () => {
    const health = (over: object) => ({
      status: 'ok', version: '0.1.0',
      database: { status: 'connected', backend: 'postgres' },
      telemetry_store: { status: 'connected', backend: 'clickhouse' },
      ...over,
    });

    it('says how much there is and since when', async () => {
      const from = new Date(Date.now() - 4 * 86_400_000);
      state.getHealthDetail.mockResolvedValue(health({ history_from: from.toISOString() }));
      renderGeneral();
      await platform().findByText('0.1.0');
      expect(factOf('Telemetry history').textContent).toMatch(/^4 days, since \d{1,2} [A-Z][a-z]{2}/);
    });

    it('says No data when the server has no start to give', async () => {
      state.getHealthDetail.mockResolvedValue(health({ history_from: null }));
      renderGeneral();
      await platform().findByText('0.1.0');
      expect(factOf('Telemetry history')).toHaveTextContent('No data');
    });

    it('says Unavailable when the telemetry store is down, not No data', async () => {
      state.getHealthDetail.mockResolvedValue(health({ history_from: null, telemetry_store: { status: 'unavailable', backend: 'clickhouse' } }));
      renderGeneral();
      await platform().findByText('0.1.0');
      expect(factOf('Telemetry history')).toHaveTextContent('Unavailable');
    });
  });

  it('keeps date format, timezone and the Tenant card hidden', () => {
    renderGeneral();
    expect(screen.queryByLabelText('Date format')).not.toBeInTheDocument();
    expect(screen.queryByLabelText('Timezone')).not.toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'Tenant' })).not.toBeInTheDocument();
  });
});
