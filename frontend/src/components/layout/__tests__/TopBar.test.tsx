import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { ThemeProvider } from '@/contexts/ThemeContext'
import { TooltipProvider } from '../../Tooltip'
import { SidebarProvider } from '../SidebarContext'
import { PageTitleProvider } from '../PageTitleContext'
import { TopBar } from '../TopBar'

const llm = vi.hoisted(() => ({ mode: null as 'rules' | 'paused' | null }))
vi.mock('../../../contexts/LLMStatusContext', () => ({ useLLMStatus: () => llm }))
vi.mock('../../../hooks/useWebSocket', () => ({ useWebSocket: () => ({ connected: false, lastEvent: null }) }))
vi.mock('../../../api/client', () => ({
  api: { getNotificationInbox: async () => [], markNotificationRead: vi.fn(), markAllNotificationsRead: vi.fn() },
}))

function Where() {
  return <output data-testid="where">{useLocation().pathname}</output>
}

function renderAt(url: string) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider>
        <MemoryRouter initialEntries={[url]}>
          <SidebarProvider>
            <PageTitleProvider>
              <TooltipProvider>
                <TopBar />
                <Where />
              </TooltipProvider>
            </PageTitleProvider>
          </SidebarProvider>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  )
}

describe('TopBar', () => {
  beforeEach(() => {
    llm.mode = null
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
})
