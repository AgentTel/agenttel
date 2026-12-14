import { describe, it, expect, vi, beforeEach } from 'vitest';
import userEvent from '@testing-library/user-event';
import { render, screen, waitFor, within } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { FieldError, type LLMConfig, type LlmStatus } from '../../api/client';
import { WriteAccessProvider, type WriteAccessInput } from '../../ui/WriteAccess';

// Settings → LLM: the agents' mode in plain words, a key per provider, and
// only under "Local or other" a server address and a model name.

const { getLLMConfig, updateLLMConfig, testLlmConnection, getMe, refresh, toastDone, toastFailed } = vi.hoisted(() => ({
  getMe: vi.fn(),
  getLLMConfig: vi.fn(),
  updateLLMConfig: vi.fn(),
  testLlmConnection: vi.fn(),
  refresh: vi.fn(),
  toastDone: vi.fn(),
  toastFailed: vi.fn(),
}));

vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>();
  return { ...actual, api: { ...actual.api, getLLMConfig, updateLLMConfig, testLlmConnection, getMe } };
});
vi.mock('../../contexts/LLMStatusContext', () => ({ useLLMStatus: () => ({ refresh }) }));
vi.mock('../../ui/toast', () => ({ toastDone, toastFailed, toastRefused: vi.fn() }));

import { LlmSection } from '../settings/LlmSection';

const STATUS: LlmStatus = {
  mode: 'on', reason: null, reason_label: null, message: null, first_failed_at: null, last_try_at: null, next_try_at: null,
  last_call_at: '2026-10-31T10:00:00Z', provider: 'anthropic', model: 'claude-sonnet-4-5',
};
const config = (over: Partial<LLMConfig> = {}): LLMConfig => ({
  provider: 'anthropic', model: '', base_url: '', base_url_set: false, api_key_set: true,
  fallback_provider: '', background_agents_enabled: true, status: STATUS, ...over,
});
const RULES = config({ api_key_set: false, status: { ...STATUS, mode: 'rules', last_call_at: null } });
const PAUSED = config({
  llm_disabled: true,
  status: {
    ...STATUS, mode: 'paused', reason: 'invalid_key', reason_label: 'Invalid key', message: 'The provider rejected the API key',
    first_failed_at: '2026-10-31T10:00:00Z', last_try_at: '2026-10-31T10:25:00Z', next_try_at: '2026-10-31T10:30:00Z',
  },
});
const COMPAT = config({ provider: 'openai', model: 'llama3', base_url: 'http://ollama:11434/v1', base_url_set: true });

function renderSection(access: WriteAccessInput = { readOnlyDemo: false, role: 'admin' }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <WriteAccessProvider {...access}>
        <LlmSection />
      </WriteAccessProvider>
    </QueryClientProvider>,
  );
}

const provider = async () => {
  const select = await screen.findByLabelText('Provider') as HTMLSelectElement;
  // Not editable until who's asking is known
  await waitFor(() => expect(getMe).toHaveBeenCalled());
  return select;
};
const editable = () => waitFor(() => expect(screen.getByLabelText('Provider')).toBeEnabled());
const save = () => screen.getByRole('button', { name: 'Save' });

beforeEach(() => {
  vi.clearAllMocks();
  getLLMConfig.mockResolvedValue(config());
  getMe.mockResolvedValue({ is_platform_admin: true });
});

