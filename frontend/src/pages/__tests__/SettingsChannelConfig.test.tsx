import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { fireEvent, screen } from '@testing-library/react';
import { render } from '../../test/utils';

// Settings → Notifications shows each channel's config_display: the config with
// secrets masked (headers included), as GET /api/notifications/channels serves it.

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

const webhook = (fields: Record<string, unknown>) => ({ id: 'ch-1', channel_type: 'webhook', enabled: true, ...fields });

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
  listChannels.mockReset();
});

afterEach(() => {
  vi.unstubAllGlobals();
});

async function openNotifications() {
  render(<Settings />);
  fireEvent.click(screen.getByRole('button', { name: 'Notifications' }));
}

describe('Settings: notification channel config', () => {
  it('shows config_display, with headers as JSON', async () => {
    listChannels.mockResolvedValue([webhook({
      // Different from config_display only to show which one is read.
      config: { url: 'https://alerts.example.com/hooks/not-a-real-token-9z8y' },
      config_display: {
        url: 'alerts.example.com/…9z8y',
        headers: { 'X-Honeycomb-Team': '…h7k2', 'Content-Type': 'application/json' },
      },
    })]);
    await openNotifications();

    expect(await screen.findByText('alerts.example.com/…9z8y')).toBeInTheDocument();
    expect(screen.getByText('{"X-Honeycomb-Team":"…h7k2","Content-Type":"application/json"}')).toBeInTheDocument();
    expect(screen.queryByText(/not-a-real-token/)).not.toBeInTheDocument();
  });

  it('falls back to config from a server without config_display', async () => {
    listChannels.mockResolvedValue([webhook({ config: { url: 'alerts.example.com/…9z8y' } })]);
    await openNotifications();

    expect(await screen.findByText('alerts.example.com/…9z8y')).toBeInTheDocument();
  });
});
