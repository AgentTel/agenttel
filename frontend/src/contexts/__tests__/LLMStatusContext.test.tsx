import { afterEach, describe, it, expect, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import { LLMStatusProvider, useLLMStatus } from '../LLMStatusContext'
import { api, type LLMConfig } from '@/api/client'

const CONFIG: LLMConfig = {
  provider: 'openai', model: '', base_url: null, base_url_set: false, api_key_set: false,
  fallback_provider: '', background_agents_enabled: true,
}

function Probe() {
  const { configured, mode } = useLLMStatus()
  return <output data-testid="status">{`${String(configured)} ${String(mode)}`}</output>
}

async function statusFor(config: LLMConfig) {
  vi.spyOn(api, 'getLLMConfig').mockResolvedValue(config)
  render(<LLMStatusProvider><Probe /></LLMStatusProvider>)
  await waitFor(() => expect(screen.getByTestId('status').textContent).not.toMatch(/^null/))
  return screen.getByTestId('status').textContent
}

describe('LLMStatusProvider', () => {
  afterEach(() => vi.restoreAllMocks())

  it('counts a keyless local model as configured for someone who can\'t read its URL', async () => {
    expect(await statusFor({ ...CONFIG, base_url_set: true })).toBe('true null')
  })

  it('counts a key as configured', async () => {
    expect(await statusFor({ ...CONFIG, api_key_set: true })).toBe('true null')
  })

  it('runs on rules with neither', async () => {
    expect(await statusFor(CONFIG)).toBe('false rules')
  })

  it('reads the status again when the live socket comes back: a pause may have gone out while it was away', async () => {
    const running = { ...CONFIG, api_key_set: true }
    expect(await statusFor(running)).toBe('true null')
    vi.mocked(api.getLLMConfig).mockResolvedValue({ ...running, llm_disabled: true })

    window.dispatchEvent(new CustomEvent('agenttel:ws', { detail: { type: 'ws_reconnected' } }))

    await waitFor(() => expect(screen.getByTestId('status').textContent).toBe('true paused'))
  })

  it.each([
    ['paused', 'true paused'],
    ['rules', 'true rules'],
    ['on', 'true null'],
  ])('takes the mode %s from the status the server keeps', async (mode, shown) => {
    const status = { mode, provider: 'anthropic', model: 'x' } as LLMConfig['status']
    expect(await statusFor({ ...CONFIG, api_key_set: true, status })).toBe(shown)
  })
})
