import { describe, it, expect, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { SidebarProvider } from '../SidebarContext'
import { Sidebar } from '../Sidebar'
import { TooltipProvider } from '../../Tooltip'

// The same count as the Decisions page: proposals and agent requests waiting
vi.mock('../../decisions/useDecisionQueue', () => ({ useDecisionCount: () => 3 }))
vi.mock('../../../auth/useAuth', () => ({ useAuth: () => ({ logout: vi.fn() }) }))
// The chat panel's context, with the ref its chat button registers through
const registerChatButton = vi.hoisted(() => vi.fn())
vi.mock('../../../contexts/ChatPanelContext', () => ({ useChatPanel: () => ({ open: vi.fn(), registerChatButton }) }))
vi.mock('../SidebarAgentList', () => ({ SidebarAgentList: () => null }))
// The core build's places; an installed extension adds its own after SLOs
vi.mock('@extensions', () => ({ extensions: { navItems: [] } }))

function renderSidebar() {
  render(
    <MemoryRouter initialEntries={['/settings/llm']}>
      <SidebarProvider>
        <TooltipProvider>
          <Sidebar showLogout={false} />
        </TooltipProvider>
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

  // Focus goes to it when the chat panel closes and its opener isn't known or can't take focus
  it.each([
    ['expanded', 'false', 'Ask Agent'],
    ['collapsed', 'true', 'Open chat'],
  ])('registers its chat button with the chat panel, %s', (_, collapsed, name) => {
    localStorage.setItem('agenttel_sidebar_collapsed', collapsed)
    const nav = renderSidebar()
    expect(registerChatButton).toHaveBeenLastCalledWith(within(nav).getByRole('button', { name }))
  })
})
