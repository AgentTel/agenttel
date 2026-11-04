import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, useLocation } from 'react-router-dom'

// The core build: its registry adds no pages (extensions/__tests__/core-pages.test.ts), so a
// link to an incident has nowhere to go.
vi.mock('@extensions', () => ({ extensions: { routes: [] } }))

import { NotificationCenter, type NotificationItem } from '../NotificationCenter'

function CurrentUrl() {
  return <output data-testid="url">{useLocation().pathname}</output>
}

const item = (id: string, title: string, link: string): NotificationItem => ({
  id, type: 'incident', title, body: `${title}, in full`, severity: 'high', link, read: false, created_at: '2026-11-03T08:00:00Z',
})

async function open(notifications: NotificationItem[], onMarkRead = vi.fn()) {
  render(
    <MemoryRouter initialEntries={['/']}>
      <NotificationCenter notifications={notifications} onMarkRead={onMarkRead} onMarkAllRead={vi.fn()} />
      <CurrentUrl />
    </MemoryRouter>,
  )
  screen.getByRole('button', { name: /Notifications/ }).focus()
  await userEvent.keyboard('{Enter}')
  return onMarkRead
}

describe('a notification links only to a page this build has', () => {
  it('shows and reads one whose page only an extension has, and stays put', async () => {
    const onMarkRead = await open([item('n1', 'Checkout is failing', '/incidents/i1')])

    expect(screen.getByText('Checkout is failing')).toBeInTheDocument()
    expect(screen.getByText('Checkout is failing, in full')).toBeInTheDocument()
    await userEvent.click(await screen.findByRole('menuitem', { name: /Checkout is failing/ }))

    expect(onMarkRead).toHaveBeenCalledWith('n1')
    expect(screen.getByTestId('url').textContent).toBe('/')
  })

  it("opens one whose page is core's", async () => {
    await open([item('n2', 'Checkout SLO is burning', '/slos/s1')])

    await userEvent.click(await screen.findByRole('menuitem', { name: /Checkout SLO is burning/ }))

    expect(screen.getByTestId('url').textContent).toBe('/slos/s1')
  })
})
