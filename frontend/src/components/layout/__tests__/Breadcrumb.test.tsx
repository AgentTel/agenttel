import { describe, it, expect, vi } from 'vitest'
import { Suspense, type ReactNode } from 'react'
import { render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { ThemeProvider } from '../../../contexts/ThemeContext'
import { CommandPaletteProvider } from '../../../contexts/CommandPaletteContext'
import { TimeRangeProvider } from '../../../contexts/TimeRangeContext'
import { TooltipProvider } from '../../Tooltip'
import { SidebarProvider } from '../SidebarContext'
import { PageTitleProvider, useSetPageLabel } from '../PageTitleContext'
import { TopBar } from '../TopBar'
import { AgentDetailRouter } from '../../../pages/AgentDetailRouter'

const { listAgents } = vi.hoisted(() => ({ listAgents: vi.fn() }))

// The pages themselves don't matter here: the router names them, whichever one it opens
vi.mock('../../../pages/AgentDetail', () => ({ AgentDetail: () => null }))
vi.mock('../../../pages/SloAgentDetail', () => ({ SloAgentDetail: () => null }))
vi.mock('../../../hooks/useWebSocket', () => ({ useWebSocket: () => ({ connected: false, lastEvent: null }) }))
vi.mock('../../../contexts/LLMStatusContext', () => ({ useLLMStatus: () => ({ mode: null }) }))
vi.mock('../../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../api/client')>()
  return { ...actual, api: { ...actual.api, listAgents, getNotificationInbox: vi.fn().mockResolvedValue([]) } }
})

const SLO_ID = '01M5GJCX2CWBYV4CHT4XFGAJW9'

function SloPage({ name }: { name: string }) {
  useSetPageLabel(name)
  return null
}

function renderAt(path: string, page: ReactNode) {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[path]}>
        <ThemeProvider>
          <TimeRangeProvider>
            <TooltipProvider>
              <SidebarProvider>
                <PageTitleProvider>
                  <CommandPaletteProvider>
                    <TopBar />
                  </CommandPaletteProvider>
                  {page}
                </PageTitleProvider>
              </SidebarProvider>
            </TooltipProvider>
          </TimeRangeProvider>
        </ThemeProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('top bar breadcrumb', () => {
  it("names an SLO page by the SLO's name, with a link back to the list", () => {
    renderAt(`/slos/${SLO_ID}`, <SloPage name="checkout availability" />)
    expect(screen.getByText('checkout availability')).toBeInTheDocument()
    expect(screen.queryByText(SLO_ID)).toBeNull()
    expect(screen.getByRole('link', { name: 'SLOs' })).toHaveAttribute('href', '/slos')
  })

  it('falls back to the path when a page sets no label', () => {
    renderAt('/services/checkout', null)
    expect(screen.getByText('checkout')).toBeInTheDocument()
  })

  describe('on an agent page', () => {
    const agentPage = (
      <Suspense fallback={null}>
        <Routes>
          <Route path="/agents/:agentId" element={<AgentDetailRouter />} />
        </Routes>
      </Suspense>
    )
    const topBar = () => within(screen.getByRole('banner'))

    it('names the agent as the API does, with no id', async () => {
      listAgents.mockResolvedValue([{ id: 'plain-agent', name: 'Plain Agent' }])
      renderAt('/agents/plain-agent', agentPage)
      expect(await topBar().findByText('Plain Agent')).toBeInTheDocument()
      expect(topBar().getByText('Agents')).toBeInTheDocument()
      expect(topBar().queryByText('plain-agent')).toBeNull()
    })

    it("names a registered agent before the list answers or its page's code loads", () => {
      listAgents.mockReturnValue(new Promise(() => {}))
      renderAt('/agents/slo-agent', agentPage)
      expect(topBar().getByText('SLO Agent')).toBeInTheDocument()
      expect(topBar().queryByText('slo-agent')).toBeNull()
    })

    it('says Agent, not the id, when the list cannot name it', async () => {
      listAgents.mockRejectedValue(new Error('down'))
      renderAt('/agents/plain-agent', agentPage)
      await waitFor(() => expect(listAgents).toHaveBeenCalled())
      expect(await topBar().findByText('Agent')).toBeInTheDocument()
      expect(topBar().queryByText('plain-agent')).toBeNull()
    })

    it('says Agent for an id nobody has, with the page saying it found none', async () => {
      listAgents.mockResolvedValue([{ id: 'plain-agent', name: 'Plain Agent' }])
      renderAt('/agents/no-such-agent', agentPage)
      expect(await screen.findByText(/no agent called/)).toBeInTheDocument()
      expect(topBar().getByText('Agent')).toBeInTheDocument()
      expect(topBar().queryByText('no-such-agent')).toBeNull()
    })
  })
})
