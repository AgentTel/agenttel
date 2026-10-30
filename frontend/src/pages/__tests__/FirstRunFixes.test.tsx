import { describe, it, expect, vi, beforeEach } from 'vitest';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render as rtlRender, screen } from '@testing-library/react';

const { listAgents } = vi.hoisted(() => ({
  listAgents: vi.fn(),
}));

vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>();
  return { ...actual, api: { ...actual.api, listAgents } };
});
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }));

import { AgentDetailRouter } from '../AgentDetailRouter';

beforeEach(() => vi.clearAllMocks());

describe('Agent pages', () => {
  function renderAt(path: string) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    return rtlRender(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/agents/:agentId" element={<AgentDetailRouter />} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );
  }

  it('shows "not found" for an agent id that does not exist', async () => {
    listAgents.mockResolvedValue([{ id: 'slo-agent', name: 'SLO Agent' }]);
    renderAt('/agents/no-such-agent');
    expect(await screen.findByText(/no agent called "no-such-agent"/)).toBeInTheDocument();
  });
});
