import { describe, it, expect, vi, afterEach } from 'vitest';
import type { NotificationChannel } from '../../api/client';
import {
  channelName, createConfig, editPatch, formFromChannel, formProblem, lastTest, looksLikeMask, mustRetype, newRow,
  STILL_TRYING_LIMIT_MS, sendsTo, settledTests, slotOf, withDestination, withHeaderName,
} from '../settings/channelForm';

// The channel form against the server's secret rules (mock 6; the main session's channel rules).

const WEBHOOK: NotificationChannel = {
  id: 'w1', channel_type: 'webhook', enabled: true, config: {},
  config_display: {
    name: 'Incident tool',
    url: 'pipedream.net/…abcd',
    headers: { Authorization: '…9f2c', 'Content-Type': 'application/json' },
    secret: '…k3y9',
  },
};
const SLACK: NotificationChannel = {
  id: 's1', channel_type: 'slack', enabled: true, config: {},
  config_display: { name: '#reliability', webhook_url: 'hooks.slack.com/…x7Qa' },
};

describe('channel form', () => {
  it('tells a mask from a real value', () => {
    for (const mask of ['…', '…a1b2', 'hooks.slack.com/…x7Qa', 'pipedream.net/…abcd']) expect(looksLikeMask(mask)).toBe(true);
    for (const real of ['https://hooks.slack.com/services/T0/B0/x', 'Bearer abc', '', 'application/json']) expect(looksLikeMask(real)).toBe(false);
  });

  it('names a channel and says where it sends, masked as the server shows it', () => {
    expect(channelName(SLACK)).toBe('#reliability');
    expect(sendsTo(SLACK)).toBe('hooks.slack.com/…x7Qa');
    expect(channelName({ channel_type: 'webhook', config: {}, config_display: {} })).toBe('Webhook');
    expect(sendsTo({ channel_type: 'email', config: {}, config_display: { address: 'team@example.com' } })).toBe('team@example.com');
  });

  it('creates Slack with webhook_url, which its dispatcher reads (not url)', () => {
    expect(createConfig('slack', { name: '#ops', destination: ' https://hooks.slack.com/services/T/B/x ', secret: '', headers: [] }))
      .toEqual({ name: '#ops', webhook_url: 'https://hooks.slack.com/services/T/B/x' });
  });

  it('sends headers as one map, and only what was filled in', () => {
    const form = { name: '', destination: 'https://x.example/hook', secret: 's3cret', headers: [newRow('Authorization', 'Bearer t'), newRow('', '')] };
    expect(createConfig('webhook', form)).toEqual({ url: 'https://x.example/hook', headers: { Authorization: 'Bearer t' }, secret: 's3cret' });
  });

  it('edits as a merge patch: masks sent back unchanged keep the secrets, and emptied fields become null', () => {
    const initial = formFromChannel(WEBHOOK, 'webhook');
    expect(editPatch('webhook', initial, initial)).toEqual({
      name: 'Incident tool',
      url: 'pipedream.net/…abcd',
      headers: { Authorization: '…9f2c', 'Content-Type': 'application/json' },
      secret: '…k3y9',
    });
    const emptied = { ...initial, name: '', secret: '', headers: [] };
    expect(editPatch('webhook', emptied, initial)).toEqual({ name: null, url: 'pipedream.net/…abcd', headers: null, secret: null });
  });

  it('clears every masked value when the destination changes, and puts the masks back if it changes back', () => {
    const initial = formFromChannel(WEBHOOK, 'webhook');
    const moved = withDestination(initial, 'https://new.example/hook', initial);
    expect(moved.secret).toBe('');
    expect(moved.headers.map(h => h.value)).toEqual(['', 'application/json']);
    const retype = mustRetype(moved, initial);
    expect(retype.secret).toBe(true);
    expect(retype.headers.size).toBe(1);
    expect(formProblem('webhook', moved, initial)).toBe('The destination changed: enter the secrets again.');

    const back = withDestination(moved, 'pipedream.net/…abcd', initial);
    expect(back.secret).toBe('…k3y9');
    expect(back.headers[0]!.value).toBe('…9f2c');
    expect(formProblem('webhook', back, initial)).toBeNull();
  });

  it('asks for a header value again when its name changes, since a mask only counts at its own name', () => {
    const initial = formFromChannel(WEBHOOK, 'webhook');
    const renamed = withHeaderName(initial.headers[0]!, 'X-Api-Key');
    expect(renamed.value).toBe('');
    expect(withHeaderName(renamed, 'Authorization').value).toBe('…9f2c');
  });

  it('refuses an empty destination and duplicate header names before sending', () => {
    expect(formProblem('slack', { name: '', destination: '', secret: '', headers: [] }, null)).toBe('Enter the webhook url.');
    const dup = { name: '', destination: 'https://x', secret: '', headers: [newRow('A', '1'), newRow('a', '2')] };
    expect(formProblem('webhook', dup, null)).toBe('Each header name can appear once.');
  });

  it('puts a 422 on the input its field names, or at the top', () => {
    const form = formFromChannel(WEBHOOK, 'webhook');
    expect(slotOf('url', 'webhook', form)).toEqual({ kind: 'destination' });
    expect(slotOf('webhook_url', 'slack', form)).toEqual({ kind: 'destination' });
    expect(slotOf('headers.authorization', 'webhook', form)).toEqual({ kind: 'header', id: form.headers[0]!.id });
    expect(slotOf('headers[1]', 'webhook', form)).toEqual({ kind: 'header', id: form.headers[1]!.id });
    expect(slotOf('headers.Nope', 'webhook', form)).toEqual({ kind: 'headers' });
    expect(slotOf('secret', 'webhook', form)).toEqual({ kind: 'secret' });
    expect(slotOf('config', 'webhook', form)).toBeNull();
    expect(slotOf(null, 'webhook', form)).toBeNull();
  });

  describe('last test', () => {
    afterEach(() => vi.useRealTimers());

    it('says this visit’s result in the server’s words, else the stored one, else not tested', () => {
      vi.useFakeTimers({ toFake: ['Date'] });
      vi.setSystemTime(new Date('2026-10-29T14:30:00Z'));
      const twoHoursAgo = '2026-10-29T12:30:00Z';
      expect(lastTest({ last_test_status: 'delivered', last_test_at: twoHoursAgo }, undefined))
        .toEqual({ text: expect.stringMatching(/^Delivered · 2 h ago · \d\d:\d\d$/), failed: false });
      expect(lastTest({ last_test_status: 'failed', last_test_at: twoHoursAgo }, undefined).failed).toBe(true);
      expect(lastTest({ last_test_status: 'failed', last_test_at: twoHoursAgo }, { delivered: true, message: 'Delivered to #ops', at: '2026-10-29T14:29:30Z' }))
        .toEqual({ text: expect.stringMatching(/^Delivered to #ops · just now · /), failed: false });
      expect(lastTest({ last_test_status: null, last_test_at: null }, undefined)).toEqual({ text: 'Not tested yet', failed: false });
      expect(lastTest({}, undefined).text).toBe('Not tested yet');
    });

    it('says still trying until the stored time differs from before the test, whatever the clocks say', () => {
      const trying = { delivered: false, stillTrying: true, message: 'Still trying.', at: '2026-10-29T14:29:30Z', previousAt: '2026-10-29T12:30:00Z' };
      expect(lastTest({ last_test_status: 'failed', last_test_at: '2026-10-29T12:30:00Z' }, trying)).toEqual({ text: 'Still trying.', failed: false });
      // The server's clock behind the browser's: earlier than the attempt, and still the answer
      expect(lastTest({ last_test_status: 'delivered', last_test_at: '2026-10-29T14:20:00Z' }, trying).text).toMatch(/^Delivered · /);
      // No test before this one
      expect(lastTest({ last_test_status: null, last_test_at: null }, { ...trying, previousAt: null }).text).toBe('Still trying.');
    });

    it('ends a still-trying test when the channel answers, or says no result came at the limit', () => {
      const at = '2026-10-29T14:00:00Z';
      const start = new Date(at).getTime();
      const tests = {
        c1: { delivered: false, stillTrying: true, message: 'Still trying.', at, previousAt: null },
        c2: { delivered: true, message: 'Delivered', at },
      };
      const unanswered = [{ id: 'c1', last_test_at: null }, { id: 'c2', last_test_at: at }];
      expect(settledTests(tests, unanswered, start + 1000)).toBe(tests);

      const answered = settledTests(tests, [{ id: 'c1', last_test_at: '2026-10-29T13:59:00Z' }], start + 1000);
      expect(answered.c1).toBeUndefined();
      expect(answered.c2).toBe(tests.c2);

      const late = settledTests(tests, unanswered, start + STILL_TRYING_LIMIT_MS);
      expect(late.c1).toEqual({ delivered: false, message: 'No result came back. Send another test to check.', at });
      expect(lastTest({ last_test_status: null, last_test_at: null }, late.c1).failed).toBe(true);
      expect(settledTests(late, unanswered, start + STILL_TRYING_LIMIT_MS + 1)).toBe(late);
    });
  });
});
