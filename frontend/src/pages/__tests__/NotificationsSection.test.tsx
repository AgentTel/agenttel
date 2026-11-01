import { describe, it, expect, vi, beforeEach } from 'vitest';
import userEvent from '@testing-library/user-event';
import { render, screen, within, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { FieldError, ResponseError, type NotificationChannel } from '../../api/client';
import { WriteAccessProvider, type WriteAccessInput } from '../../ui/WriteAccess';

// Settings → Notifications (mock 6): channels, Send test, masked secrets, the form.

const { listChannels, getNotificationCapabilities, getMe, createChannel, updateChannel, deleteChannel, testNotificationChannel, toastDone, toastFailed } = vi.hoisted(() => ({
  listChannels: vi.fn(),
  getNotificationCapabilities: vi.fn(),
  getMe: vi.fn(),
  createChannel: vi.fn(),
  updateChannel: vi.fn(),
  deleteChannel: vi.fn(),
  testNotificationChannel: vi.fn(),
  toastDone: vi.fn(),
  toastFailed: vi.fn(),
}));

vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>();
  return { ...actual, api: { ...actual.api, listChannels, getNotificationCapabilities, getMe, createChannel, updateChannel, deleteChannel, testNotificationChannel } };
});
vi.mock('../../ui/toast', () => ({ toastDone, toastFailed, toastRefused: vi.fn() }));

import { NotificationsSection } from '../settings/NotificationsSection';

const SLACK: NotificationChannel = {
  id: 's1', channel_type: 'slack', enabled: true, config: {},
  config_display: { name: '#reliability', webhook_url: 'hooks.slack.com/…x7Qa' },
};
const WEBHOOK: NotificationChannel = {
  id: 'w1', channel_type: 'webhook', enabled: true, config: {},
  config_display: { name: 'Incident tool', url: 'pipedream.net/…abcd', headers: { Authorization: '…9f2c' }, secret: '…k3y9' },
};

function renderSection(access: WriteAccessInput = { readOnlyDemo: false, role: 'admin' }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  return {
    client,
    ...render(
      <QueryClientProvider client={client}>
        <WriteAccessProvider {...access}>
          <NotificationsSection />
        </WriteAccessProvider>
      </QueryClientProvider>,
    ),
  };
}

const rowOf = async (name: string) => within((await screen.findByText(name)).closest('tr') as HTMLElement);

beforeEach(() => {
  vi.clearAllMocks();
  listChannels.mockResolvedValue([SLACK, WEBHOOK, { id: 'i1', channel_type: 'in_app', enabled: true, config: {} }]);
  getNotificationCapabilities.mockResolvedValue({ email_available: false });
  getMe.mockResolvedValue({ is_platform_admin: true });
});

