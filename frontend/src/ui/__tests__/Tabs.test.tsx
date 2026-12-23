import { describe, it, expect, onTestFinished, vi } from 'vitest'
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

// jsdom lays nothing out: a phone's row from 16 to 304 px, and tabs in it 100 px wide, or 130 with a count
describe('Tabs in a row narrower than its tabs', () => {
  function layOut() {
    const rect = (left: number, right: number) => ({ left, right }) as DOMRect
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      const row = this.closest('[role=tablist]')
      if (!row || row === this) return rect(16, 304)
      let left = 16 - row.scrollLeft
      for (const tab of row.children) {
        const right = left + (/\d$/.test(tab.textContent ?? '') ? 130 : 100)
        if (tab === this) return rect(left, right)
        left = right
      }
      return rect(0, 0)
    })
    onTestFinished(() => void vi.restoreAllMocks())
  }
  const tabRow = () => screen.getByRole('tablist')

  it('opens with the whole selected tab in view', () => {
    layOut()
    renderAt('/services/checkout?tab=traces')
    // 100 + 130 + 100 is 42 past the row's 288
    expect(tabRow().scrollLeft).toBe(42)
  })

  it('brings a tab cut by either edge into view as it is selected', async () => {
    layOut()
    renderAt('/services/checkout')
    expect(tabRow().scrollLeft).toBe(0)
    screen.getByRole('tab', { name: 'Overview' }).focus()
    await userEvent.keyboard('{End}')
    expect(tabRow().scrollLeft).toBe(42)
    await userEvent.keyboard('{Home}')
    expect(tabRow().scrollLeft).toBe(0)
  })

  const page = (count?: number) => (
    <MemoryRouter initialEntries={['/?tab=settings']}>
      <Tabs tabs={[{ id: 'overview', label: 'Overview' }, { id: 'decisions', label: 'Decisions', count }, { id: 'settings', label: 'Settings' }]} label="Agent sections">
        {active => <p>panel {active}</p>}
      </Tabs>
    </MemoryRouter>
  )

  it('keeps the selected tab in view when a count arrives and moves it', () => {
    layOut()
    const { rerender } = render(page())
    expect(tabRow().scrollLeft).toBe(12)
    rerender(page(3))
    expect(tabRow().scrollLeft).toBe(42)
  })

  it('leaves the row where a person scrolled it when a count changes, until they pick a tab', async () => {
    layOut()
    const { rerender } = render(page(3))
    expect(tabRow().scrollLeft).toBe(42)
    tabRow().scrollLeft = 0
    rerender(page(4))
    expect(tabRow().scrollLeft).toBe(0)
    rerender(page(5))
    expect(tabRow().scrollLeft).toBe(0)
    screen.getByRole('tab', { name: 'Overview' }).focus()
    await userEvent.keyboard('{Home}{End}')
    expect(tabRow().scrollLeft).toBe(42)
  })
})