describe('Settings → LLM', () => {
  it('offers four choices, and a vendor asks only for a key', async () => {
    renderSection();
    const select = await provider();
    expect([...select.options].map(o => o.text)).toEqual(['Anthropic', 'OpenAI', 'Google Gemini', 'Local or other (OpenAI-compatible)']);
    expect(screen.queryByLabelText('Server address')).not.toBeInTheDocument();
    expect(screen.queryByLabelText(/Model/)).not.toBeInTheDocument();
    expect(screen.getByLabelText('API key')).toBeInTheDocument();
  });

  it('asks for the address and the model only under the fourth choice, and shows a saved one as it', async () => {
    getLLMConfig.mockResolvedValue(COMPAT);
    renderSection();
    expect((await provider()).value).toBe('compat');
    expect(screen.getByLabelText('Server address')).toHaveValue('http://ollama:11434/v1');
    expect(screen.getByLabelText('Model name')).toHaveValue('llama3');
  });

  it('says a key is needed on a provider change, and Save waits for it', async () => {
    updateLLMConfig.mockResolvedValue(config({ provider: 'openai', status: { ...STATUS, model: 'gpt-4o' } }));
    const user = userEvent.setup();
    renderSection();
    await provider();
    await editable();
    await user.selectOptions(await provider(), 'openai');
    expect(screen.getByText('Each provider needs its own key: paste one below before you save.')).toBeInTheDocument();
    expect(screen.getByText('Paste the key for OpenAI to save this change.')).toBeInTheDocument();
    expect(save()).toBeDisabled();
    await user.type(screen.getByLabelText('API key'), 'sk-new');
    expect(screen.queryByText('Paste the key for OpenAI to save this change.')).not.toBeInTheDocument();
    await user.click(save());
    await waitFor(() => expect(updateLLMConfig).toHaveBeenCalledWith({ provider: 'openai', api_key: 'sk-new' }));
    expect(toastDone).toHaveBeenCalledWith('Saved. Agents use gpt-4o from their next cycle.');
    expect(refresh).toHaveBeenCalled();
  });

  it('going back to the saved provider leaves nothing to save', async () => {
    getLLMConfig.mockResolvedValue(COMPAT);
    const user = userEvent.setup();
    renderSection();
    await provider();
    await editable();
    await user.selectOptions(await provider(), 'anthropic');
    await user.selectOptions(await provider(), 'compat');
    expect(screen.getByLabelText('Server address')).toHaveValue('http://ollama:11434/v1');
    expect(screen.getByLabelText('Model name')).toHaveValue('llama3');
    expect(save()).toBeDisabled();
    expect(screen.queryByText(/Paste the key/)).not.toBeInTheDocument();
  });

  it('shows the key 422 on the key field and keeps what was typed', async () => {
    const message = 'This changes where the saved API key goes: type the key in the same request';
    updateLLMConfig.mockRejectedValue(new FieldError('invalid_llm_setting', 'api_key', message));
    const user = userEvent.setup();
    renderSection();
    await provider();
    await editable();
    await user.selectOptions(await provider(), 'openai');
    await user.type(screen.getByLabelText('API key'), 'sk-typed');
    await user.click(save());
    expect(await screen.findByRole('alert')).toHaveTextContent(message);
    expect(screen.getByLabelText('API key')).toHaveValue('sk-typed');
    expect(toastFailed).not.toHaveBeenCalled();
    expect(save()).toBeEnabled();
  });

  it('shows a refused address on its own field', async () => {
    getLLMConfig.mockResolvedValue(COMPAT);
    updateLLMConfig.mockRejectedValue(new FieldError('invalid_base_url', 'base_url', 'That address doesn’t parse'));
    const user = userEvent.setup();
    renderSection();
    await editable();
    const address = await screen.findByLabelText('Server address');
    await user.clear(address);
    await user.type(address, 'http://other/v1');
    await user.type(screen.getByLabelText('API key'), 'ollama');
    await user.click(save());
    expect(within(address.parentElement as HTMLElement).getByRole('alert', { hidden: false })).toHaveTextContent('That address doesn’t parse');
  });

  it('replaces a saved key without showing it, and can keep it after all', async () => {
    const user = userEvent.setup();
    renderSection();
    await editable();
    expect(await screen.findByDisplayValue('•••••••• saved')).toHaveAttribute('readonly');
    await user.click(screen.getByRole('button', { name: 'Replace' }));
    expect(screen.getByLabelText('API key')).toHaveValue('');
    await user.click(screen.getByRole('button', { name: 'Keep saved' }));
    expect(screen.getByDisplayValue('•••••••• saved')).toBeInTheDocument();
  });

  it('says the agents and chat work without an LLM, and what one adds', async () => {
    renderSection();
    expect(screen.getByText('Agents and chat work without an LLM. With one, they explain their reasoning and answer any question in chat.')).toBeInTheDocument();
    expect(await screen.findByText('LLM reasoning on')).toBeInTheDocument();
  });

  it('reads the three modes in plain words', async () => {
    getLLMConfig.mockResolvedValue(RULES);
    const { unmount } = renderSection();
    expect(await screen.findByText('Rules mode')).toBeInTheDocument();
    expect(screen.getByText('Agents propose SLOs, track budgets, warn on burn and answer set questions in chat using built-in rules. Add a key to let them explain their reasoning and answer any question in chat.')).toBeInTheDocument();
    unmount();

    getLLMConfig.mockResolvedValue(config());
    const on = renderSection();
    expect(await screen.findByText('LLM reasoning on')).toBeInTheDocument();
    expect(screen.getByText(/^Anthropic · claude-sonnet-4-5 · last call /)).toBeInTheDocument();
    on.unmount();

    getLLMConfig.mockResolvedValue(PAUSED);
    const user = userEvent.setup();
    renderSection();
    expect(await screen.findByText('LLM reasoning paused')).toBeInTheDocument();
    // Its next try (in the fixture's past) has passed, so it doesn't name a time gone by
    expect(screen.getByText(/^The provider rejected the API key\. Paused since .*and try again on their next cycle\.$/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /Details/ }));
    expect(screen.getByText('Invalid key')).toBeInTheDocument();
    expect(screen.getByText('The provider’s full error is in the server log.')).toBeInTheDocument();
  });

  it('names the reason in the server’s label, the one the chat says too', async () => {
    // A label only the API holds: the page shows what it sends, not words of its own
    getLLMConfig.mockResolvedValue(config({ llm_disabled: true, status: { ...PAUSED.status!, reason_label: 'The label the server sends' } }));
    const user = userEvent.setup();
    renderSection();
    await user.click(await screen.findByRole('button', { name: /Details/ }));
    const details = screen.getByText('Reason').parentElement!;
    expect(within(details).getByText('The label the server sends')).toBeInTheDocument();
    expect(within(details).queryByText('Invalid key')).not.toBeInTheDocument();
  });

  it('tests the saved settings, and says so while there’s something to save', async () => {
    testLlmConnection.mockResolvedValue({ success: true, latency_ms: 412.2 });
    const user = userEvent.setup();
    renderSection();
    await editable();
    const button = await screen.findByRole('button', { name: 'Test connection' });
    await user.click(button);
    expect(await screen.findByText('Connected to Anthropic in 412 ms. The key works.')).toBeInTheDocument();

    await user.click(screen.getByRole('switch', { name: /Use the LLM in agent cycles/ }));
    expect(button).toBeDisabled();
    expect(screen.getByText('Save first: the test uses the saved settings.')).toBeInTheDocument();
  });

  it('turns the test off until something is saved to test', async () => {
    getLLMConfig.mockResolvedValue(RULES);
    renderSection();
    await editable();
    expect(await screen.findByRole('button', { name: 'Test connection' })).toBeDisabled();
    expect(screen.getByText('Save a key first: the test uses the saved settings.')).toBeInTheDocument();
  });

  it('shows a failed test in the server’s words, and Test again runs it', async () => {
    getLLMConfig.mockResolvedValue(PAUSED);
    testLlmConnection.mockResolvedValue({ success: false, message: 'The provider rejected the API key' });
    const user = userEvent.setup();
    renderSection();
    await editable();
    await user.click(await screen.findByRole('button', { name: 'Test again' }));
    expect(await screen.findByRole('status')).toHaveTextContent('The provider rejected the API key');
  });

  it('lets the platform admin fix a saved address the server can’t show', async () => {
    getLLMConfig.mockResolvedValue({ ...COMPAT, base_url: null });
    updateLLMConfig.mockResolvedValue(COMPAT);
    const user = userEvent.setup();
    renderSection();
    await provider();
    await editable();
    expect(screen.getByText('The saved address can’t be read. Type it again to fix it.')).toBeInTheDocument();
    await user.type(screen.getByLabelText('Server address'), 'http://ollama:11434/v1');
    await user.type(screen.getByLabelText('API key'), 'ollama');
    await user.click(save());
    await waitFor(() => expect(updateLLMConfig).toHaveBeenCalledWith({ base_url: 'http://ollama:11434/v1', api_key: 'ollama' }));
  });

  it('isn’t editable until it knows who’s asking', async () => {
    getMe.mockReturnValue(new Promise(() => {}));
    renderSection();
    expect(await screen.findByLabelText('Provider')).toBeDisabled();
    expect(save()).toHaveAttribute('data-read-only', 'platform');
  });

  it('is read-only for an admin who isn’t the platform admin: nothing is sent, and it explains', async () => {
    getMe.mockResolvedValue({ is_platform_admin: false });
    getLLMConfig.mockResolvedValue({ ...COMPAT, base_url: null });
    const user = userEvent.setup();
    renderSection();
    expect((await provider()).value).toBe('compat');
    expect(await provider()).toBeDisabled();
    expect(screen.getByLabelText('Server address')).toBeDisabled();
    expect(screen.getByLabelText('Server address')).toHaveValue('');
    expect(screen.queryByText('Enter the server address.')).not.toBeInTheDocument();
    await user.click(save());
    expect(await screen.findByText(/Only the platform admin can change this/)).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Test connection' }));
    expect(updateLLMConfig).not.toHaveBeenCalled();
    expect(testLlmConnection).not.toHaveBeenCalled();
  });

  it('is read-only for a viewer and in the live demo', async () => {
    getLLMConfig.mockResolvedValue(config({ base_url: null }));
    const viewer = renderSection({ readOnlyDemo: false, role: 'viewer' });
    expect(await provider()).toBeDisabled();
    expect(save()).toHaveAttribute('data-read-only', 'admin');
    viewer.unmount();
    renderSection({ readOnlyDemo: true, role: null });
    expect(await provider()).toBeDisabled();
    expect(save()).toHaveAttribute('data-read-only', 'demo');
  });

  it('says so when the settings don’t load, and tries again', async () => {
    getLLMConfig.mockRejectedValueOnce(new Error('boom'));
    const user = userEvent.setup();
    renderSection();
    await user.click(await screen.findByRole('button', { name: 'Try again' }));
    expect(await provider()).toBeInTheDocument();
  });
});
