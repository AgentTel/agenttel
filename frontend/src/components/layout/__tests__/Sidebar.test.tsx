import { describe, it, expect, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { SidebarProvider } from '../SidebarContext'
import { Sidebar } from '../Sidebar'

// The same count as the Decisions page: proposals and agent requests waiting
vi.mock('../../decisions/useDecisionQueue', () => ({ useDecisionCount: () => 3 }))
vi.mock('../../../auth/useAuth', () => ({ useAuth: () => ({ logout: vi.fn() }) }))
vi.mock('../../../contexts/ChatPanelContext', () => ({ useChatPanel: () => ({ open: vi.fn() }) }))
vi.mock('../SidebarAgentList', () => ({ SidebarAgentList: () => null }))
// The core build's places; an installed extension adds its own after SLOs
vi.mock('@extensions', () => ({ extensions: { navItems: [] } }))

function renderSidebar() {
  render(
    <MemoryRouter initialEntries={['/settings/llm']}>
      <SidebarProvider>
        <Sidebar showLogout={false} />
      </SidebarProvider>
    </MemoryRouter>,
  )
  return screen.getByRole('complementary', { name: 'Main navigation' })
}

describe('Sidebar', () => {
  it('lists the places in the design order, each linking to its route', () => {
    const nav = renderSidebar()
    const links = within(nav).getAllByRole('link')
    expect(links.map(l => [l.textContent?.replace(/\d+$/, ''), l.getAttribute('href')])).toEqual([
      ['Home', '/'],
      ['Decisions', '/decisions'],
      ['SLOs', '/slos'],
      ['Services', '/services'],
      ['Traces', '/traces'],
      ['Report', '/report'],
      ['Settings', '/settings'],
    ])
  })

  it('counts waiting decisions in blue, not red', () => {
    const nav = renderSidebar()
    const count = within(within(nav).getByRole('link', { name: /Decisions/ })).getByText('3')
    expect(count).toHaveClass('bg-accent-soft', 'text-accent-text')
  })

  it('has one Settings item, active on every Settings section', () => {
    const nav = renderSidebar()
    expect(within(nav).queryByRole('link', { name: /Topology|Approvals|Data Sources|LLM Usage/ })).not.toBeInTheDocument()
    expect(within(nav).getByRole('link', { name: 'Settings' })).toHaveAttribute('aria-current', 'page')
  })
})
