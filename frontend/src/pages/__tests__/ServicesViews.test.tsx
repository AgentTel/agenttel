import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, useLocation } from 'react-router-dom'
import type { ReactNode } from 'react'
import { ServicesViews } from '../ServicesViews'

vi.mock('../Services', () => ({
  Services: ({ viewSwitch }: { viewSwitch?: ReactNode }) => (
    <div>
      service list
      {viewSwitch}
    </div>
  ),
}))
vi.mock('../Topology', () => ({ Topology: () => <div>service map</div> }))

function Search() {
  return <output data-testid="search">{useLocation().search}</output>
}

function renderAt(url: string) {
  render(
    <MemoryRouter initialEntries={[url]}>
      <ServicesViews />
      <Search />
    </MemoryRouter>,
  )
}

describe('ServicesViews', () => {
  it('shows the list by default and the map for ?view=map', () => {
    renderAt('/services')
    expect(screen.getByText('service list')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'list' })).toHaveAttribute('aria-pressed', 'true')
  })

  it('opens the map from a link, as the old Topology URL now does', () => {
    renderAt('/services?view=map&node=checkout')
    expect(screen.getByText('service map')).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Services' })).toBeInTheDocument()
  })

  it('switches view in the URL and keeps the time range', async () => {
    renderAt('/services?from=now-6h&to=now')
    await userEvent.click(screen.getByRole('button', { name: 'map' }))
    expect(screen.getByText('service map')).toBeInTheDocument()
    expect(screen.getByTestId('search')).toHaveTextContent('?from=now-6h&to=now&view=map')
  })

  it("drops the map's own filters when going back to the list", async () => {
    renderAt('/services?view=map&from=now-6h&to=now&node=checkout&health=critical')
    await userEvent.click(screen.getByRole('button', { name: 'list' }))
    expect(screen.getByText('service list')).toBeInTheDocument()
    expect(screen.getByTestId('search')).toHaveTextContent('?from=now-6h&to=now')
  })
})
