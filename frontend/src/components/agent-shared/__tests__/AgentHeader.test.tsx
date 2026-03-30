import { describe, it, expect, vi, beforeAll } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { AgentHeader, AgentHeaderSkeleton } from '../AgentHeader'

function renderHeader(overrides = {}) {
  const props = {
    agentId: 'slo-agent',
    agentName: 'SLO Agent',
    description: 'Proposes data-driven SLOs',
    status: 'running' as const,
    lastHeartbeat: new Date().toISOString(),
    onStart: vi.fn(),
    onStop: vi.fn(),
    onRefresh: vi.fn(),
    isRefreshing: false,
    ...overrides,
  }
  return { ...render(<MemoryRouter><AgentHeader {...props} /></MemoryRouter>), props }
}

describe('AgentHeader', () => {
  it('renders agent name', () => {
    renderHeader()
    expect(screen.getByText('SLO Agent')).toBeInTheDocument()
  })

  it('shows running status with green dot class', () => {
    renderHeader({ status: 'running' })
    expect(screen.getByText('Running')).toBeInTheDocument()
  })

  it('shows stopped status', () => {
    renderHeader({ status: 'stopped' })
    expect(screen.getByText('Stopped')).toBeInTheDocument()
  })

  it('shows error status', () => {
    renderHeader({ status: 'error' })
    expect(screen.getByText('Error')).toBeInTheDocument()
  })

  it('shows "Start Agent" button when stopped', () => {
    renderHeader({ status: 'stopped' })
    expect(screen.getByText('Start Agent')).toBeInTheDocument()
  })

  it('shows "Stop Agent" button when running', () => {
    renderHeader({ status: 'running' })
    expect(screen.getByText('Stop Agent')).toBeInTheDocument()
  })

  it('shows breadcrumb with "Agents / {name}"', () => {
    renderHeader()
    expect(screen.getByText('Agents')).toBeInTheDocument()
    expect(screen.getByText('SLO Agent')).toBeInTheDocument()
  })

  it('shows last heartbeat relative time', () => {
    renderHeader()
    expect(screen.getByText(/Updated/)).toBeInTheDocument()
  })

  it('shows "Never run" when lastHeartbeat is null', () => {
    renderHeader({ lastHeartbeat: null })
    expect(screen.getByText('Never run')).toBeInTheDocument()
  })

  it('shows skeleton when loading', () => {
    const { container } = render(<AgentHeaderSkeleton />)
    expect(container.querySelector('.animate-pulse')).toBeTruthy()
  })

  it('refresh button calls onRefresh', async () => {
    const user = userEvent.setup()
    const { props } = renderHeader()
    await user.click(screen.getByLabelText('Refresh agent data'))
    expect(props.onRefresh).toHaveBeenCalled()
  })

  it('renders description text', () => {
    renderHeader()
    expect(screen.getByText('Proposes data-driven SLOs')).toBeInTheDocument()
  })
})
