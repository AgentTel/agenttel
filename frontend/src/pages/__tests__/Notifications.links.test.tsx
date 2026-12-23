import { describe, expect, it, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'
import type { NotificationInboxItem } from '../../api/client'

// The core build: its registry adds no pages (extensions/__tests__/core-pages.test.ts), so a
// link to an incident has nowhere to go.
vi.mock('@extensions', () => ({ extensions: { routes: [] } }))

const { markNotificationRead } = vi.hoisted(() => ({ markNotificationRead: vi.fn(async () => undefined) }))
const inbox: NotificationInboxItem[] = [
  { id: 'n1', type: 'incident', title: 'Checkout is failing', body: 'Errors on POST /pay', severity: 'high', link: '/incidents/i1', read: false, created_at: '2026-11-03T08:00:00Z' },
  { id: 'n2', type: 'slo_alert', title: 'Checkout SLO is burning', body: 'Fast burn', severity: 'high', link: '/slos/s1', read: false, created_at: '2026-11-03T07:00:00Z' },
]
vi.mock('../../api/client', () => ({
  api: { getNotificationInbox: async () => inbox, markNotificationRead, markAllNotificationsRead: vi.fn() },
}))

import { Notifications } from '../Notifications'

function CurrentUrl() {
  return <output data-testid="url">{useLocation().pathname}</output>
}

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={['/notifications']}>
        <Notifications />
        <CurrentUrl />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('the Notifications page on a phone', () => {
  // On one line at 320px, the filters and Mark All Read pushed the page wider than the screen
  it("puts the filters and Mark All Read on lines of their own where they don't fit beside the title", async () => {
    renderPage()

    const markAll = await screen.findByRole('button', { name: 'Mark All Read' })
    const filters = screen.getByRole('button', { name: 'All' }).parentElement!
    const heading = screen.getByRole('heading', { level: 1, name: 'Notifications' })
    let header = heading.parentElement!
    while (!header.contains(markAll)) header = header.parentElement!

    expect(header).toHaveClass('flex', 'flex-wrap')
    expect(markAll.parentElement).toHaveClass('flex', 'flex-wrap')
    expect(filters).toHaveClass('flex', 'flex-wrap')
  })
})

describe('the Notifications page links only to pages this build has', () => {
  it('shows and reads one whose page only an extension has, and stays put', async () => {
    renderPage()

    await userEvent.click(await screen.findByText('Checkout is failing'))

    expect(screen.getByText('Errors on POST /pay')).toBeInTheDocument()
    expect(markNotificationRead).toHaveBeenCalledWith('n1')
    expect(screen.getByTestId('url').textContent).toBe('/notifications')
  })

  it('offers View details only on one whose page this build has', async () => {
    renderPage()

    const elsewhere = (await screen.findByText('Checkout is failing')).closest('button') as HTMLElement
    const core = screen.getByText('Checkout SLO is burning').closest('button') as HTMLElement

    expect(within(elsewhere).queryByText('View details')).not.toBeInTheDocument()
    expect(within(core).getByText('View details')).toBeInTheDocument()
  })

  it("opens one whose page is core's", async () => {
    renderPage()

    await userEvent.click(await screen.findByText('Checkout SLO is burning'))

    expect(screen.getByTestId('url').textContent).toBe('/slos/s1')
  })
})
