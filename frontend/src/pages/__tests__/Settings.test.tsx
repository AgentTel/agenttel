import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom';
import { extensions } from '@extensions';

// Settings: one page, a URL per section (/settings/<section>, mock 6).

const auth = vi.hoisted(() => ({ value: { authEnabled: false as boolean | null, user: null as { role: string } | null } }));

const LLM_CONFIG = {
  provider: 'anthropic', model: '', base_url: '', base_url_set: false, api_key_set: true,
  fallback_provider: '', background_agents_enabled: true,
};

const { getLLMConfig, listChannels, listTeam, listIngestionKeys, getIngestionStats, listAuditPage } = vi.hoisted(() => ({
  listAuditPage: vi.fn(),
  getLLMConfig: vi.fn(),
  listChannels: vi.fn(),
  listTeam: vi.fn(),
  listIngestionKeys: vi.fn(),
  getIngestionStats: vi.fn(),
}));

vi.mock('../../hooks/useAgents', () => ({ useAgents: () => ({ data: [] }) }));
vi.mock('../../auth/useAuth', () => ({ useAuth: () => auth.value }));
vi.mock('../../contexts/LLMStatusContext', () => ({ useLLMStatus: () => ({ configured: false, mode: 'rules', disabledAt: null }) }));
vi.mock('../../contexts/ThemeContext', () => ({ useTheme: () => ({ theme: 'system', setTheme: vi.fn() }) }));
vi.mock('../../contexts/PreferencesContext', () => ({
  usePreferences: () => ({
    preferences: { density: 'comfortable', dateFormat: 'relative', timezone: 'UTC' },
    setPreference: vi.fn(),
  }),
}));
vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>();
  return {
    ...actual,
    api: {
      ...actual.api,
      getHealthDetail: vi.fn(() => new Promise(() => {})),
      verifyTelemetry: vi.fn(() => new Promise(() => {})),
      getLLMConfig, listChannels, listTeam, listIngestionKeys, getIngestionStats, listAuditPage,
      getLlmRecommendations: vi.fn().mockResolvedValue([]),
      getLlmUsageByService: vi.fn().mockResolvedValue([]),
    },
  };
});
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn(), warning: vi.fn() } }));

import { Settings } from '../Settings';
import { settingsNav, settingsSections } from '../settings/sections';
import { PageTitleProvider, usePageLabel } from '../../components/layout/PageTitleContext';
import type { ExtensionNavItem } from '../../extensions/types';

/** LLM usage reads its own endpoints with fetch; everything else stays loading. */
function stubFetch() {
  const ok = (data: unknown) => Promise.resolve({ ok: true, status: 200, json: async () => ({ data, error: null }) });
  vi.stubGlobal('fetch', vi.fn((url: string) => {
    if (url.startsWith('/api/llm/usage/summary')) {
      return ok({ total_cost_usd: 1.5, total_calls: 3, successful_calls: 3, avg_latency_ms: 800, total_input_tokens: 10, total_output_tokens: 5 });
    }
    if (url.startsWith('/api/llm/usage')) return ok([]);
    if (url.startsWith('/api/llm/optimization')) return ok({});
    return new Promise(() => {});
  }));
}

function Probe() {
  const { pathname } = useLocation();
  return (
    <>
      <output data-testid="path">{pathname}</output>
      <output data-testid="label">{usePageLabel() ?? ''}</output>
    </>
  );
}

