import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, waitFor } from '@testing-library/react';
import { MemoryRouter, Route, Routes } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render as rtlRender, screen } from '@testing-library/react';
import { render } from '../../test/utils';

const { patchAgentConfig, analyzeServiceForSlos, listAgents } = vi.hoisted(() => ({
  patchAgentConfig: vi.fn().mockResolvedValue({}),
  analyzeServiceForSlos: vi.fn().mockResolvedValue({}),
  listAgents: vi.fn(),
}));

vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>();
  return { ...actual, api: { ...actual.api, patchAgentConfig, analyzeServiceForSlos, listAgents } };
});
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }));

import { StepMeetAgents } from '../Onboarding';
import { AgentDetailRouter } from '../AgentDetailRouter';
import { CoverageGapsCard } from '../../components/feed/CoverageGapsCard';

beforeEach(() => vi.clearAllMocks());

describe('Onboarding: Meet your agents', () => {
  it('saves every agent with the policy values the API accepts', async () => {
    const onNext = vi.fn();
    render(<StepMeetAgents onNext={onNext} onSkip={vi.fn()} />);
    fireEvent.click(screen.getByText('Start with these settings'));
    await waitFor(() => expect(onNext).toHaveBeenCalled());
    expect(patchAgentConfig).toHaveBeenCalledWith('slo-agent', { policy: 'require-approval' });
    expect(patchAgentConfig).toHaveBeenCalledWith('error-budget-agent', { policy: 'require-approval' });
  });

  it('saves Disabled instead of skipping it', async () => {
    render(<StepMeetAgents onNext={vi.fn()} onSkip={vi.fn()} />);
    fireEvent.click(screen.getAllByLabelText('Disabled')[0]);
    fireEvent.click(screen.getByText('Start with these settings'));
    await waitFor(() => expect(patchAgentConfig).toHaveBeenCalledWith('slo-agent', { policy: 'disabled' }));
  });
});

describe('Coverage gaps: Set up now', () => {
  it('queues an SLO analysis for the service', async () => {
    render(<CoverageGapsCard gaps={[{ serviceName: 'checkout-api', missingItems: ['SLO'], readinessPct: 60 }]} />);
    fireEvent.click(screen.getByText(/Set up now/));
    await waitFor(() => expect(analyzeServiceForSlos).toHaveBeenCalledWith('checkout-api'));
  });
});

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
