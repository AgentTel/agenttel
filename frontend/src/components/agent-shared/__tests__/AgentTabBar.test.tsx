import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

vi.mock('../../../hooks/usePrefersReducedMotion', () => ({
  usePrefersReducedMotion: () => true,
}))

import { AgentTabBar, type TabDefinition } from '../AgentTabBar'

const tabs: TabDefinition[] = [
  { id: 'overview', label: 'Overview' },
  { id: 'coverage', label: 'Coverage' },
  { id: 'proposals', label: 'Proposals', count: 3 },
  { id: 'settings', label: 'Settings' },
]

describe('AgentTabBar', () => {
  it('renders all tab labels', () => {
    render(<AgentTabBar tabs={tabs} activeTab="overview" onTabChange={vi.fn()} />)
    expect(screen.getByText('Overview')).toBeInTheDocument()
    expect(screen.getByText('Coverage')).toBeInTheDocument()
    expect(screen.getByText('Proposals')).toBeInTheDocument()
    expect(screen.getByText('Settings')).toBeInTheDocument()
  })

  it('shows active tab with aria-selected', () => {
    render(<AgentTabBar tabs={tabs} activeTab="overview" onTabChange={vi.fn()} />)
    const overviewTab = screen.getByRole('tab', { name: /Overview/ })
    expect(overviewTab).toHaveAttribute('aria-selected', 'true')
  })

  it('clicking tab calls onTabChange with correct id', async () => {
    const user = userEvent.setup()
    const onTabChange = vi.fn()
    render(<AgentTabBar tabs={tabs} activeTab="overview" onTabChange={onTabChange} />)
    await user.click(screen.getByRole('tab', { name: /Coverage/ }))
    expect(onTabChange).toHaveBeenCalledWith('coverage')
  })

  it('shows badge count on tabs that have counts', () => {
    render(<AgentTabBar tabs={tabs} activeTab="overview" onTabChange={vi.fn()} />)
    expect(screen.getByText('3')).toBeInTheDocument()
  })

  it('keyboard: ArrowRight moves to next tab', async () => {
    const user = userEvent.setup()
    render(<AgentTabBar tabs={tabs} activeTab="overview" onTabChange={vi.fn()} />)
    const firstTab = screen.getByRole('tab', { name: /Overview/ })
    firstTab.focus()
    await user.keyboard('{ArrowRight}')
    expect(document.activeElement).toBe(screen.getByRole('tab', { name: /Coverage/ }))
  })

  it('keyboard: ArrowLeft wraps to last tab', async () => {
    const user = userEvent.setup()
    render(<AgentTabBar tabs={tabs} activeTab="overview" onTabChange={vi.fn()} />)
    const firstTab = screen.getByRole('tab', { name: /Overview/ })
    firstTab.focus()
    await user.keyboard('{ArrowLeft}')
    expect(document.activeElement).toBe(screen.getByRole('tab', { name: /Settings/ }))
  })

  it('has role="tablist" and role="tab"', () => {
    render(<AgentTabBar tabs={tabs} activeTab="overview" onTabChange={vi.fn()} />)
    expect(screen.getByRole('tablist')).toBeInTheDocument()
    expect(screen.getAllByRole('tab').length).toBe(4)
  })
})