function renderAt(path: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <PageTitleProvider>
          <Routes>
            <Route path="/settings/:section" element={<Settings />} />
            <Route path="*" element={null} />
          </Routes>
          <Probe />
        </PageTitleProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const nav = () => screen.getByRole('navigation', { name: 'Settings' });
const navLabels = () => within(nav()).getAllByRole('link').map(a => a.textContent);
const title = () => screen.getByRole('heading', { level: 1 });
const path = () => screen.getByTestId('path').textContent;

beforeEach(() => {
  vi.clearAllMocks();
  auth.value = { authEnabled: false, user: null };
  getLLMConfig.mockResolvedValue(LLM_CONFIG);
  listChannels.mockResolvedValue([]);
  listTeam.mockResolvedValue([]);
  listIngestionKeys.mockResolvedValue([]);
  getIngestionStats.mockResolvedValue(null);
  listAuditPage.mockResolvedValue({ data: [], meta: { total: 0, limit: 50, offset: 0, has_more: false, next_cursor: null } });
  stubFetch();
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe('Settings: sections', () => {
  it('General: preferences and platform facts', () => {
    renderAt('/settings/general');
    expect(title()).toHaveTextContent('General');
    expect(screen.getByText('Theme')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Platform' })).toBeInTheDocument();
  });

  it('Connect your app: the freshness line and the ingest keys, without a second page header', async () => {
    renderAt('/settings/connect');
    expect(title()).toHaveTextContent('Connect your app');
    expect(await screen.findByRole('heading', { name: 'Ingest keys' }, { timeout: 5000 })).toBeInTheDocument();
    expect(screen.getByText('Checking for data…')).toBeInTheDocument();
    expect(screen.getAllByRole('heading', { level: 1 })).toHaveLength(1);
  });

  it('Agent policies: a row per agent, in plain words', () => {
    renderAt('/settings/policies');
    expect(title()).toHaveTextContent('Agent policies');
    expect(screen.getByRole('heading', { name: 'SLO agent' })).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Error Budget agent' })).toBeInTheDocument();
  });

  it('LLM: the provider config, and usage one link away in Settings', async () => {
    renderAt('/settings/llm');
    expect(title()).toHaveTextContent('LLM');
    expect(await screen.findByRole('heading', { name: 'LLM Configuration' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: /View Usage/ })).toHaveAttribute('href', '/settings/usage');
  });

  it('LLM usage: the usage page, without a second page header', async () => {
    renderAt('/settings/usage');
    expect(title()).toHaveTextContent('LLM usage');
    // A lazy chunk: under a full parallel run it can take longer than findBy's 1 s default
    expect(await screen.findByText('Total Cost', {}, { timeout: 5000 })).toBeInTheDocument();
    expect(screen.getByText(/Cost, token usage, and performance metrics/)).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'LLM Usage' })).not.toBeInTheDocument();
    expect(screen.getAllByRole('heading', { level: 1 })).toHaveLength(1);
  });

  it('Notifications: the channels', async () => {
    renderAt('/settings/notifications');
    expect(title()).toHaveTextContent('Notifications');
    expect(await screen.findByRole('heading', { name: /notification channels/i })).toBeInTheDocument();
  });

  it('Audit log: the log, under Activity', async () => {
    renderAt('/settings/audit');
    expect(title()).toHaveTextContent('Audit log');
    expect(await screen.findByText('Nothing recorded yet')).toBeInTheDocument();
  });

  it('Team: adding teammates, for an admin', async () => {
    auth.value = { authEnabled: true, user: { role: 'admin' } };
    renderAt('/settings/team');
    expect(title()).toHaveTextContent('Team');
    expect(screen.getByRole('button', { name: 'Add teammate' })).toBeInTheDocument();
  });

  it('Extension tabs: each one is a section of its own', () => {
    for (const { id, label } of extensions.settingsTabs) {
      const { unmount } = renderAt(`/settings/${id}`);
      expect(title()).toHaveTextContent(label);
      expect(within(nav()).getByRole('link', { name: label })).toHaveAttribute('aria-current', 'page');
      unmount();
    }
  });

  it('names the section in the top bar breadcrumb', () => {
    renderAt('/settings/usage');
    expect(screen.getByTestId('label')).toHaveTextContent('LLM usage');
  });
});

describe('Settings: the LLM base URL', () => {
  // It decides where the key goes: nothing the server uses can be out of sight.
  it.each([
    ['anthropic', 'https://gateway.example.com/anthropic'],
    ['openai', 'http://host.docker.internal:11434/v1'],
  ])('shows and lets you clear it on %s', async (provider, baseUrl) => {
    getLLMConfig.mockResolvedValue({ ...LLM_CONFIG, provider, base_url: baseUrl, base_url_set: true });
    renderAt('/settings/llm');

    const field = await screen.findByLabelText(/Base URL/);

    expect(field).toHaveValue(baseUrl);
    fireEvent.change(field, { target: { value: '' } });
    expect(field).toHaveValue('');
  });

  it('has none on a provider that reads none', async () => {
    getLLMConfig.mockResolvedValue({ ...LLM_CONFIG, provider: 'gemini' });
    renderAt('/settings/llm');

    await screen.findByRole('heading', { name: 'LLM Configuration' });

    expect(screen.queryByLabelText(/Base URL/)).toBeNull();
  });
});

describe('Settings: section list', () => {
  it('lists the core sections in order, each a link to its URL', () => {
    renderAt('/settings/general');
    const core = ['General', 'Connect your app', 'Agent policies', 'LLM', 'LLM usage', 'Notifications', 'Audit log'];
    expect(navLabels().filter(l => core.includes(l!))).toEqual(core);
    expect(within(nav()).getByRole('link', { name: 'Connect your app' })).toHaveAttribute('href', '/settings/connect');
    expect(within(nav()).getByRole('link', { name: 'LLM usage' })).toHaveAttribute('href', '/settings/usage');
  });

  it('groups them under Data, Agents and Activity', () => {
    renderAt('/settings/general');
    expect(within(screen.getByRole('list', { name: 'Data' })).getByRole('link', { name: 'Connect your app' })).toBeInTheDocument();
    const agents = within(screen.getByRole('list', { name: 'Agents' }));
    for (const label of ['Agent policies', 'LLM', 'LLM usage']) expect(agents.getByRole('link', { name: label })).toBeInTheDocument();
    const activity = within(screen.getByRole('list', { name: 'Activity' }));
    for (const label of ['Notifications', 'Audit log']) expect(activity.getByRole('link', { name: label })).toBeInTheDocument();
  });

  it('marks the current section, and only that one', () => {
    renderAt('/settings/llm');
    const current = within(nav()).getAllByRole('link').filter(a => a.getAttribute('aria-current') === 'page');
    expect(current.map(a => a.textContent)).toEqual(['LLM']);
  });

  it('follows a click to another section', () => {
    renderAt('/settings/general');
    fireEvent.click(within(nav()).getByRole('link', { name: 'Agent policies' }));
    expect(path()).toBe('/settings/policies');
    expect(title()).toHaveTextContent('Agent policies');
  });

  it('lists extension pages in the settings group as links to their own path', () => {
    renderAt('/settings/general');
    for (const item of extensions.navItems.filter(i => i.group === 'settings')) {
      expect(within(nav()).getByRole('link', { name: item.label })).toHaveAttribute('href', item.to);
    }
  });

  it('becomes a select on a phone, which navigates', () => {
    renderAt('/settings/general');
    const select = screen.getByRole('combobox', { name: 'Settings section' });
    expect(select).toHaveValue('/settings/general');
    fireEvent.change(select, { target: { value: '/settings/llm' } });
    expect(path()).toBe('/settings/llm');
    expect(title()).toHaveTextContent('LLM');
  });

  it('has no old tab row', () => {
    renderAt('/settings/general');
    expect(screen.queryByRole('navigation', { name: 'Settings tabs' })).not.toBeInTheDocument();
  });
});

describe('Settings: who sees what', () => {
  it('sends an unknown section to General', () => {
    renderAt('/settings/no-such-section');
    expect(path()).toBe('/settings/general');
    expect(title()).toHaveTextContent('General');
  });

  it('hides Team from people who are not admins, and sends them to General', () => {
    auth.value = { authEnabled: true, user: { role: 'viewer' } };
    renderAt('/settings/team');
    expect(path()).toBe('/settings/general');
    expect(within(nav()).queryByRole('link', { name: 'Team' })).not.toBeInTheDocument();
  });

  it('hides Team when sign-in is off', () => {
    renderAt('/settings/general');
    expect(within(nav()).queryByRole('link', { name: 'Team' })).not.toBeInTheDocument();
  });

  it('lists Team second for an admin', () => {
    auth.value = { authEnabled: true, user: { role: 'admin' } };
    renderAt('/settings/general');
    expect(navLabels().slice(0, 2)).toEqual(['General', 'Team']);
  });

  it('lists the audit log for everyone, read-only', () => {
    auth.value = { authEnabled: true, user: { role: 'viewer' } };
    renderAt('/settings/audit');
    expect(path()).toBe('/settings/audit');
    expect(within(nav()).getByRole('link', { name: 'Audit log' })).toHaveAttribute('href', '/settings/audit');
  });
});

describe('Settings: hidden for launch', () => {
  it('has no Business value or Digest section', () => {
    renderAt('/settings/general');
    expect(within(nav()).queryByRole('link', { name: 'Business value' })).not.toBeInTheDocument();
    expect(within(nav()).queryByRole('link', { name: 'Digest' })).not.toBeInTheDocument();
  });

  it('sends their URLs to General', () => {
    renderAt('/settings/digest');
    expect(path()).toBe('/settings/general');
  });

  it('shows them on the dev server for review', () => {
    vi.stubEnv('VITE_SHOW_HIDDEN', 'true');
    renderAt('/settings/business-value');
    expect(title()).toHaveTextContent('Business value');
    expect(within(nav()).getByRole('link', { name: 'Digest' })).toHaveAttribute('href', '/settings/digest');
  });
});

describe('Settings: sections from extensions', () => {
  const item = (label: string, after: string): ExtensionNavItem => ({ to: `/${label.toLowerCase()}`, label, icon: null, group: 'settings', after });

  it('puts extension tabs at the end of Agents', () => {
    const sections = settingsSections({ isAdmin: false, extensionTabs: [{ id: 'x', label: 'X' }] });
    expect(sections.map(s => s.id)).toEqual(['general', 'connect', 'policies', 'llm', 'usage', 'x', 'notifications', 'audit']);
    expect(sections.find(s => s.id === 'x')?.group).toBe('Agents');
  });

  it('places a nav item after the label it names, matched without case, else at the end', () => {
    const sections = settingsSections({ isAdmin: false, extensionTabs: [] });
    const entries = settingsNav(sections, [
      item('Routing', 'LLM Usage'),
      item('Second', 'LLM Usage'),
      item('Elsewhere', 'Nothing by this name'),
      { ...item('Main', 'LLM'), group: 'main' },
    ]);
    expect(entries.map(e => e.label)).toEqual(
      ['General', 'Connect your app', 'Agent policies', 'LLM', 'LLM usage', 'Routing', 'Second', 'Notifications', 'Audit log', 'Elsewhere'],
    );
    expect(entries.find(e => e.label === 'Routing')).toEqual({ to: '/routing', label: 'Routing', group: 'Agents' });
    expect(entries.find(e => e.label === 'Elsewhere')?.group).toBe('Activity');
  });
});
