import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

vi.mock('../../../hooks/usePrefersReducedMotion', () => ({
  usePrefersReducedMotion: () => true,
}))

import { AgentConfigCard, type AgentConfigValues } from '../AgentConfigCard'

const defaultConfig: AgentConfigValues = {
  policy: 'auto-approve',
  loopIntervalSeconds: 30,
  enabled: true,
  sensitivity: 'medium',
}

function renderConfigCard(overrides = {}) {
  const props = {
    agentId: 'slo-agent',
    config: defaultConfig,
    onSave: vi.fn(),
    isSaving: false,
    defaultCollapsed: false,
    ...overrides,
  }
  return { ...render(<AgentConfigCard {...props} />), props }
}

describe('AgentConfigCard', () => {
  it('renders policy dropdown', () => {
    renderConfigCard()
    expect(screen.getByLabelText(/Policy/i)).toBeInTheDocument()
  })

  it('shows an agent on record-only as that, not as the first option', () => {
    renderConfigCard({ config: { ...defaultConfig, policy: 'record-only' } })
    const select = screen.getByLabelText(/Policy/i) as HTMLSelectElement
    expect(select.value).toBe('record-only')
    expect(select.selectedOptions[0]!.text).toBe('Off: record only')
  })

  it('renders loop interval input', () => {
    renderConfigCard()
    expect(screen.getByLabelText(/Loop Interval/i)).toBeInTheDocument()
  })

  it('renders enabled toggle', () => {
    renderConfigCard()
    expect(screen.getByLabelText(/Enabled/i)).toBeInTheDocument()
  })

  it('shows "Save Changes" button when dirty', async () => {
    const user = userEvent.setup()
    renderConfigCard()
    const intervalInput = screen.getByLabelText(/Loop Interval/i)
    await user.clear(intervalInput)
    await user.type(intervalInput, '60')
    expect(screen.getByText('Save Changes')).toBeInTheDocument()
  })

  it('hides "Save Changes" when not dirty', () => {
    renderConfigCard()
    expect(screen.queryByText('Save Changes')).not.toBeInTheDocument()
  })

  it('starts collapsed when defaultCollapsed is true', () => {
    renderConfigCard({ defaultCollapsed: true })
    const toggle = screen.getByRole('button', { name: /Agent Configuration/i })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
  })

  it('expands on click when collapsed', async () => {
    const user = userEvent.setup()
    renderConfigCard({ defaultCollapsed: true })
    const toggle = screen.getByRole('button', { name: /Agent Configuration/i })
    await user.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
  })
})
