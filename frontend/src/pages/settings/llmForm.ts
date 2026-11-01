/**
 * The LLM form's rules (mock 6, Rohit's decision of 31 Oct), against the server's:
 * a saved key never moves without being typed again.
 *
 *   Anthropic, OpenAI, Gemini ──▶ a key only
 *   Local or other ──▶ a server address and a model name; saves as provider openai with a URL
 *   provider or address differs, key saved, none typed ──▶ Save waits for the key
 *   back to the saved choice ──▶ its address and model return: nothing left to save
 *
 * Only the platform admin can edit, and a hidden field never sends base_url "": that
 * would clear a saved URL. A null base_url means it isn't shown: to anyone else, or to
 * the platform admin when the saved URL can't be read.
 */
import type { LLMConfig, LLMConfigUpdate, LlmFailureReason } from '@/api/client'

export type LlmChoice = 'anthropic' | 'openai' | 'gemini' | 'compat'

export const CHOICES: { value: LlmChoice; label: string }[] = [
  { value: 'anthropic', label: 'Anthropic' },
  { value: 'openai', label: 'OpenAI' },
  { value: 'gemini', label: 'Google Gemini' },
  { value: 'compat', label: 'Local or other (OpenAI-compatible)' },
]

/** Where the key comes from, for a choice with a vendor. */
export const KEY_SOURCE: Partial<Record<LlmChoice, string>> = {
  anthropic: 'console.anthropic.com',
  openai: 'platform.openai.com',
  gemini: 'aistudio.google.com',
}

export const REASON_LABEL: Record<LlmFailureReason, string> = {
  invalid_key: 'Invalid key',
  quota: 'Out of quota',
  rate_limited: 'Rate limited',
  unreachable: 'Couldn’t reach the provider',
  timeout: 'Timed out',
  other: 'Another error',
}

export interface LlmFormState {
  choice: LlmChoice
  baseUrl: string
  model: string
  apiKey: string
  agentCycles: boolean
}

export function choiceLabel(choice: LlmChoice): string {
  return CHOICES.find(c => c.value === choice)!.label
}

/** A saved openai with a URL is the fourth choice. */
export function choiceOf(config: Pick<LLMConfig, 'provider' | 'base_url_set'>): LlmChoice {
  if (config.provider === 'openai' && config.base_url_set) return 'compat'
  return config.provider === 'anthropic' || config.provider === 'gemini' ? config.provider : 'openai'
}

function providerOf(choice: LlmChoice): 'anthropic' | 'openai' | 'gemini' {
  return choice === 'compat' ? 'openai' : choice
}

export function formFrom(config: LLMConfig): LlmFormState {
  return {
    choice: choiceOf(config),
    baseUrl: config.base_url ?? '',
    model: config.model,
    apiKey: '',
    agentCycles: config.background_agents_enabled,
  }
}

/**
 * The form after a provider is picked. A key typed for one provider doesn't carry over
 * to another; back at the saved choice, its address and model return.
 */
export function withChoice(form: LlmFormState, choice: LlmChoice, config: LLMConfig): LlmFormState {
  if (choice === form.choice) return form
  const saved = choice === choiceOf(config)
  return {
    ...form,
    choice,
    apiKey: '',
    baseUrl: saved ? config.base_url ?? '' : '',
    model: saved ? config.model : '',
  }
}

/** The form sends the key somewhere other than where the saved one goes. */
export function destinationChanged(form: LlmFormState, config: LLMConfig): boolean {
  if (form.choice !== choiceOf(config)) return true
  return form.choice === 'compat' && form.baseUrl.trim() !== (config.base_url ?? '')
}

/** A key is saved and it would move: the server wants it typed in the same request. */
export function keyRequired(form: LlmFormState, config: LLMConfig): boolean {
  return config.api_key_set && destinationChanged(form, config) && !form.apiKey.trim()
}

/** The sentence under the key field while keyRequired holds. */
export function keyRequiredText(form: LlmFormState, config: LLMConfig): string {
  return form.choice === choiceOf(config)
    ? 'The server address changed: paste the key again, so it isn’t sent somewhere new.'
    : `Paste the key for ${choiceLabel(form.choice)} to save this change.`
}

/** A key that can't belong to this vendor; a gateway or a local server has its own. */
export function keyProblem(form: LlmFormState, config: LLMConfig): string {
  const key = form.apiKey.trim()
  if (!key) return ''
  const atGateway = form.choice === choiceOf(config) && config.base_url_set
  if (form.choice === 'anthropic' && !atGateway && !key.startsWith('sk-ant-')) return 'Anthropic keys start with "sk-ant-".'
  if (form.choice === 'openai' && !key.startsWith('sk-')) return 'OpenAI keys start with "sk-".'
  if (form.choice === 'gemini' && !key.startsWith('AIza')) return 'Google AI keys start with "AIza".'
  return ''
}

/** What stops Save beyond the key, in words; null when the form can be sent. */
export function formProblem(form: LlmFormState, config: LLMConfig): string | null {
  if (form.choice !== 'compat') return null
  if (!form.baseUrl.trim()) return 'Enter the server address.'
  if (destinationChanged(form, config) && !form.model.trim()) return 'Enter the model name, as your server lists it.'
  return null
}

/**
 * PUT's body: only what changed. A new provider with no base_url clears the saved one on
 * the server; leaving a local server for OpenAI keeps the provider, so it says so.
 */
export function buildUpdate(form: LlmFormState, config: LLMConfig): LLMConfigUpdate {
  const update: LLMConfigUpdate = {}
  const saved = choiceOf(config)
  const provider = providerOf(form.choice)
  if (provider !== config.provider) update.provider = provider
  if (form.choice === 'compat') {
    if (form.baseUrl.trim() !== (config.base_url ?? '')) update.base_url = form.baseUrl.trim()
    if (form.model.trim() !== config.model) update.model = form.model.trim()
  } else if (form.choice !== saved) {
    if (form.choice === 'openai' && saved === 'compat') update.base_url = ''
    // The saved model is another provider's, or the server's: this one's default instead
    if (config.model) update.model = ''
  }
  if (form.apiKey.trim()) update.api_key = form.apiKey.trim()
  if (form.agentCycles !== config.background_agents_enabled) update.background_agents_enabled = form.agentCycles
  return update
}

/** Where a 422's field belongs in the form; anything else goes at the top. */
export type LlmSlot = 'key' | 'baseUrl' | 'model' | null

export function slotOf(field: string | null): LlmSlot {
  if (field === 'api_key') return 'key'
  if (field === 'base_url') return 'baseUrl'
  return field === 'model' ? 'model' : null
}
