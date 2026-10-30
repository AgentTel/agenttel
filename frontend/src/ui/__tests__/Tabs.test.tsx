import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { Tabs } from '../Tabs'

const TABS = [
  { id: 'overview', label: 'Overview' },
  { id: 'slos', label: 'SLOs', count: 2 },
  { id: 'traces', label: 'Traces' },
]

function Search() {
  return <output data-testid="search">{useLocation().search}</output>
}

function renderAt(url: string) {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <Tabs tabs={TABS} label="Service sections">
        {active => <p>panel {active}</p>}
      </Tabs>
      <Search />
    </MemoryRouter>,
  )
}

describe('Tabs', () => {
  it('opens the tab the URL names, and the first tab otherwise', () => {
    renderAt('/services/checkout?tab=traces')
    expect(screen.getByRole('tab', { name: 'Traces' })).toHaveAttribute('aria-selected', 'true')
    expect(screen.getByRole('tabpanel')).toHaveTextContent('panel traces')
  })

  it('falls back to the first tab for an unknown name', () => {
    renderAt('/?tab=nope')
    expect(screen.getByRole('tab', { name: 'Overview' })).toHaveAttribute('aria-selected', 'true')
  })

  it('keeps the chosen tab in the URL, and the first tab leaves it clean', async () => {
    renderAt('/?from=now-1h')
    await userEvent.click(screen.getByRole('tab', { name: /SLOs/ }))
    expect(screen.getByTestId('search')).toHaveTextContent('?from=now-1h&tab=slos')
    expect(screen.getByRole('tabpanel')).toHaveTextContent('panel slos')
    await userEvent.click(screen.getByRole('tab', { name: 'Overview' }))
    expect(screen.getByTestId('search')).toHaveTextContent('?from=now-1h')
  })

  it('opens on a default tab of the page\'s choosing, which leaves the URL clean', async () => {
    render(
      <MemoryRouter initialEntries={['/']}>
        <Tabs tabs={TABS} label="Service sections" defaultTab="slos">
          {active => <p>panel {active}</p>}
        </Tabs>
        <Search />
      </MemoryRouter>,
    )
    expect(screen.getByRole('tab', { name: /SLOs/ })).toHaveAttribute('aria-selected', 'true')
    await userEvent.click(screen.getByRole('tab', { name: 'Overview' }))
    expect(screen.getByTestId('search')).toHaveTextContent('?tab=overview')
    await userEvent.click(screen.getByRole('tab', { name: /SLOs/ }))
    expect(screen.getByTestId('search')).toHaveTextContent(/^$/)
  })

  it('moves with the arrow keys, Home and End, with one tab stop', async () => {
    renderAt('/')
    const tabs = screen.getAllByRole('tab')
    expect(tabs.map(t => t.tabIndex)).toEqual([0, -1, -1])
    tabs[0]!.focus()
    await userEvent.keyboard('{ArrowRight}')
    expect(screen.getByRole('tab', { name: /SLOs/ })).toHaveFocus()
    expect(screen.getByRole('tab', { name: /SLOs/ })).toHaveAttribute('aria-selected', 'true')
    await userEvent.keyboard('{End}')
    expect(screen.getByRole('tab', { name: 'Traces' })).toHaveFocus()
    await userEvent.keyboard('{ArrowRight}')
    expect(screen.getByRole('tab', { name: 'Overview' })).toHaveFocus()
  })

  it('links each tab to the panel', () => {
    renderAt('/')
    const panel = screen.getByRole('tabpanel')
    expect(screen.getByRole('tab', { name: 'Overview' })).toHaveAttribute('aria-controls', panel.id)
    expect(panel).toHaveAccessibleName('Overview')
  })
})
