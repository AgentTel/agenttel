import { describe, it, expect, vi, beforeEach } from 'vitest';
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { AccessError, type AgentInfo } from '../../api/client';
import { WriteAccessProvider, type WriteAccessInput } from '../../ui/WriteAccess';

// Settings → Agent policies (mock 6, M6b 4): "Ask me first", "Act on its own" and
// "Off: record only", Ask me first by default; a change saves at once with Undo, a failed save goes back.

const { listAgents, patchAgentConfig, toastDone, toastFailed, toastRefused } = vi.hoisted(() => ({
  listAgents: vi.fn(),
  patchAgentConfig: vi.fn(),
  toastDone: vi.fn(),
  toastFailed: vi.fn(),
  toastRefused: vi.fn(),
}));

vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>();
  return { ...actual, api: { ...actual.api, listAgents, patchAgentConfig } };
});
vi.mock('../../ui/toast', () => ({ toastDone, toastFailed, toastRefused }));

import { PoliciesSection } from '../settings/PoliciesSection';

function agent(id: string, policy: string, extra: Partial<AgentInfo> = {}): AgentInfo {
  return {
    id, name: id, description: '', status: 'running',
    config: { loop_interval_seconds: 60, policy, enabled: true },
    last_run: new Date(Date.now() - 12_000).toISOString(),
    ...extra,
  } as AgentInfo;
}

function renderPolicies(access: WriteAccessInput = { readOnlyDemo: false, role: 'admin' }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <WriteAccessProvider {...access}>
        <PoliciesSection />
      </WriteAccessProvider>
    </QueryClientProvider>,
  );
}

const sloSelect = () => screen.getByLabelText('SLO agent') as HTMLSelectElement;
/** One agent's row: other builds list more agents. */
const row = (label: string) => within(screen.getByLabelText(label).closest('div.grid') as HTMLElement);

beforeEach(() => {
  vi.clearAllMocks();
  // Like the server: a saved policy is what the next read returns
  const saved = [agent('slo-agent', 'require-approval'), agent('error-budget-agent', 'auto-approve', { last_run: null, status: 'stopped' })];
  listAgents.mockImplementation(async () => saved.map(a => ({ ...a, config: { ...a.config } })));
  patchAgentConfig.mockImplementation(async (id: string, { policy }: { policy: string }) => {
    saved.find(a => a.id === id)!.config.policy = policy;
    return { updated: true };
  });
});

