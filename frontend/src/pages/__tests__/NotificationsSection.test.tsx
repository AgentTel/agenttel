import { describe, it, expect, vi, beforeEach } from 'vitest';
import userEvent from '@testing-library/user-event';
import { act, render, screen, within, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { FieldError, ResponseError, type NotificationChannel } from '../../api/client';
import { WriteAccessProvider, type WriteAccessInput } from '../../ui/WriteAccess';

// Settings → Notifications: channels, Send test, masked secrets, the form.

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

import { NotificationsSection, PAGERDUTY_TEST_NOTE } from '../settings/NotificationsSection';

const SLACK: NotificationChannel = {
  id: 's1', channel_type: 'slack', enabled: true, config: {},
  config_display: { name: '#reliability', webhook_url: 'hooks.slack.com/…x7Qa' },
};
const WEBHOOK: NotificationChannel = {
  id: 'w1', channel_type: 'webhook', enabled: true, config: {},
  config_display: { name: 'Incident tool', url: 'pipedream.net/…abcd', headers: { Authorization: '…9f2c' }, secret: '…k3y9' },
};
const PAGERDUTY: NotificationChannel = {
  id: 'p1', channel_type: 'pagerduty', enabled: true, config: {},
  config_display: { name: 'Checkout on-call', routing_key: '…abcd', region: 'eu' },
};
// A made-up key of PagerDuty's length (32 letters and digits), never a real one
const NEW_KEY = 'fake'.repeat(7) + 'wxyz';
const KEY_HINT = 'Saved, shown by its last characters. Leave it to keep it, or type a new one.';
const RETYPE_HINT = 'The destination changed: enter it again, so it isn’t sent somewhere new.';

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
// The Last test cell by all it says: its time sits in a span of its own
const lastTestSays = (text: string | RegExp) => (_: string, el: Element | null) =>
  !!el?.classList.contains('leading-snug') && (typeof text === 'string' ? el.textContent === text : text.test(el.textContent ?? ''));

beforeEach(() => {
  vi.clearAllMocks();
  listChannels.mockResolvedValue([SLACK, WEBHOOK, { id: 'i1', channel_type: 'in_app', enabled: true, config: {} }]);
  getNotificationCapabilities.mockResolvedValue({ email_available: false });
  getMe.mockResolvedValue({ is_platform_admin: true });
});

describe('Settings → Notifications', () => {
  it('fits every column but Last test to its content, so what a test says moves no column', async () => {
    renderSection();
    await screen.findByText('#reliability');
    const widths = screen.getAllByRole('columnheader').map(th => th.style.width);
    expect(widths).toEqual(['1%', '1%', '', '1%']);
    expect(screen.getAllByRole('columnheader').map(th => th.textContent)).toEqual(['Channel', 'Sends to', 'Last test', 'Actions']);
  });

  it('cuts a long Sends to at a width, and keeps all of it in its title', async () => {
    const to = Array.from({ length: 12 }, (_, i) => `oncall-${i}@example.com`).join(', ');
    listChannels.mockResolvedValue([{ id: 'e1', channel_type: 'email', enabled: true, config: {}, config_display: { name: 'On-call', address: to } }]);
    renderSection();
    const row = await rowOf('On-call');
    const cell = row.getByText(to);
    expect(cell).toHaveAttribute('title', to);
    expect(cell).toHaveClass('truncate', 'max-w-[14rem]');
  });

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
    const cell = await slack.findByText(lastTestSays(/^Delivered to #reliability\u00a0· just now · \d\d:\d\d$/));
    // "just now" and its time never split across lines, and their dot never starts one: a no-break space holds it
    // to the word before, inside the span that doesn't wrap
    const time = within(cell).getByText(/^· just now · \d\d:\d\d$/);
    expect(time).toHaveClass('whitespace-nowrap');
    expect(time.textContent).toMatch(/^\u00a0· just now/);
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

  describe('focus when a form opens', () => {
    it.each(['Slack', 'Webhook', 'PagerDuty', 'Email'])('moves to the Name of the %s form opened from its card', async label => {
      getNotificationCapabilities.mockResolvedValue({ email_available: true });
      const user = userEvent.setup();
      renderSection();
      await user.click(await screen.findByRole('button', { name: new RegExp(`^${label}`) }));
      const form = screen.getByRole('form', { name: new RegExp(`^Add an? ${label} channel$`) });
      expect(within(form).getByLabelText('Name')).toHaveFocus();
    });

    it('moves to the Name when the card is opened from the keyboard', async () => {
      const user = userEvent.setup();
      renderSection();
      await screen.findByText('#reliability');
      act(() => screen.getByRole('button', { name: /^PagerDuty/ }).focus());
      await user.keyboard('{Enter}');
      const form = screen.getByRole('form', { name: 'Add a PagerDuty channel' });
      expect(within(form).getByLabelText('Name')).toHaveFocus();
    });

    it('moves to the Name of the edit form, from Edit by mouse or keyboard, and to the next one opened over it', async () => {
      const user = userEvent.setup();
      renderSection();
      const webhook = await rowOf('Incident tool');
      act(() => webhook.getByRole('button', { name: 'Edit' }).focus());
      await user.keyboard('{Enter}');
      const first = screen.getByRole('form', { name: 'Edit Incident tool' });
      expect(within(first).getByLabelText('Name')).toHaveFocus();
      expect(within(first).getByLabelText('Name')).toHaveValue('Incident tool');

      await user.click((await rowOf('#reliability')).getByRole('button', { name: 'Edit' }));
      const second = screen.getByRole('form', { name: 'Edit #reliability' });
      expect(within(second).getByLabelText('Name')).toHaveFocus();
    });
  });

  describe('focus when the form closes', () => {
    it('moves to the new row\'s Send test as the form closes, before the list is fetched again', async () => {
      createChannel.mockResolvedValue(PAGERDUTY);
      const user = userEvent.setup();
      const { client } = renderSection();
      await user.click(await screen.findByRole('button', { name: /^PagerDuty/ }));
      let listed: (rows: NotificationChannel[]) => void = () => {};
      listChannels.mockReturnValue(new Promise<NotificationChannel[]>(resolve => { listed = resolve; }));
      await user.type(screen.getByLabelText('Integration key'), NEW_KEY);
      await user.click(screen.getByRole('button', { name: 'Add PagerDuty channel' }));
      await waitFor(() => expect(toastDone).toHaveBeenCalled());
      expect(screen.queryByRole('form')).not.toBeInTheDocument();
      const row = await rowOf('Checkout on-call');
      expect(row.getByRole('button', { name: 'Send test' })).toHaveFocus();

      // The fetched list brings the same row: it stays, and so does the focus
      listed([SLACK, WEBHOOK, PAGERDUTY]);
      await waitFor(() => expect(client.getQueryState(['notifications', 'channels'])?.fetchStatus).toBe('idle'));
      expect(screen.getAllByRole('row')).toHaveLength(4);
      expect(row.getByRole('button', { name: 'Send test' })).toHaveFocus();
    });

    it('moves to the first channel\'s Send test, in place of No channels yet', async () => {
      listChannels.mockResolvedValue([]);
      createChannel.mockResolvedValue(PAGERDUTY);
      const user = userEvent.setup();
      renderSection();
      expect(await screen.findByText('No channels yet')).toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: /^PagerDuty/ }));
      listChannels.mockResolvedValue([PAGERDUTY]);
      await user.type(screen.getByLabelText('Integration key'), NEW_KEY);
      await user.click(screen.getByRole('button', { name: 'Add PagerDuty channel' }));
      const row = await rowOf('Checkout on-call');
      await waitFor(() => expect(row.getByRole('button', { name: 'Send test' })).toHaveFocus());
      expect(screen.queryByText('No channels yet')).not.toBeInTheDocument();
    });

    // The list never loaded, so the saved channel can't go into it: the row is waited for while the list loads
    async function addWhileTheListFailed(user: ReturnType<typeof userEvent.setup>, next: () => void) {
      listChannels.mockRejectedValueOnce(new Error('API error: 500'));
      createChannel.mockResolvedValue(PAGERDUTY);
      const rendered = renderSection();
      expect(await screen.findByText('The channels didn’t load')).toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: /^PagerDuty/ }));
      next();
      await user.type(screen.getByLabelText('Integration key'), NEW_KEY);
      await user.click(screen.getByRole('button', { name: 'Add PagerDuty channel' }));
      await waitFor(() => expect(listChannels).toHaveBeenCalledTimes(2));
      expect(screen.queryByRole('form')).not.toBeInTheDocument();
      return rendered;
    }

    it('gives up on the new row when the list fails to load again, so a later load doesn\'t take the focus', async () => {
      const user = userEvent.setup();
      const { client } = await addWhileTheListFailed(user, () => listChannels.mockRejectedValueOnce(new Error('API error: 500')));
      await waitFor(() => expect(client.getQueryState(['notifications', 'channels'])?.fetchStatus).toBe('idle'));
      expect(screen.getByText('The channels didn’t load')).toBeInTheDocument();

      // The list comes later (a retry, a window-focus refetch): the focus stays where it is
      listChannels.mockResolvedValue([SLACK, PAGERDUTY]);
      await client.refetchQueries({ queryKey: ['notifications', 'channels'] });
      const row = await rowOf('Checkout on-call');
      expect(row.getByRole('button', { name: 'Send test' })).not.toHaveFocus();
      expect(document.body).toHaveFocus();

      // And again with another form's input in use
      await user.click(screen.getByRole('button', { name: /^Slack/ }));
      await user.click(screen.getByLabelText('Name'));
      await client.refetchQueries({ queryKey: ['notifications', 'channels'] });
      expect(screen.getByLabelText('Name')).toHaveFocus();
    });

    it('gives up on the new row when another form opens while the list loads', async () => {
      let listed: (rows: NotificationChannel[]) => void = () => {};
      const user = userEvent.setup();
      await addWhileTheListFailed(user, () => listChannels.mockReturnValueOnce(new Promise<NotificationChannel[]>(resolve => { listed = resolve; })));
      await user.click(screen.getByRole('button', { name: /^Slack/ }));
      expect(screen.getByLabelText('Name')).toHaveFocus();
      // Back on the page body, as when the add form closed: the wait ended as the form opened, so the row still can't take it
      act(() => screen.getByLabelText('Name').blur());
      expect(document.body).toHaveFocus();
      listed([SLACK, PAGERDUTY]);
      const row = await rowOf('Checkout on-call');
      expect(row.getByRole('button', { name: 'Send test' })).not.toHaveFocus();
    });

    it('leaves the focus where the person put it while the list loads', async () => {
      let listed: (rows: NotificationChannel[]) => void = () => {};
      const user = userEvent.setup();
      await addWhileTheListFailed(user, () => listChannels.mockReturnValueOnce(new Promise<NotificationChannel[]>(resolve => { listed = resolve; })));
      const card = screen.getByRole('button', { name: /^Webhook/ });
      act(() => card.focus());
      listed([SLACK, PAGERDUTY]);
      const row = await rowOf('Checkout on-call');
      expect(row.getByRole('button', { name: 'Send test' })).not.toHaveFocus();
      expect(card).toHaveFocus();
    });

    it('moves to the saved row\'s Send test after an edit', async () => {
      updateChannel.mockResolvedValue(SLACK);
      const user = userEvent.setup();
      renderSection();
      const slack = await rowOf('#reliability');
      await user.click(slack.getByRole('button', { name: 'Edit' }));
      await user.click(screen.getByRole('button', { name: 'Save' }));
      await waitFor(() => expect(slack.getByRole('button', { name: 'Send test' })).toHaveFocus());
    });

    it('stays on Send test while the row re-renders with its result', async () => {
      testNotificationChannel.mockResolvedValue({ delivered: true, message: 'Delivered to #reliability', channel_id: 's1' });
      const user = userEvent.setup();
      renderSection();
      const slack = await rowOf('#reliability');
      await user.click(slack.getByRole('button', { name: 'Send test' }));
      await slack.findByText(lastTestSays(/^Delivered to #reliability\u00a0· /));
      expect(slack.getByRole('button', { name: 'Send test' })).toHaveFocus();
    });

    it('keeps Send test focusable while its test is sending, and doesn\'t send twice', async () => {
      let answer: (r: { delivered: boolean; message: string }) => void = () => {};
      testNotificationChannel.mockReturnValue(new Promise(resolve => { answer = resolve; }));
      const user = userEvent.setup();
      renderSection();
      const slack = await rowOf('#reliability');
      await user.click(slack.getByRole('button', { name: 'Send test' }));
      // aria-disabled, never disabled: a disabled button drops the focus in a browser
      const sending = slack.getByRole('button', { name: 'Sending…' });
      expect(sending).toHaveAttribute('aria-disabled', 'true');
      expect(sending).toBeEnabled();
      expect(sending).toHaveFocus();
      await user.click(sending);
      expect(testNotificationChannel).toHaveBeenCalledTimes(1);

      answer({ delivered: true, message: 'Delivered to #reliability' });
      const button = await slack.findByRole('button', { name: 'Send test' });
      expect(button).not.toHaveAttribute('aria-disabled');
      expect(button).toHaveFocus();
    });

    it.each(['Slack', 'Webhook', 'PagerDuty', 'Email'])('goes back to the %s card after Cancel', async label => {
      getNotificationCapabilities.mockResolvedValue({ email_available: true });
      const user = userEvent.setup();
      renderSection();
      await user.click(await screen.findByRole('button', { name: new RegExp(`^${label}`) }));
      await user.click(screen.getByRole('button', { name: 'Cancel' }));
      expect(screen.getByRole('button', { name: new RegExp(`^${label}`) })).toHaveFocus();
    });

    it('goes back to the row\'s Edit after Cancel', async () => {
      const user = userEvent.setup();
      renderSection();
      const webhook = await rowOf('Incident tool');
      await user.click(webhook.getByRole('button', { name: 'Edit' }));
      await user.click(screen.getByRole('button', { name: 'Cancel' }));
      expect(webhook.getByRole('button', { name: 'Edit' })).toHaveFocus();
    });
  });

  it('says an empty destination once, on its field', async () => {
    const user = userEvent.setup();
    renderSection();
    await user.click(await screen.findByRole('button', { name: /^Slack/ }));
    const form = screen.getByRole('form', { name: 'Add a Slack channel' });
    await user.click(within(form).getByRole('button', { name: 'Add Slack channel' }));
    const field = within(form).getByLabelText('Webhook URL').parentElement as HTMLElement;
    expect(within(form).getAllByRole('alert')).toEqual([within(field).getByRole('alert')]);
    expect(within(field).getByRole('alert')).toHaveTextContent('Enter the webhook url.');
    expect(within(form).getByLabelText('Webhook URL')).toHaveAttribute('aria-invalid', 'true');
    expect(within(form).getByLabelText('Webhook URL')).toHaveClass('border-text');
    expect(within(form).getByLabelText('Webhook URL')).toHaveAccessibleDescription('Enter the webhook url.');
    expect(createChannel).not.toHaveBeenCalled();
  });

  it('points a field at its note only when the note is there', async () => {
    createChannel.mockRejectedValue(new FieldError('invalid_config', 'name', 'name is too long'));
    const user = userEvent.setup();
    renderSection();
    await user.click(await screen.findByRole('button', { name: /^Slack/ }));
    const form = screen.getByRole('form', { name: 'Add a Slack channel' });
    const name = within(form).getByLabelText('Name');
    // No note under the name, so nothing to point at; and a Slack URL has no hint until there's something to say
    expect(name).not.toHaveAttribute('aria-describedby');
    expect(within(form).getByLabelText('Webhook URL')).not.toHaveAttribute('aria-describedby');
    expect(name).not.toHaveAttribute('aria-invalid');

    await user.type(name, '#ops');
    await user.type(within(form).getByLabelText('Webhook URL'), 'https://hooks.slack.com/services/T/B/abcd');
    await user.click(within(form).getByRole('button', { name: 'Add Slack channel' }));
    await within(form).findByRole('alert');
    expect(name).toHaveAttribute('aria-invalid', 'true');
    expect(name).toHaveClass('border-text');
    expect(name).toHaveAccessibleDescription('name is too long');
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
    await waitFor(() => expect(screen.getByText(lastTestSays(/^Delivered\u00a0· /))).toBeInTheDocument());
    expect(screen.queryByText(/^Still trying/)).not.toBeInTheDocument();
  });

  it('keeps a still-trying test, and its polling, through a save of a channel never tested', async () => {
    const mail: NotificationChannel = {
      id: 'e1', channel_type: 'email', enabled: true, config: {},
      config_display: { name: 'On-call', address: 'team@example.com' }, last_test_status: null, last_test_at: null,
    };
    listChannels.mockResolvedValue([mail]);
    testNotificationChannel.mockRejectedValue(new ResponseError(504, 'API error: 504'));
    const user = userEvent.setup();
    const { client } = renderSection();
    const row = await rowOf('On-call');
    await user.click(row.getByRole('button', { name: 'Send test' }));
    await row.findByText(/^Still trying/);

    // Only the name: the server had no test to keep, so it answers untested, and the try still runs on
    const renamed = { ...mail, config_display: { ...mail.config_display, name: 'Ops mail' } };
    listChannels.mockResolvedValue([renamed]);
    updateChannel.mockResolvedValueOnce(renamed);
    await user.click(row.getByRole('button', { name: 'Edit' }));
    const name = screen.getByLabelText('Name');
    await user.clear(name);
    await user.type(name, 'Ops mail');
    await user.click(screen.getByRole('button', { name: 'Save' }));
    await waitFor(() => expect(screen.queryByRole('form')).not.toBeInTheDocument());
    await waitFor(() => expect(client.getQueryState(['notifications', 'channels'])?.fetchStatus).toBe('idle'));
    const after = await rowOf('Ops mail');
    expect(after.getByText(/^Still trying/)).toBeInTheDocument();
    expect(after.queryByText('Not tested yet')).not.toBeInTheDocument();
    // The list is still read every 15 s until the try answers
    const query = client.getQueryCache().find({ queryKey: ['notifications', 'channels'] })!;
    const interval = query.observers[0]!.options.refetchInterval;
    expect(typeof interval === 'function' ? interval(query) : interval).toBe(15_000);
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
    // No field shows this one: it stays beside Save
    expect(within(form).getByText('The destination changed: enter the secrets again.')).toHaveAttribute('role', 'alert');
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

  describe('PagerDuty', () => {
    it('offers PagerDuty beside Slack and Webhook, with Email still explained', async () => {
      renderSection();
      await screen.findByText('#reliability');
      const section = screen.getByRole('heading', { name: 'Add a channel' }).parentElement as HTMLElement;
      expect(within(section).getAllByRole('button').map(b => b.textContent)).toEqual([
        'SlackAn incoming-webhook URL for one channel.',
        'WebhookAny HTTPS endpoint; we POST JSON.',
        'PagerDutyPages for burn-rate alerts, and resolves them when they clear.',
      ]);
      expect(within(section).getByText('Email').closest('[aria-disabled="true"]')).toBeInTheDocument();
    });

    it('adds a channel with its integration key and service region', async () => {
      createChannel.mockResolvedValue(PAGERDUTY);
      const user = userEvent.setup();
      renderSection();
      await user.click(await screen.findByRole('button', { name: /^PagerDuty/ }));
      const form = screen.getByRole('form', { name: 'Add a PagerDuty channel' });
      expect(within(form).getByLabelText('Integration key')).toHaveAttribute('placeholder', 'From the service’s Events API v2 integration');
      expect(within(form).getByLabelText('Service region')).toHaveValue('us');
      expect(within(form).getByText('EU accounts sign in at a .eu.pagerduty.com address.')).toBeInTheDocument();
      await user.type(within(form).getByLabelText('Name'), 'Checkout on-call');
      await user.type(within(form).getByLabelText('Integration key'), NEW_KEY);
      await user.selectOptions(within(form).getByLabelText('Service region'), 'EU');
      await user.click(within(form).getByRole('button', { name: 'Add PagerDuty channel' }));
      await waitFor(() => expect(createChannel).toHaveBeenCalledWith({
        channel_type: 'pagerduty', enabled: true, config: { routing_key: NEW_KEY, name: 'Checkout on-call', region: 'eu' },
      }));
      expect(toastDone).toHaveBeenCalledWith('Added Checkout on-call. Send a test to check it.');
    });

    it('takes the keyboard from name to key to region to the add button, in that order', async () => {
      const user = userEvent.setup();
      renderSection();
      await user.click(await screen.findByRole('button', { name: /^PagerDuty/ }));
      const form = screen.getByRole('form', { name: 'Add a PagerDuty channel' });
      // From where the open form put the focus
      const order = [document.activeElement as HTMLElement];
      for (let i = 0; i < 3; i++) {
        await user.tab();
        order.push(document.activeElement as HTMLElement);
      }
      expect(order).toEqual([
        within(form).getByLabelText('Name'),
        within(form).getByLabelText('Integration key'),
        within(form).getByLabelText('Service region'),
        within(form).getByRole('button', { name: 'Add PagerDuty channel' }),
      ]);
    });

    it('shows a refused key on the key input', async () => {
      const message = 'routing_key must be a PagerDuty integration key: 32 letters and digits';
      createChannel.mockRejectedValue(new FieldError('invalid_config', 'routing_key', message));
      const user = userEvent.setup();
      renderSection();
      await user.click(await screen.findByRole('button', { name: /^PagerDuty/ }));
      await user.type(screen.getByLabelText('Integration key'), 'short');
      await user.click(screen.getByRole('button', { name: 'Add PagerDuty channel' }));
      const field = screen.getByLabelText('Integration key').parentElement as HTMLElement;
      expect(await within(field).findByRole('alert')).toHaveTextContent(message);
      const key = screen.getByLabelText('Integration key');
      expect(key).toHaveValue('short');
      // Marked as wrong, and described by the line that says why
      expect(key).toHaveAttribute('aria-invalid', 'true');
      expect(key).toHaveClass('border-text');
      expect(key).toHaveAccessibleDescription(message);
    });

    it('shows a refused region on the region input', async () => {
      createChannel.mockRejectedValue(new FieldError('invalid_config', 'region', 'region must be us or eu'));
      const user = userEvent.setup();
      renderSection();
      await user.click(await screen.findByRole('button', { name: /^PagerDuty/ }));
      await user.type(screen.getByLabelText('Integration key'), NEW_KEY);
      await user.click(screen.getByRole('button', { name: 'Add PagerDuty channel' }));
      const field = screen.getByLabelText('Service region').parentElement as HTMLElement;
      expect(await within(field).findByRole('alert')).toHaveTextContent('region must be us or eu');
      expect(screen.getByLabelText('Service region')).toHaveAttribute('aria-invalid', 'true');
      expect(screen.getByLabelText('Service region')).toHaveClass('border-text');
      expect(screen.getByLabelText('Integration key')).not.toHaveAttribute('aria-invalid');
    });

    it('lists the host it sends to, not the key, and asks before its Test, which can page someone', async () => {
      listChannels.mockResolvedValue([PAGERDUTY]);
      const words = 'PagerDuty took a test alert and its resolve: the service shows one alert, already resolved';
      testNotificationChannel.mockResolvedValue({ delivered: true, message: words, channel_id: 'p1' });
      const user = userEvent.setup();
      renderSection();
      const row = await rowOf('Checkout on-call');
      expect(row.getByText('events.eu.pagerduty.com')).toBeInTheDocument();
      expect(row.queryByText(/…abcd/)).not.toBeInTheDocument();
      expect(row.getByText(/· PagerDuty/)).toBeInTheDocument();

      await user.click(row.getByRole('button', { name: 'Send test' }));
      const send = row.getByRole('button', { name: 'Send test alert' });
      expect(send).toHaveFocus();
      expect(send).toHaveAccessibleDescription(PAGERDUTY_TEST_NOTE);
      expect(testNotificationChannel).not.toHaveBeenCalled();

      await user.click(send);
      await waitFor(() => expect(toastDone).toHaveBeenCalledWith('Test sent to Checkout on-call', { detail: words }));
      expect(testNotificationChannel).toHaveBeenCalledWith('p1');
      expect(row.getByRole('button', { name: 'Send test' })).toHaveFocus();
      expect(row.getByText(lastTestSays(/^PagerDuty took a test alert and its resolve: the service shows one alert, already resolved\u00a0· just now/))).toBeInTheDocument();
    });

    it('sends nothing when its Test is cancelled, and puts focus back on Send test', async () => {
      listChannels.mockResolvedValue([PAGERDUTY]);
      const user = userEvent.setup();
      renderSection();
      const row = await rowOf('Checkout on-call');
      await user.click(row.getByRole('button', { name: 'Send test' }));
      expect(row.getByText(PAGERDUTY_TEST_NOTE)).toBeInTheDocument();
      await user.click(row.getByRole('button', { name: 'Cancel' }));
      expect(row.queryByText(PAGERDUTY_TEST_NOTE)).not.toBeInTheDocument();
      expect(row.getByRole('button', { name: 'Send test' })).toHaveFocus();
      expect(testNotificationChannel).not.toHaveBeenCalled();
    });

    it('edits with the key’s mask sent back unchanged, which keeps it', async () => {
      listChannels.mockResolvedValue([PAGERDUTY]);
      updateChannel.mockResolvedValue(PAGERDUTY);
      const user = userEvent.setup();
      renderSection();
      await user.click((await rowOf('Checkout on-call')).getByRole('button', { name: 'Edit' }));
      const form = screen.getByRole('form', { name: 'Edit Checkout on-call' });
      expect(within(form).getByLabelText('Integration key')).toHaveValue('…abcd');
      expect(within(form).getByLabelText('Service region')).toHaveValue('eu');
      expect(within(form).getByText(KEY_HINT)).toBeInTheDocument();
      expect(within(form).queryByText(/shown by its host/)).not.toBeInTheDocument();
      await user.click(within(form).getByRole('button', { name: 'Save' }));
      await waitFor(() => expect(updateChannel).toHaveBeenCalledWith('p1', {
        config: { name: 'Checkout on-call', routing_key: '…abcd', region: 'eu' },
      }));
    });

    it('asks for the key again when the region changes, and gives it back if the region changes back', async () => {
      listChannels.mockResolvedValue([PAGERDUTY]);
      const user = userEvent.setup();
      renderSection();
      await user.click((await rowOf('Checkout on-call')).getByRole('button', { name: 'Edit' }));
      const form = screen.getByRole('form', { name: 'Edit Checkout on-call' });
      // The key's note is live before the region changes, so its change is read out
      const note = within(form).getByText(KEY_HINT);
      expect(note).toHaveAttribute('aria-live', 'polite');
      await user.selectOptions(within(form).getByLabelText('Service region'), 'US');
      expect(within(form).getByLabelText('Integration key')).toHaveValue('');
      expect(within(form).getByLabelText('Integration key')).toHaveAttribute('aria-invalid', 'true');
      expect(note).toHaveTextContent(RETYPE_HINT);
      expect(note).toHaveAttribute('aria-live', 'polite');
      await user.click(within(form).getByRole('button', { name: 'Save' }));
      // Said once, on the key: not again beside Save
      const field = within(form).getByLabelText('Integration key').parentElement as HTMLElement;
      expect(within(form).getAllByRole('alert')).toEqual([within(field).getByRole('alert')]);
      expect(within(form).getAllByText('Enter the integration key.')).toHaveLength(1);
      expect(updateChannel).not.toHaveBeenCalled();

      await user.selectOptions(within(form).getByLabelText('Service region'), 'EU');
      expect(within(form).getByLabelText('Integration key')).toHaveValue('…abcd');
    });

    it('clears the kept key when the server says its destination changed', async () => {
      listChannels.mockResolvedValue([PAGERDUTY]);
      const message = 'Enter the full value for routing_key: the destination changed';
      updateChannel.mockRejectedValue(new FieldError('destination_changed', 'routing_key', message));
      const user = userEvent.setup();
      renderSection();
      await user.click((await rowOf('Checkout on-call')).getByRole('button', { name: 'Edit' }));
      const form = screen.getByRole('form', { name: 'Edit Checkout on-call' });
      await user.click(within(form).getByRole('button', { name: 'Save' }));
      const field = within(form).getByLabelText('Integration key').parentElement as HTMLElement;
      expect(await within(field).findByRole('alert')).toHaveTextContent(message);
      expect(within(form).getByLabelText('Integration key')).toHaveValue('');
    });

    it('keeps an older row’s region as saved until another is chosen', async () => {
      listChannels.mockResolvedValue([{ ...PAGERDUTY, config_display: { name: 'Checkout on-call', routing_key: '…abcd', region: 'ap' } }]);
      const user = userEvent.setup();
      renderSection();
      const row = await rowOf('Checkout on-call');
      expect(row.getByText('—')).toBeInTheDocument();
      await user.click(row.getByRole('button', { name: 'Edit' }));
      const form = screen.getByRole('form', { name: 'Edit Checkout on-call' });
      expect(within(form).getByLabelText('Service region')).toHaveValue('ap');
      await user.selectOptions(within(form).getByLabelText('Service region'), 'US');
      expect(within(form).getByLabelText('Integration key')).toHaveValue('');
    });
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
      const cell = slack.getByText(lastTestSays('Failed\u00a0· 2 h ago · 12:30'));
      expect(cell).toHaveClass('font-medium');
      expect(within(cell).getByText('· 2 h ago · 12:30')).toHaveClass('whitespace-nowrap');
    } finally {
      vi.useRealTimers();
    }
  });
});
