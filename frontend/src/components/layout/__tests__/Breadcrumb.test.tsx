import { describe, it, expect, vi } from 'vitest'
import type { ReactNode } from 'react'
import { render, screen } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import { ThemeProvider } from '../../../contexts/ThemeContext'
import { TimeRangeProvider } from '../../../contexts/TimeRangeContext'
import { TooltipProvider } from '../../Tooltip'
import { SidebarProvider } from '../SidebarContext'
import { PageTitleProvider, useSetPageLabel } from '../PageTitleContext'
import { TopBar } from '../TopBar'

vi.mock('../../../hooks/useWebSocket', () => ({ useWebSocket: () => ({ connected: false, lastEvent: null }) }))
vi.mock('../../../contexts/LLMStatusContext', () => ({ useLLMStatus: () => ({ mode: null }) }))
vi.mock('../../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../../api/client')>()
  return { ...actual, api: { ...actual.api, getNotificationInbox: vi.fn().mockResolvedValue([]) } }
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
                  <TopBar />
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
})
