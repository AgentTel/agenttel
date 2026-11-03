import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter, Route, Routes } from 'react-router-dom';

// Hidden: Business Value and Digest store or send nothing, Density, Date
// Format and Timezone are read by nothing, and the open-source build has no tenants.

vi.mock('../../hooks/useAgents', () => ({ useAgents: () => ({ data: [] }) }));
vi.mock('../../auth/useAuth', () => ({ useAuth: () => ({ authEnabled: false, user: null }) }));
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
  return { ...actual, api: { ...actual.api, getHealthDetail: vi.fn(() => new Promise(() => {})) } };
});

import { Settings } from '../Settings';

function renderGeneral() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/settings/general']}>
        <Routes>
          <Route path="/settings/:section" element={<Settings />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const nav = () => within(screen.getByRole('navigation', { name: 'Settings' }));

beforeEach(() => {
  vi.stubGlobal('fetch', vi.fn(() => new Promise(() => {})));
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

describe('Settings: hidden features', () => {
  it('has no Business Value or Digest section, preferences other than theme, or Tenant card', () => {
    renderGeneral();

    expect(nav().getByRole('link', { name: 'General' })).toBeInTheDocument();
    expect(nav().getByRole('link', { name: 'LLM' })).toBeInTheDocument();
    expect(nav().queryByRole('link', { name: 'Business value' })).not.toBeInTheDocument();
    expect(nav().queryByRole('link', { name: 'Digest' })).not.toBeInTheDocument();
    expect(screen.getByText('Theme')).toBeInTheDocument();
    expect(screen.queryByText('Density')).not.toBeInTheDocument();
    expect(screen.queryByText('Timezone')).not.toBeInTheDocument();
    expect(screen.queryByText('Tenant')).not.toBeInTheDocument();
  });

  it('shows them on the dev server for review', () => {
    vi.stubEnv('VITE_SHOW_HIDDEN', 'true');
    renderGeneral();

    expect(nav().getByRole('link', { name: 'Business value' })).toBeInTheDocument();
    expect(nav().getByRole('link', { name: 'Digest' })).toBeInTheDocument();
    expect(screen.getByLabelText('Date format')).toBeInTheDocument();
  });
});
