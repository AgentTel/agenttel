import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'

vi.mock('../../../hooks/usePrefersReducedMotion', () => ({
  usePrefersReducedMotion: () => true,
}))

import { AgentMetricCards, AgentMetricCardsSkeleton } from '../AgentMetricCards'

describe('AgentMetricCards', () => {
  it('renders 4 metric cards', () => {
    render(<AgentMetricCards actionsToday={5} executionSuccessPercent={95} lastRun={new Date().toISOString()} loopIntervalSeconds={30} />)
    expect(screen.getByText('Actions Today')).toBeInTheDocument()
    expect(screen.getByText('Exec success')).toBeInTheDocument()
    expect(screen.getByText('Last Run')).toBeInTheDocument()
    expect(screen.getByText('Loop Interval')).toBeInTheDocument()
  })

  it('shows correct labels', () => {
    render(<AgentMetricCards actionsToday={10} executionSuccessPercent={88.5} lastRun={null} loopIntervalSeconds={60} />)
    expect(screen.getByText('Actions Today')).toBeInTheDocument()
    expect(screen.getByText('Exec success')).toBeInTheDocument()
    expect(screen.getByText('Last Run')).toBeInTheDocument()
    expect(screen.getByText('Loop Interval')).toBeInTheDocument()
  })

  it('shows correct values from data', () => {
    render(<AgentMetricCards actionsToday={42} executionSuccessPercent={95.5} lastRun={null} loopIntervalSeconds={30} />)
    expect(screen.getByText('42')).toBeInTheDocument()
    expect(screen.getByText('95.5%')).toBeInTheDocument()
    expect(screen.getByText('Never')).toBeInTheDocument()
    expect(screen.getByText('30s')).toBeInTheDocument()
  })

  it('shows skeleton when loading', () => {
    const { container } = render(<AgentMetricCardsSkeleton />)
    expect(container.querySelectorAll('.animate-pulse').length).toBeGreaterThanOrEqual(1)
  })

  it('handles null execution-success gracefully', () => {
    render(<AgentMetricCards actionsToday={0} executionSuccessPercent={null} lastRun={null} loopIntervalSeconds={30} />)
    expect(screen.getByText('--')).toBeInTheDocument()
  })
})
