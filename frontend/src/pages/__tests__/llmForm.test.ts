import { describe, it, expect } from 'vitest';
import type { LLMConfig } from '../../api/client';
import {
  buildUpdate, choiceOf, destinationChanged, formFrom, formProblem, keyProblem, keyRequired, keyRequiredText, slotOf, withChoice,
} from '../settings/llmForm';

// The LLM form against the server's one rule: a saved key never moves without being typed.

const config = (over: Partial<LLMConfig> = {}): LLMConfig => ({
  provider: 'anthropic', model: '', base_url: '', base_url_set: false, api_key_set: true,
  fallback_provider: '', background_agents_enabled: true, ...over,
});
const COMPAT = config({ provider: 'openai', model: 'llama3.1:8b', base_url: 'http://ollama:11434/v1', base_url_set: true });

describe('LLM form', () => {
  it('shows a saved openai with a URL as the fourth choice, also to someone who can’t read the URL', () => {
    expect(choiceOf(COMPAT)).toBe('compat');
    expect(choiceOf({ ...COMPAT, base_url: null })).toBe('compat');
    expect(choiceOf(config({ provider: 'openai' }))).toBe('openai');
    // An Anthropic gateway stays Anthropic
    expect(choiceOf(config({ base_url: 'https://gw', base_url_set: true }))).toBe('anthropic');
  });

  it('wants the key typed when the provider or the address changes with a key saved', () => {
    const saved = config();
    const moved = withChoice(formFrom(saved), 'openai', saved);
    expect(keyRequired(moved, saved)).toBe(true);
    expect(keyRequiredText(moved, saved)).toBe('Paste the key for OpenAI to save this change.');
    expect(keyRequired({ ...moved, apiKey: 'sk-new' }, saved)).toBe(false);

    const address = { ...formFrom(COMPAT), baseUrl: 'http://other:11434/v1' };
    expect(keyRequired(address, COMPAT)).toBe(true);
    expect(keyRequiredText(address, COMPAT)).toMatch(/server address changed/);
    expect(keyRequired(formFrom(COMPAT), COMPAT)).toBe(false);
  });

  it('asks for no key when none is saved', () => {
    const saved = config({ api_key_set: false });
    expect(keyRequired(withChoice(formFrom(saved), 'openai', saved), saved)).toBe(false);
  });

  it('going back to the saved choice leaves nothing to save', () => {
    const away = withChoice({ ...formFrom(COMPAT), apiKey: 'typed' }, 'anthropic', COMPAT);
    expect(away).toMatchObject({ baseUrl: '', model: '', apiKey: '' });
    const back = withChoice(away, 'compat', COMPAT);
    expect(back).toMatchObject({ baseUrl: 'http://ollama:11434/v1', model: 'llama3.1:8b', apiKey: '' });
    expect(buildUpdate(back, COMPAT)).toEqual({});
    expect(destinationChanged(back, COMPAT)).toBe(false);
  });

  it('never sends a base URL for a hidden field, unless leaving a local server for OpenAI', () => {
    const saved = config({ provider: 'openai', model: 'gpt-4o' });
    expect(buildUpdate({ ...formFrom(saved), apiKey: 'sk-new' }, saved)).toEqual({ api_key: 'sk-new' });

    const gateway = config({ base_url: 'https://gw', base_url_set: true });
    expect(buildUpdate({ ...formFrom(gateway), apiKey: 'typed' }, gateway)).toEqual({ api_key: 'typed' });

    const fresh = config();
    expect(buildUpdate({ ...withChoice(formFrom(fresh), 'openai', fresh), apiKey: 'sk-x' }, fresh))
      .toEqual({ provider: 'openai', api_key: 'sk-x' });

    // A new provider clears it on the server; OpenAI keeps the provider, so it has to say so
    expect(buildUpdate({ ...withChoice(formFrom(COMPAT), 'anthropic', COMPAT), apiKey: 'sk-ant-x' }, COMPAT))
      .toEqual({ provider: 'anthropic', model: '', api_key: 'sk-ant-x' });
    expect(buildUpdate({ ...withChoice(formFrom(COMPAT), 'openai', COMPAT), apiKey: 'sk-x' }, COMPAT))
      .toEqual({ base_url: '', model: '', api_key: 'sk-x' });
  });

  it('saves the fourth choice as provider openai with a URL and a model', () => {
    const saved = config();
    const form = { ...withChoice(formFrom(saved), 'compat', saved), baseUrl: ' http://ollama:11434/v1 ', model: 'llama3', apiKey: 'ollama' };
    expect(buildUpdate(form, saved)).toEqual({ provider: 'openai', base_url: 'http://ollama:11434/v1', model: 'llama3', api_key: 'ollama' });
  });

  it('refuses what can’t work before sending', () => {
    const saved = config();
    const compat = withChoice(formFrom(saved), 'compat', saved);
    expect(formProblem(compat, saved)).toBe('Enter the server address.');
    expect(formProblem({ ...compat, baseUrl: 'http://x/v1' }, saved)).toBe('Enter the model name, as your server lists it.');
    expect(formProblem(formFrom(saved), saved)).toBeNull();
  });

  it('checks a vendor’s key, not a gateway’s or a local server’s', () => {
    const saved = config();
    expect(keyProblem({ ...formFrom(saved), apiKey: 'nope' }, saved)).toMatch(/sk-ant-/);
    expect(keyProblem({ ...formFrom(saved), apiKey: 'sk-ant-1' }, saved)).toBe('');
    const gateway = config({ base_url: 'https://gw', base_url_set: true });
    expect(keyProblem({ ...formFrom(gateway), apiKey: 'nope' }, gateway)).toBe('');
    expect(keyProblem({ ...formFrom(COMPAT), apiKey: 'ollama' }, COMPAT)).toBe('');
    expect(keyProblem({ ...withChoice(formFrom(saved), 'gemini', saved), apiKey: 'nope' }, saved)).toMatch(/AIza/);
  });

  it('names where a refused value belongs', () => {
    expect(slotOf('api_key')).toBe('key');
    expect(slotOf('base_url')).toBe('baseUrl');
    expect(slotOf('model')).toBe('model');
    expect(slotOf('provider')).toBeNull();
    expect(slotOf(null)).toBeNull();
  });
});
