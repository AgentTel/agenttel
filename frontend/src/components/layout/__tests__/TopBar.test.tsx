import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { ThemeProvider } from '@/contexts/ThemeContext'
import { CommandPaletteProvider } from '@/contexts/CommandPaletteContext'
import { TooltipProvider } from '../../Tooltip'
import { SIDEBAR_ID, SidebarProvider, useSidebar } from '../SidebarContext'
import { PageTitleProvider } from '../PageTitleContext'
import { TopBar } from '../TopBar'

const llm = vi.hoisted(() => ({ mode: null as 'rules' | 'paused' | null }))
vi.mock('../../../contexts/LLMStatusContext', () => ({ useLLMStatus: () => llm }))
const ws = vi.hoisted(() => ({ lastEvent: null as { type: string } | null }))
vi.mock('../../../hooks/useWebSocket', () => ({ useWebSocket: () => ({ connected: false, lastEvent: ws.lastEvent }) }))
vi.mock('../../../api/client', () => ({
  api: { getNotificationInbox: async () => [], markNotificationRead: vi.fn(), markAllNotificationsRead: vi.fn() },
}))

function Where() {
  return <output data-testid="where">{useLocation().pathname}</output>
}

// What the sidebar reads from its context: the drawer sends focus back to the menu button through it
let sidebar: ReturnType<typeof useSidebar> | null = null
function SidebarProbe() {
  sidebar = useSidebar()
  return null
}

function tree(url: string, client: QueryClient) {
  return (
    <QueryClientProvider client={client}>
      <ThemeProvider>
        <MemoryRouter initialEntries={[url]}>
          <SidebarProvider>
            <PageTitleProvider>
              <TooltipProvider>
                <CommandPaletteProvider>
                  <TopBar />
                </CommandPaletteProvider>
                <Where />
                <SidebarProbe />
              </TooltipProvider>
            </PageTitleProvider>
          </SidebarProvider>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>
  )
}

function renderAt(url: string) {
  render(tree(url, new QueryClient()))
}

describe('TopBar', () => {
  beforeEach(() => {
    llm.mode = null
    ws.lastEvent = null
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it.each(['approval_resolved', 'approval_requested'])('asks for the approvals again on %s, so a closed request leaves an open queue', type => {
    const client = new QueryClient()
    const invalidate = vi.spyOn(client, 'invalidateQueries')
    const view = render(tree('/decisions', client))
    ws.lastEvent = { type }
    view.rerender(tree('/decisions', client))
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['approvals'] })
  })

  it('shows the time control on a page the range drives', () => {
    renderAt('/services?from=now-6h&to=now')
    expect(screen.getByRole('button', { name: /Time range: Last 6 hours/ })).toBeInTheDocument()
  })

  it('shows the time control on Traces, not on one trace', () => {
    renderAt('/traces')
    expect(screen.getByRole('button', { name: /Time range: Last 1 hour/ })).toBeInTheDocument()
  })

  it('drops the time control on one trace', () => {
    renderAt('/traces/abc123')
    expect(screen.queryByRole('button', { name: /Time range/ })).not.toBeInTheDocument()
  })

  it('drops the time control on a page without time', () => {
    renderAt('/settings/llm')
    expect(screen.queryByRole('button', { name: /Time range/ })).not.toBeInTheDocument()
  })

  it('names the page, not its path', () => {
    renderAt('/decisions')
    expect(screen.getByRole('banner')).toHaveTextContent('Decisions')
  })

  it('shows Rules mode, which opens the LLM settings', async () => {
    llm.mode = 'rules'
    renderAt('/')
    await userEvent.click(screen.getByRole('button', { name: 'Rules mode' }))
    expect(screen.getByTestId('where')).toHaveTextContent('/settings/llm')
  })

  it('shows no chip while the LLM is on', () => {
    renderAt('/')
    expect(screen.queryByRole('button', { name: /Rules mode|LLM paused/ })).not.toBeInTheDocument()
  })

  // A disclosure: named as the drawer is, it says whether that's open and which element it is
  it('opens and closes the drawer from its menu button, the one the drawer sends focus back to as it closes', async () => {
    // Below md, where the menu button is drawn and the sidebar is the phone's drawer: from md up there's none to open
    vi.stubGlobal('innerWidth', 390)
    renderAt('/')
    const menu = screen.getByRole('button', { name: 'Main navigation' })
    expect(sidebar?.menuButtonRef.current).toBe(menu)
    expect(menu).toHaveAttribute('aria-controls', SIDEBAR_ID)
    expect(menu).toHaveAttribute('aria-expanded', 'false')
    await userEvent.click(menu)
    expect(sidebar?.mobileOpen).toBe(true)
    expect(menu).toHaveAttribute('aria-expanded', 'true')
    await userEvent.click(menu)
    expect(sidebar?.mobileOpen).toBe(false)
    expect(menu).toHaveAttribute('aria-expanded', 'false')
  })
})
