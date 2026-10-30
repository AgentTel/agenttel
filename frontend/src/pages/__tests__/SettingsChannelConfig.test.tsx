import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

// Settings → Notifications shows each channel's config_display: the config with
// secrets masked (headers included), as GET /api/notifications/channels serves it.
// A URL shows the registrable part of its host plus its last 4 characters.

const { listChannels } = vi.hoisted(() => ({ listChannels: vi.fn() }));

vi.mock('../../hooks/useAgents', () => ({ useAgents: () => ({ data: [] }) }));
vi.mock('../../auth/useAuth', () => ({ useAuth: () => ({ authEnabled: false, user: null }) }));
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
    api: { ...actual.api, getHealthDetail: vi.fn(() => new Promise(() => {})), listChannels },
  };
});

import { Settings } from '../Settings';
import { PageTitleProvider } from '../../components/layout/PageTitleContext';

const webhook = (fields: Record<string, unknown>) => ({ id: 'ch-1', channel_type: 'webhook', enabled: true, ...fields });

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  listChannels.mockReset();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

/** Settings has a URL per section: open /settings/notifications. */
function openNotifications() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/settings/notifications']}>
        <PageTitleProvider>
          <Routes>
            <Route path="/settings/:section" element={<Settings />} />
          </Routes>
        </PageTitleProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe('Settings: notification channel config', () => {
  it('shows config_display, with headers as JSON', async () => {
    listChannels.mockResolvedValue([webhook({
      // Different from config_display only to show which one is read.
      config: { url: 'https://alerts.example.com/hooks/not-a-real-token-9z8y' },
      config_display: {
        url: 'example.com/…9z8y',
        headers: { 'X-Honeycomb-Team': '…h7k2', 'Content-Type': 'application/json' },
      },
    })]);
    openNotifications();

    expect(await screen.findByText('example.com/…9z8y')).toBeInTheDocument();
    expect(screen.getByText('{"X-Honeycomb-Team":"…h7k2","Content-Type":"application/json"}')).toBeInTheDocument();
    expect(screen.queryByText(/not-a-real-token/)).not.toBeInTheDocument();
  });

  it('falls back to config from a server without config_display', async () => {
    listChannels.mockResolvedValue([webhook({ config: { url: 'example.com/…9z8y' } })]);
    openNotifications();

    expect(await screen.findByText('example.com/…9z8y')).toBeInTheDocument();
  });
});