describe('Settings → Notifications', () => {
  it('lists each channel, where it sends (masked), and no in-app channel', async () => {
    renderSection();
    const slack = await rowOf('#reliability');
    expect(slack.getByText('hooks.slack.com/…x7Qa')).toBeInTheDocument();
    expect(slack.getByText('Not tested yet')).toBeInTheDocument();
    expect(screen.getAllByRole('row')).toHaveLength(3);
  });

  it('sends a test and says what happened, in plain words', async () => {
    testNotificationChannel.mockResolvedValueOnce({ delivered: true, message: 'Delivered to #reliability' })
      .mockResolvedValueOnce({ delivered: false, message: 'Slack said the webhook is gone (404)' });
    const user = userEvent.setup();
    renderSection();
    const slack = await rowOf('#reliability');
    await user.click(slack.getByRole('button', { name: 'Send test' }));
    expect(await slack.findByText(/^Delivered to #reliability · just now · \d\d:\d\d$/)).toBeInTheDocument();
    expect(toastDone).toHaveBeenCalledWith('Test sent to #reliability', { detail: 'Delivered to #reliability' });

    await user.click(slack.getByRole('button', { name: 'Send test' }));
    expect(await slack.findByText(/^Slack said the webhook is gone \(404\)/)).toHaveClass('font-medium');
    expect(toastFailed).toHaveBeenCalledWith('The test didn’t reach #reliability', 'Slack said the webhook is gone (404)');
  });

  it('adds a Slack channel with webhook_url', async () => {
    createChannel.mockResolvedValue({ ...SLACK, id: 's2', config_display: { name: '#ops', webhook_url: 'hooks.slack.com/…abcd' } });
    const user = userEvent.setup();
    renderSection();
    await screen.findByText('#reliability');
    await user.click(screen.getByRole('button', { name: /^Slack/ }));
    const form = screen.getByRole('form', { name: 'Add a Slack channel' });
    await user.type(within(form).getByLabelText('Name'), '#ops');
    await user.type(within(form).getByLabelText('Webhook URL'), 'https://hooks.slack.com/services/T/B/abcd');
    await user.click(within(form).getByRole('button', { name: 'Add Slack channel' }));
    await waitFor(() => expect(createChannel).toHaveBeenCalledWith({
      channel_type: 'slack', enabled: true, config: { name: '#ops', webhook_url: 'https://hooks.slack.com/services/T/B/abcd' },
    }));
    expect(toastDone).toHaveBeenCalledWith('Added #ops. Send a test to check it.');
  });

  it('keeps Email off until the server has SMTP settings', async () => {
    renderSection();
    await screen.findByText('#reliability');
    expect(screen.getByText('Needs SMTP on the server: set SMTP_HOST and SMTP_PORT.').closest('[aria-disabled="true"]')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /^Email/ })).not.toBeInTheDocument();
  });

  it('names the SMTP settings only to the platform admin, who can set them', async () => {
    getMe.mockResolvedValue({ is_platform_admin: false });
    renderSection();
    expect(await screen.findByText('Email isn’t available on this install.')).toBeInTheDocument();
    expect(screen.queryByText(/SMTP_HOST/)).not.toBeInTheDocument();
  });

  it('offers Email when the server’s mail can be used, and saves the address', async () => {
    getNotificationCapabilities.mockResolvedValue({ email_available: true });
    const saved = { id: 'e1', channel_type: 'email', enabled: true, config: {}, config_display: { name: 'On-call', address: 'team@example.com' } };
    createChannel.mockResolvedValue(saved);
    const user = userEvent.setup();
    renderSection();
    expect(await screen.findByRole('button', { name: /^Email/ })).toBeInTheDocument();
    expect(screen.queryByText(/Needs SMTP on the server/)).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: /^Email/ }));
    expect(screen.getByText('Up to 100 addresses, separated by commas.')).toBeInTheDocument();
    await user.type(screen.getByLabelText('Name'), 'On-call');
    await user.type(screen.getByLabelText('Address'), ' team@example.com ');
    await user.click(screen.getByRole('button', { name: 'Add Email channel' }));
    await waitFor(() => expect(createChannel).toHaveBeenCalledWith({
      channel_type: 'email', enabled: true, config: { address: 'team@example.com', name: 'On-call' },
    }));
  });

  it('still lists and tests an email channel with its own mail server when the server’s isn’t available', async () => {
    listChannels.mockResolvedValue([{
      id: 'e2', channel_type: 'email', enabled: true, config: {},
      config_display: { name: 'Own relay', to: 'ops@example.com', smtp_host: 'mail.example.com' },
    }]);
    testNotificationChannel.mockResolvedValue({ delivered: true, message: 'Delivered to a@x.com (1 address left out)' });
    const user = userEvent.setup();
    renderSection();
    const row = await rowOf('Own relay');
    expect(row.getByText('ops@example.com')).toBeInTheDocument();
    // Its address list was saved through the API; one Address field would change it
    expect(row.queryByRole('button', { name: 'Edit' })).not.toBeInTheDocument();
    await user.click(row.getByRole('button', { name: 'Send test' }));
    expect(await row.findByText(/Delivered to a@x\.com \(1 address left out\)/)).toBeInTheDocument();
  });

  it('reads a test the proxy gave up on as still trying, until the channel says how it went', async () => {
    testNotificationChannel.mockRejectedValue(new ResponseError(504, 'API error: 504'));
    const user = userEvent.setup();
    renderSection();
    const slack = await rowOf('#reliability');
    await user.click(slack.getByRole('button', { name: 'Send test' }));
    expect(await slack.findByText(/^Still trying/)).toBeInTheDocument();
    expect(toastFailed).not.toHaveBeenCalled();
  });

  it('takes the channel’s answer when it comes, even with its clock behind the browser’s', async () => {
    testNotificationChannel.mockRejectedValue(new ResponseError(504, 'The server didn’t answer in time.'));
    const user = userEvent.setup();
    const client = renderSection();
    const slack = await rowOf('#reliability');
    await user.click(slack.getByRole('button', { name: 'Send test' }));
    await slack.findByText(/^Still trying/);
    listChannels.mockResolvedValue([{ ...SLACK, last_test_status: 'delivered', last_test_at: '2020-01-01T00:00:00Z' }]);
    await client.client.invalidateQueries({ queryKey: ['notifications', 'channels'] });
    await waitFor(() => expect(screen.getByText(/^Delivered · /)).toBeInTheDocument());
    expect(screen.queryByText(/^Still trying/)).not.toBeInTheDocument();
  });

  it('tells a webhook author to finish before answering, under the URL', async () => {
    const user = userEvent.setup();
    renderSection();
    await user.click(await screen.findByRole('button', { name: /^Webhook/ }));
    expect(screen.getByText('Your endpoint should finish its work before it answers.')).toBeInTheDocument();
  });

  it('shows a refused private address on the destination field', async () => {
    createChannel.mockRejectedValue(new FieldError('destination_not_allowed', 'url', 'This destination isn’t allowed'));
    const user = userEvent.setup();
    renderSection();
    await user.click(await screen.findByRole('button', { name: /^Webhook/ }));
    await user.type(screen.getByLabelText('Endpoint URL'), 'http://10.0.0.1/hook');
    await user.click(screen.getByRole('button', { name: 'Add Webhook channel' }));
    const field = screen.getByLabelText('Endpoint URL').parentElement as HTMLElement;
    expect(await within(field).findByRole('alert')).toHaveTextContent('This destination isn’t allowed');
    expect(screen.getByLabelText('Endpoint URL')).toHaveValue('http://10.0.0.1/hook');
  });

  it('edits with the masks sent back unchanged, which keeps the secrets', async () => {
    updateChannel.mockResolvedValue(WEBHOOK);
    const user = userEvent.setup();
    renderSection();
    await user.click((await rowOf('Incident tool')).getByRole('button', { name: 'Edit' }));
    const form = screen.getByRole('form', { name: 'Edit Incident tool' });
    expect(within(form).getByLabelText('Signing secret')).toHaveValue('…k3y9');
    expect(within(form).getAllByText(/Leave it to keep it/).length).toBeGreaterThan(0);
    await user.clear(within(form).getByLabelText('Name'));
    await user.type(within(form).getByLabelText('Name'), 'Pager');
    await user.click(within(form).getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(updateChannel).toHaveBeenCalledWith('w1', {
      config: { name: 'Pager', url: 'pipedream.net/…abcd', headers: { Authorization: '…9f2c' }, secret: '…k3y9' },
    }));
  });

  it('asks for every secret again when the destination changes, and says why', async () => {
    const user = userEvent.setup();
    renderSection();
    await user.click((await rowOf('Incident tool')).getByRole('button', { name: 'Edit' }));
    const form = screen.getByRole('form', { name: 'Edit Incident tool' });
    const url = within(form).getByLabelText('Endpoint URL');
    await user.clear(url);
    await user.type(url, 'https://new.example/hook');
    expect(within(form).getByLabelText('Signing secret')).toHaveValue('');
    expect(within(form).getByLabelText('Header 1 value')).toHaveValue('');
    expect(within(form).getAllByText(/enter it again, so it isn’t sent somewhere new/)).toHaveLength(2);

    await user.click(within(form).getByRole('button', { name: 'Save' }));
    expect(within(form).getByText('The destination changed: enter the secrets again.')).toBeInTheDocument();
    expect(updateChannel).not.toHaveBeenCalled();
  });

  it('shows a refused value on the input its field names', async () => {
    updateChannel.mockRejectedValue(new FieldError('masked_secret', 'headers.Authorization', 'Enter the full value for headers.Authorization: it was changed elsewhere'));
    const user = userEvent.setup();
    renderSection();
    await user.click((await rowOf('Incident tool')).getByRole('button', { name: 'Edit' }));
    const form = screen.getByRole('form', { name: 'Edit Incident tool' });
    await user.click(within(form).getByRole('button', { name: 'Save' }));
    const message = await within(form).findByText(/Enter the full value for headers.Authorization/);
    expect(message.previousElementSibling).toContainElement(within(form).getByLabelText('Header 1 value'));
  });

  it('shows a refusal with no field at the top of the form', async () => {
    updateChannel.mockRejectedValue(new FieldError('invalid_config', null, 'That config is too large'));
    const user = userEvent.setup();
    renderSection();
    await user.click((await rowOf('Incident tool')).getByRole('button', { name: 'Edit' }));
    const form = screen.getByRole('form', { name: 'Edit Incident tool' });
    await user.click(within(form).getByRole('button', { name: 'Save' }));
    expect(await within(form).findByRole('alert')).toHaveTextContent('That config is too large');
  });

  it('removes a channel after asking in the row', async () => {
    deleteChannel.mockResolvedValue({ deleted: 's1' });
    const user = userEvent.setup();
    renderSection();
    const slack = await rowOf('#reliability');
    await user.click(slack.getByRole('button', { name: 'Remove' }));
    expect(deleteChannel).not.toHaveBeenCalled();
    await user.click(slack.getByRole('button', { name: 'Remove #reliability' }));
    await waitFor(() => expect(deleteChannel).toHaveBeenCalledWith('s1'));
  });

  it('is read-only in the live demo: the actions explain, nothing is sent', async () => {
    listChannels.mockResolvedValue([{ ...SLACK, config: {}, config_display: {} }]);
    const user = userEvent.setup();
    renderSection({ readOnlyDemo: true, role: 'viewer' });
    const table = await screen.findByRole('table', { name: 'Notification channels' });
    const slack = within(within(table).getAllByRole('row')[1]!);
    expect(slack.getByText('—')).toBeInTheDocument();
    await user.click(slack.getByRole('button', { name: 'Send test' }));
    expect(await screen.findByText(/read-only demo/)).toBeInTheDocument();
    expect(testNotificationChannel).not.toHaveBeenCalled();
  });

  it('says so when there are no channels, while loading, and when the list fails', async () => {
    listChannels.mockResolvedValueOnce([]);
    const { unmount } = renderSection();
    expect(await screen.findByText('No channels yet')).toBeInTheDocument();
    unmount();

    listChannels.mockReturnValueOnce(new Promise(() => {}));
    const loading = renderSection();
    expect(screen.getByText('Loading the channels…')).toBeInTheDocument();
    loading.unmount();

    listChannels.mockRejectedValueOnce(new Error('API error: 500'));
    renderSection();
    expect(await screen.findByText('The channels didn’t load')).toBeInTheDocument();
  });

  it('shows the last test the server kept, across visits', async () => {
    vi.useFakeTimers({ toFake: ['Date'] });
    vi.setSystemTime(new Date(2026, 9, 29, 14, 30));
    try {
      listChannels.mockResolvedValue([{ ...SLACK, last_test_status: 'failed', last_test_at: new Date(2026, 9, 29, 12, 30).toISOString() }]);
      renderSection();
      const slack = await rowOf('#reliability');
      expect(slack.getByText('Failed · 2 h ago · 12:30')).toHaveClass('font-medium');
    } finally {
      vi.useRealTimers();
    }
  });
});
