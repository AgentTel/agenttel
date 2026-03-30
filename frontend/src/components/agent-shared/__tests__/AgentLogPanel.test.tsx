import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

vi.mock('../../../hooks/usePrefersReducedMotion', () => ({
  usePrefersReducedMotion: () => true,
}))

vi.mock('../../../hooks/useAgentLogs', () => ({
  useAgentLogs: () => ({ data: { entries: [], has_more: false, total_buffered: 0 } }),
}))

import { AgentLogPanel } from '../AgentLogPanel'

describe('AgentLogPanel', () => {
  it('renders collapsed by default', () => {
    render(<AgentLogPanel agentId="slo-agent" />)
    const toggle = screen.getByRole('button', { name: /Agent Log/i })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
  })

  it('expands on click', async () => {
    const user = userEvent.setup()
    render(<AgentLogPanel agentId="slo-agent" />)
    const toggle = screen.getByRole('button', { name: /Agent Log/i })
    await user.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
  })

  it('shows "No log entries yet" when expanded and empty', async () => {
    const user = userEvent.setup()
    render(<AgentLogPanel agentId="slo-agent" />)
    await user.click(screen.getByRole('button', { name: /Agent Log/i }))
    expect(screen.getByText(/No log entries yet/i)).toBeInTheDocument()
  })

  it('shows level filter when expanded', async () => {
    const user = userEvent.setup()
    render(<AgentLogPanel agentId="slo-agent" />)
    await user.click(screen.getByRole('button', { name: /Agent Log/i }))
    expect(screen.getByLabelText(/Filter log level/i)).toBeInTheDocument()
  })

  it('shows pause button when expanded', async () => {
    const user = userEvent.setup()
    render(<AgentLogPanel agentId="slo-agent" />)
    await user.click(screen.getByRole('button', { name: /Agent Log/i }))
    expect(screen.getByLabelText(/Pause log streaming/i)).toBeInTheDocument()
  })

  it('pause/resume toggle works', async () => {
    const user = userEvent.setup()
    render(<AgentLogPanel agentId="slo-agent" />)
    await user.click(screen.getByRole('button', { name: /Agent Log/i }))
    const pauseBtn = screen.getByLabelText(/Pause log streaming/i)
    await user.click(pauseBtn)
    expect(screen.getByLabelText(/Resume log streaming/i)).toBeInTheDocument()
  })
})