describe('Settings → Agent policies', () => {
  it('names each agent, what it does, how it runs, and its policy in plain words', async () => {
    renderPolicies();
    await waitFor(() => expect(sloSelect()).toBeEnabled());
    const slo = row('SLO agent');
    const eb = row('Error Budget agent');
    expect(slo.getByText('Creates SLOs for your operations and changes their targets.')).toBeInTheDocument();
    expect(eb.getByText('Records deploy freezes and raises budget warnings.')).toBeInTheDocument();
    expect(slo.getByText(/^Running · last cycle just now/)).toBeInTheDocument();
    expect(eb.getByText('Stopped · no cycle yet')).toBeInTheDocument();

    expect(sloSelect().value).toBe('require-approval');
    expect([...sloSelect().options].map(o => o.text)).toEqual(['Ask me first', 'Act on its own', 'Off: record only']);
    expect(slo.getByText('It proposes; you accept or decline in Decisions.')).toBeInTheDocument();
    expect(eb.getByText('It acts, then records what it did in the audit log.')).toBeInTheDocument();
  });

  it('defaults to Ask me first when an agent has no policy saved', async () => {
    listAgents.mockResolvedValue([agent('slo-agent', undefined as unknown as string)]);
    renderPolicies();
    await waitFor(() => expect(sloSelect()).toBeEnabled());
    expect(sloSelect().value).toBe('require-approval');
  });

  it('saves a change at once, says so, and offers Undo', async () => {
    renderPolicies();
    await waitFor(() => expect(sloSelect()).toBeEnabled());
    fireEvent.change(sloSelect(), { target: { value: 'auto-approve' } });

    await waitFor(() => expect(sloSelect().value).toBe('auto-approve'));
    await waitFor(() => expect(patchAgentConfig).toHaveBeenCalledWith('slo-agent', { policy: 'auto-approve' }));
    await waitFor(() => expect(toastDone).toHaveBeenCalledWith('Saved: SLO agent · Act on its own', { undo: expect.any(Function) }));

    toastDone.mock.calls[0]![1].undo();
    await waitFor(() => expect(patchAgentConfig).toHaveBeenLastCalledWith('slo-agent', { policy: 'require-approval' }));
  });

  it('puts the old value back when the save fails, and says why', async () => {
    patchAgentConfig.mockRejectedValue(new Error('policy must be one of: auto-approve, disabled, require-approval'));
    renderPolicies();
    await waitFor(() => expect(sloSelect()).toBeEnabled());
    fireEvent.change(sloSelect(), { target: { value: 'auto-approve' } });

    await waitFor(() => expect(toastFailed).toHaveBeenCalledWith("Couldn’t save the SLO agent's policy", expect.stringContaining('policy must be')));
    expect(sloSelect().value).toBe('require-approval');
  });

  it('says plainly when the server refuses who is asking', async () => {
    patchAgentConfig.mockRejectedValue(new AccessError('forbidden_role', 'Operators and admins only'));
    renderPolicies();
    await waitFor(() => expect(sloSelect()).toBeEnabled());
    fireEvent.change(sloSelect(), { target: { value: 'auto-approve' } });
    await waitFor(() => expect(toastRefused).toHaveBeenCalledWith('forbidden_role', 'Operators and admins only'));
    expect(toastFailed).not.toHaveBeenCalled();
  });

  it('is read-only for a viewer: the values show, and the action explains', async () => {
    renderPolicies({ readOnlyDemo: false, role: 'viewer' });
    await row('SLO agent').findByText(/^Running · last cycle/);
    expect(sloSelect()).toBeDisabled();
    expect(sloSelect().value).toBe('require-approval');
    expect(screen.getByText('Policies are read-only for you.')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Change a policy' }));
    expect(await screen.findByText(/Only an admin can change this/)).toBeInTheDocument();
    expect(patchAgentConfig).not.toHaveBeenCalled();
  });

  it('is read-only in the live demo too', async () => {
    renderPolicies({ readOnlyDemo: true, role: 'viewer' });
    await row('SLO agent').findByText(/^Running · last cycle/);
    expect(sloSelect()).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Change a policy' }));
    expect(await screen.findByText(/read-only demo/)).toBeInTheDocument();
  });

  it('shows a value saved elsewhere as itself rather than as a policy it isn’t', async () => {
    listAgents.mockResolvedValue([agent('slo-agent', 'disabled')]);
    renderPolicies();
    await waitFor(() => expect(sloSelect()).toBeEnabled());
    expect(sloSelect().selectedOptions[0]!.text).toBe('Off: not running');
  });

  it('offers to try again when the agents fail to load', async () => {
    listAgents.mockRejectedValueOnce(new Error('API error: 500'));
    renderPolicies();
    fireEvent.click(await screen.findByRole('button', { name: 'Try again' }));
    await waitFor(() => expect(sloSelect()).toBeEnabled());
  });

  it('is an admin’s to change: for an operator it reads, and explains', async () => {
    renderPolicies({ readOnlyDemo: false, role: 'operator' });
    await waitFor(() => expect(sloSelect().value).toBe('require-approval'));
    expect(sloSelect()).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Change a policy' }));
    expect(await screen.findByText(/Only an admin can change this/)).toBeInTheDocument();
    expect(patchAgentConfig).not.toHaveBeenCalled();
  });

  it('offers "Off: record only", saying what it does', async () => {
    renderPolicies();
    await waitFor(() => expect(sloSelect()).toBeEnabled());
    expect([...sloSelect().options].map(o => o.text)).toEqual(['Ask me first', 'Act on its own', 'Off: record only']);
    fireEvent.change(sloSelect(), { target: { value: 'record-only' } });
    await waitFor(() => expect(patchAgentConfig).toHaveBeenCalledWith('slo-agent', { policy: 'record-only' }));
    expect(row('SLO agent').getByText(/never acts and never asks you/)).toBeInTheDocument();
  });

  it('shows an agent already on record-only as that choice', async () => {
    listAgents.mockResolvedValue([agent('slo-agent', 'record-only')]);
    renderPolicies();
    await waitFor(() => expect(sloSelect().value).toBe('record-only'));
    expect(sloSelect().selectedOptions[0]!.text).toBe('Off: record only');
    expect(row('SLO agent').getByText(/never acts and never asks you/)).toBeInTheDocument();
  });

  it('keeps "disabled" apart from record-only: it isn’t running', async () => {
    listAgents.mockResolvedValue([agent('slo-agent', 'disabled')]);
    renderPolicies();
    await waitFor(() => expect(sloSelect().value).toBe('disabled'));
    expect(sloSelect().selectedOptions[0]!.text).toBe('Off: not running');
  });
});
