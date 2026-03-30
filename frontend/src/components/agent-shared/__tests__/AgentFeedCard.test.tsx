import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Shield } from 'lucide-react'

vi.mock('../../../hooks/usePrefersReducedMotion', () => ({
  usePrefersReducedMotion: () => true,
}))

import { AgentFeedCard, type AgentFeedCardProps } from '../AgentFeedCard'

const defaultProps: AgentFeedCardProps = {
  id: 'card-1',
  cardType: 'proposal',
  agentId: 'slo-agent',
  agentName: 'SLO Agent',
  agentIcon: Shield,
  title: 'Set SLO for auth-service',
  impactLine: 'auth-service has no coverage',
  timestamp: new Date().toISOString(),
  decisionTrail: [
    { phase: 'observed', summary: 'No SLO found', timestamp: new Date().toISOString() },
    { phase: 'decided', summary: 'Propose 99.9% availability', timestamp: new Date().toISOString() },
  ],
  actions: [
    { label: 'Accept', variant: 'primary', onClick: vi.fn() },
    { label: 'Reject', variant: 'outline', onClick: vi.fn() },
  ],
}

describe('AgentFeedCard', () => {
  it('renders headline and description', () => {
    render(<AgentFeedCard {...defaultProps} />)
    expect(screen.getByText('Set SLO for auth-service')).toBeInTheDocument()
    expect(screen.getByText('auth-service has no coverage')).toBeInTheDocument()
  })

  it('shows agent name', () => {
    render(<AgentFeedCard {...defaultProps} />)
    expect(screen.getByText('SLO Agent')).toBeInTheDocument()
  })

  it('shows timestamp', () => {
    render(<AgentFeedCard {...defaultProps} />)
    // Relative time like "a few seconds ago"
    expect(screen.getByText(/seconds? ago|just now|a few seconds/i)).toBeInTheDocument()
  })

  it('shows severity stripe (border-l class applied)', () => {
    const { container } = render(<AgentFeedCard {...defaultProps} cardType="warning" />)
    const card = container.firstChild as HTMLElement
    expect(card.className).toContain('border-l-red-500')
  })

  it('action buttons render', () => {
    render(<AgentFeedCard {...defaultProps} />)
    expect(screen.getByText('Accept')).toBeInTheDocument()
    expect(screen.getByText('Reject')).toBeInTheDocument()
  })

  it('clicking action button calls callback', async () => {
    const user = userEvent.setup()
    const onClick = vi.fn()
    render(<AgentFeedCard {...defaultProps} actions={[{ label: 'Accept', variant: 'primary', onClick }]} />)
    await user.click(screen.getByText('Accept'))
    expect(onClick).toHaveBeenCalled()
  })

  it('decision trail expands on click', async () => {
    const user = userEvent.setup()
    render(<AgentFeedCard {...defaultProps} />)
    await user.click(screen.getByText('Decision trail'))
    expect(screen.getByText(/No SLO found/)).toBeInTheDocument()
    expect(screen.getByText(/Propose 99.9% availability/)).toBeInTheDocument()
  })
})
