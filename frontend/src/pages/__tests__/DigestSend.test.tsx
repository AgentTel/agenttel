import { describe, it, expect, vi, beforeEach } from 'vitest';
import userEvent from '@testing-library/user-event';
import { render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { ResponseError } from '../../api/client';
import { WriteAccessProvider, type WriteAccessInput } from '../../ui/WriteAccess';

// Digest "Send now": the addresses typed, and only a clean send reads as sent.

const { sendDigest } = vi.hoisted(() => ({ sendDigest: vi.fn() }));

vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>();
  return { ...actual, api: { ...actual.api, sendDigest } };
});

import { DigestTab } from '../Settings';
import { recipientsFrom, refusalText, sendOutcome } from '../settings/digestSend';

const answer = (over = {}) => ({ status: 'sent', recipients_count: 2, requested_count: 2, not_tried_count: 0, message: null, subject: 'S', ...over });

function renderTab(access: WriteAccessInput = { readOnlyDemo: false, role: 'admin' }) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter>
        <WriteAccessProvider {...access}>
          <DigestTab />
        </WriteAccessProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const box = () => screen.getByPlaceholderText(/team@example.com/);
const send = () => screen.getByRole('button', { name: 'Send now' });

beforeEach(() => vi.clearAllMocks());

describe('digest send', () => {
  it('splits at commas, semicolons and whitespace', () => {
    expect(recipientsFrom(' a@x.com, b@x.com;c@x.com\n d@x.com ,, ')).toEqual(['a@x.com', 'b@x.com', 'c@x.com', 'd@x.com']);
    expect(recipientsFrom('  ')).toEqual([]);
  });

  it('reads as sent only when it was, and in the server’s words otherwise', () => {
    expect(sendOutcome(answer() as never)).toEqual({ text: 'Sent to 2 recipients.', clean: true });
    expect(sendOutcome(answer({ recipients_count: 1 }) as never).text).toBe('Sent to 1 recipient.');
    expect(sendOutcome(answer({ recipients_count: 1, message: 'Delivered to 1 of 2 recipients' }) as never))
      .toEqual({ text: 'Delivered to 1 of 2 recipients', clean: false });
    expect(sendOutcome(answer({ status: 'generated', recipients_count: 0, message: 'Delivered to 0 of 2 recipients: No email channel is set up' }) as never))
      .toEqual({ text: 'Delivered to 0 of 2 recipients: No email channel is set up', clean: false });
    expect(sendOutcome(answer({ status: 'generated', recipients_count: 0 }) as never).text).toBe('Nothing was sent.');
  });

  it('drops the validator’s own words from a refusal', () => {
    expect(refusalText('Value error, each recipient must be one plain email address, like team@example.com'))
      .toBe('Each recipient must be one plain email address, like team@example.com');
  });

  it('sends the addresses typed, and shows the count', async () => {
    sendDigest.mockResolvedValue(answer());
    const user = userEvent.setup();
    renderTab();
    expect(send()).toBeDisabled();
    await user.type(box(), 'a@x.com, b@x.com');
    await user.click(send());
    await waitFor(() => expect(sendDigest).toHaveBeenCalledWith(['a@x.com', 'b@x.com']));
    expect(await screen.findByRole('status')).toHaveTextContent('Sent to 2 recipients.');
  });

  it('never says sent when nothing was mailed', async () => {
    sendDigest.mockResolvedValue(answer({ status: 'generated', recipients_count: 0, message: 'Delivered to 0 of 1 recipients: No email channel is set up' }));
    const user = userEvent.setup();
    renderTab();
    await user.type(box(), 'a@x.com');
    await user.click(send());
    expect(await screen.findByRole('status')).toHaveTextContent('Delivered to 0 of 1 recipients: No email channel is set up');
    expect(screen.queryByText(/^Sent to/)).not.toBeInTheDocument();
  });

  it('shows a refused address on the field and keeps what was typed', async () => {
    sendDigest.mockRejectedValue(new ResponseError(422, 'Value error, each recipient must be one plain email address, like team@example.com'));
    const user = userEvent.setup();
    renderTab();
    await user.type(box(), 'nope');
    await user.click(send());
    expect(await screen.findByRole('alert')).toHaveTextContent('Each recipient must be one plain email address');
    expect(box()).toHaveValue('nope');
    expect(box()).toHaveAttribute('aria-invalid', 'true');
  });

  it('says so past 50 addresses, and doesn’t send', async () => {
    const user = userEvent.setup();
    renderTab();
    await user.click(box());
    await user.paste(Array.from({ length: 51 }, (_, i) => `u${i}@x.com`).join(','));
    expect(screen.getByRole('alert')).toHaveTextContent('up to 50 addresses');
    expect(send()).toBeDisabled();
  });

  it('explains instead of sending for anyone but an admin', async () => {
    const user = userEvent.setup();
    renderTab({ readOnlyDemo: false, role: 'operator' });
    await user.type(box(), 'a@x.com');
    await user.click(send());
    expect(await screen.findByText(/Only an admin can change this/)).toBeInTheDocument();
    expect(sendDigest).not.toHaveBeenCalled();
  });
});
