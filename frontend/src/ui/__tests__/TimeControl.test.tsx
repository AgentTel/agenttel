import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { TimeRangeProvider } from '@/contexts/TimeRangeContext'
import { TYPING_HINT } from '@/lib/time-range'
import { TimeControl } from '../TimeControl'

function Search() {
  return <output data-testid="search">{useLocation().search}</output>
}

function renderAt(url = '/') {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <TimeRangeProvider>
        <TimeControl />
        <Search />
      </TimeRangeProvider>
    </MemoryRouter>,
  )
}

const trigger = () => screen.getByRole('button', { name: /^Time range:/ })
const search = () => screen.getByTestId('search').textContent

beforeEach(() => {
  // Only the clock: the typed dates below are read against Oct 29 2026
  vi.useFakeTimers({ toFake: ['Date'] })
  vi.setSystemTime(new Date(2026, 9, 29, 14, 23))
})

afterEach(() => {
  vi.useRealTimers()
})

describe('TimeControl', () => {
  it('names the range and whether it is live', () => {
    renderAt('/?from=now-6h&to=now')
    expect(trigger()).toHaveAccessibleName('Time range: Last 6 hours, live')
    expect(trigger()).toHaveTextContent('Last 6 hours')
  })

  it('opens with the input focused, and applies a typed range on Enter', async () => {
    renderAt('/services?tab=slos')
    await userEvent.click(trigger())
    const input = screen.getByRole('textbox', { name: 'Type a range' })
    expect(input).toHaveFocus()
    await userEvent.type(input, '3h{Enter}')
    expect(search()).toBe('?tab=slos&from=now-3h&to=now')
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(trigger()).toHaveAccessibleName('Time range: Last 3 hours, live')
  })

  it('reads dates as local days', async () => {
    renderAt()
    await userEvent.click(trigger())
    await userEvent.type(screen.getByRole('textbox', { name: 'Type a range' }), 'Oct 20 - Oct 22{Enter}')
    expect(trigger()).toHaveAccessibleName('Time range: Oct 20 – Oct 22, paused')
  })

  it("says what it reads when it can't read the input, and keeps the range", async () => {
    renderAt()
    await userEvent.click(trigger())
    const input = screen.getByRole('textbox', { name: 'Type a range' })
    await userEvent.type(input, 'banana{Enter}')
    expect(screen.getByRole('alert')).toHaveTextContent(TYPING_HINT)
    expect(input).toHaveAttribute('aria-invalid', 'true')
    expect(input).toHaveAccessibleDescription(TYPING_HINT)
    expect(search()).toBe('')

    await userEvent.clear(input)
    expect(screen.queryByRole('alert')).toBeNull()
    await userEvent.type(input, '120d{Enter}')
    expect(screen.getByRole('alert')).toHaveTextContent('A range covers at most 90 days.')
  })

  it('marks the selected preset, and a preset sets the range', async () => {
    renderAt('/?tab=slos')
    await userEvent.click(trigger())
    expect(screen.getByRole('button', { name: 'Last 1 hour' })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: 'Last 7 days' })).toHaveAttribute('aria-pressed', 'false')
    expect(screen.getAllByRole('button', { pressed: false })).toHaveLength(6)
    await userEvent.click(screen.getByRole('button', { name: 'Last 90 days' }))
    expect(search()).toBe('?tab=slos&from=now-90d&to=now')
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('pauses and resumes from the Live checkbox', async () => {
    renderAt()
    await userEvent.click(trigger())
    const live = screen.getByRole('checkbox', { name: 'Live' })
    expect(live).toBeChecked()
    await userEvent.click(live)
    expect(live).not.toBeChecked()
    expect(trigger()).toHaveAccessibleName(/, paused$/)
    expect(new URLSearchParams(search()!).get('from')).toMatch(/^2026-10-29T13:23:00/)

    await userEvent.click(live)
    expect(trigger()).toHaveAccessibleName('Time range: Last 1 hour, live')
  })

  it('closes on Escape and gives focus back to the button', async () => {
    renderAt()
    await userEvent.click(trigger())
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    await userEvent.keyboard('{Escape}')
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(trigger()).toHaveFocus()
  })
})
