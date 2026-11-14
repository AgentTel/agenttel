import { afterAll, beforeAll, describe, it, expect, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import { MemoryRouter } from 'react-router-dom'
import { DrillPanel, type DrillPanelProps } from '../DrillPanel'

// The panel's shell: the header with Earlier, Later and Close, the sections, and a footer that stays
// put; docked beside the page from 1024 px, a sheet from the bottom under it.

class TestPointerEvent extends MouseEvent {
  readonly pointerId: number
  readonly pointerType: string
  constructor(type: string, init: PointerEventInit = {}) {
    super(type, init)
    this.pointerId = init.pointerId ?? 1
    this.pointerType = init.pointerType ?? 'mouse'
  }
}
const realPointerEvent = window.PointerEvent
beforeAll(() => {
  window.PointerEvent = TestPointerEvent as unknown as typeof PointerEvent
})
afterAll(() => {
  window.PointerEvent = realPointerEvent
})

function setup(props: Partial<DrillPanelProps> = {}, { open = true }: { open?: boolean } = {}) {
  const handlers = {
    onEarlier: vi.fn(),
    onLater: vi.fn(),
    onClose: vi.fn(),
    onZoom: vi.fn(),
    onCopyLink: vi.fn(),
  }
  let setOpen: (open: boolean) => void = () => {}
  function Page(over: Partial<DrillPanelProps>) {
    const [shown, show] = useState(open)
    setOpen = show
    return (
      <>
        <div role="application" tabIndex={0} aria-label="Errors of POST /payments availability" />
        <button type="button">Somewhere else</button>
        {shown && (
          <DrillPanel
            chart="Errors"
            subject="POST /payments availability"
            when="12 Nov 14:30 – 14:45"
            docked
            returnFocus={() => document.querySelector<HTMLElement>('[role="application"]')}
            {...handlers}
            {...over}
          >
            <p>The sections</p>
          </DrillPanel>
        )}
      </>
    )
  }
  const utils = render(<Page {...props} />, { wrapper: MemoryRouter })
  // Hidden from the accessibility tree while the sheet is open, as the rest of the page is
  const chart = screen.getByRole('application', { hidden: true })
  return { ...utils, ...handlers, chart, close: () => act(() => setOpen(false)), Page }
}

describe('DrillPanel, docked', () => {
  it('names the chart, the SLO and the bucket, with Earlier, Later and Close', () => {
    setup()
    const panel = screen.getByRole('complementary', { name: 'Errors, 12 Nov 14:30 – 14:45' })
    expect(within(panel).getByText('Errors · POST /payments availability')).toBeInTheDocument()
    expect(within(panel).getByRole('heading', { level: 2, name: '12 Nov 14:30 – 14:45' })).toBeInTheDocument()
    for (const name of ['Earlier', 'Later', 'Close']) {
      expect(within(panel).getByRole('button', { name })).not.toHaveAttribute('aria-disabled')
    }
    expect(within(panel).getByText('The sections')).toBeInTheDocument()
    expect(panel).toHaveStyle({ width: '420px' })
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('opens with focus on its heading', () => {
    setup()
    expect(screen.getByRole('heading', { level: 2 })).toHaveFocus()
  })

  it('a range reads with its length, and the last bucket says it is in progress', () => {
    setup({ when: '12 Nov 15:15 – 16:00', length: '45 min', inProgress: true, onLater: undefined })
    // The length reads after the time, as "in progress" does, and isn't part of the panel's name
    const panel = screen.getByRole('complementary', { name: 'Errors, 12 Nov 15:15 – 16:00 · in progress' })
    const heading = within(panel).getByRole('heading', { name: '12 Nov 15:15 – 16:00 · 45 min · in progress' })
    expect(within(heading).getByText('· 45 min')).toHaveClass('text-[13px]', 'font-normal', 'text-text-3')
    expect(within(heading).getByText('· in progress')).toHaveClass('text-[13px]', 'font-normal', 'text-text-3')
    // Later is off on the last bucket
    expect(within(panel).getByRole('button', { name: 'Later' })).toHaveAttribute('aria-disabled', 'true')
    expect(within(panel).getByRole('button', { name: 'Earlier' })).not.toHaveAttribute('aria-disabled')
  })

  it('Earlier and Later move it, focus stays where it was, and the move is read out', async () => {
    const user = userEvent.setup()
    const { onEarlier, onLater, rerender, Page } = setup()
    const live = screen.getByRole('complementary').querySelector('[aria-live="polite"]')
    // Opening reads the heading, which has focus: nothing more to say
    expect(live).toHaveTextContent('')
    await user.click(screen.getByRole('button', { name: 'Later' }))
    await user.click(screen.getByRole('button', { name: 'Earlier' }))
    expect(onLater).toHaveBeenCalledTimes(1)
    expect(onEarlier).toHaveBeenCalledTimes(1)
    rerender(<Page when="12 Nov 14:45 – 15:00" />)
    expect(screen.getByRole('heading', { level: 2, name: '12 Nov 14:45 – 15:00' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Earlier' })).toHaveFocus()
    expect(live).toHaveTextContent('12 Nov 14:45 – 15:00')
    // Back where it opened, it still says so
    rerender(<Page when="12 Nov 14:30 – 14:45" />)
    expect(live).toHaveTextContent('12 Nov 14:30 – 14:45')
    rerender(<Page when="12 Nov 15:45 – 16:00" inProgress />)
    expect(live).toHaveTextContent('12 Nov 15:45 – 16:00 · in progress')
  })

  it('Later on to the last bucket keeps focus on Later, which is then off', async () => {
    const user = userEvent.setup()
    const { onLater, rerender, Page } = setup()
    const later = screen.getByRole('button', { name: 'Later' })
    await user.click(later)
    rerender(<Page when="12 Nov 15:45 – 16:00" inProgress onLater={undefined} />)
    expect(later).toHaveFocus()
    expect(later).toHaveAttribute('aria-disabled', 'true')
    await user.click(later)
    await user.keyboard('{Enter}')
    expect(onLater).toHaveBeenCalledTimes(1)
    expect(later).toHaveFocus()
  })

  it('the footer has Zoom page to this and Copy link, and Open in Traces once there is a list to open', async () => {
    const user = userEvent.setup()
    const { onZoom, onCopyLink, rerender, Page } = setup()
    expect(screen.queryByRole('link', { name: 'Open in Traces' })).not.toBeInTheDocument()
    await user.click(screen.getByRole('button', { name: 'Zoom page to this' }))
    await user.click(screen.getByRole('button', { name: 'Copy link' }))
    expect(onZoom).toHaveBeenCalledTimes(1)
    expect(onCopyLink).toHaveBeenCalledTimes(1)

    rerender(<Page tracesHref="/traces?service=checkout&tab=errors" />)
    expect(screen.getByRole('link', { name: 'Open in Traces' })).toHaveAttribute('href', '/traces?service=checkout&tab=errors')
  })

  it('the footer stays put while the sections scroll', () => {
    setup()
    const sections = screen.getByText('The sections').parentElement as HTMLElement
    expect(sections).toHaveClass('overflow-y-auto')
    expect(within(sections).queryByRole('button', { name: 'Zoom page to this' })).not.toBeInTheDocument()
  })

  it('Close puts focus back on the chart', async () => {
    const user = userEvent.setup()
    const { onClose, chart } = setup()
    await user.click(screen.getByRole('button', { name: 'Close' }))
    expect(onClose).toHaveBeenCalledTimes(1)
    expect(chart).toHaveFocus()
  })

  it('Esc closes it from anywhere on the page, and puts focus back on the chart', async () => {
    const user = userEvent.setup()
    const { onClose, chart } = setup()
    await user.click(screen.getByRole('button', { name: 'Somewhere else' }))
    await user.keyboard('{Escape}')
    expect(onClose).toHaveBeenCalledTimes(1)
    expect(chart).toHaveFocus()
  })

  it('leaves Esc to something nearer that took it', () => {
    const { onClose } = setup()
    const menu = screen.getByRole('button', { name: 'Somewhere else' })
    menu.addEventListener('keydown', e => e.preventDefault())
    fireEvent.keyDown(menu, { key: 'Escape' })
    expect(onClose).not.toHaveBeenCalled()
  })

  it('closed another way (Back) with focus inside, focus goes back to the chart', () => {
    const { chart, close } = setup()
    screen.getByRole('button', { name: 'Later' }).focus()
    close()
    expect(screen.queryByRole('complementary')).not.toBeInTheDocument()
    expect(chart).toHaveFocus()
  })

  it('closed another way with focus elsewhere, focus stays there', () => {
    const { close } = setup()
    const other = screen.getByRole('button', { name: 'Somewhere else' })
    other.focus()
    close()
    expect(other).toHaveFocus()
  })
})

describe('DrillPanel, a sheet under 1024 px', () => {
  it('is a dialog over the dimmed page, named as the docked panel is, with focus on its heading', async () => {
    setup({ docked: false })
    const sheet = await screen.findByRole('dialog', { name: 'Errors, 12 Nov 14:30 – 14:45' })
    expect(within(sheet).getByText('Errors · POST /payments availability')).toBeInTheDocument()
    expect(within(sheet).getByRole('heading', { level: 2, name: '12 Nov 14:30 – 14:45' })).toHaveFocus()
    for (const name of ['Earlier', 'Later', 'Close', 'Zoom page to this', 'Copy link']) {
      expect(within(sheet).getByRole('button', { name })).toBeInTheDocument()
    }
    expect(screen.queryByRole('complementary')).not.toBeInTheDocument()
  })

  it('Esc and Close close it', async () => {
    const user = userEvent.setup()
    const { onClose } = setup({ docked: false })
    await screen.findByRole('dialog')
    await user.keyboard('{Escape}')
    await user.click(screen.getByRole('button', { name: 'Close' }))
    expect(onClose).toHaveBeenCalledTimes(2)
  })

  it('puts focus back on the chart once it has gone', async () => {
    const { chart, close } = setup({ docked: false })
    await screen.findByRole('dialog')
    close()
    await waitFor(() => expect(chart).toHaveFocus())
  })

  it('a swipe down its top closes it; a short one, or a mouse drag, does not', async () => {
    const { onClose } = setup({ docked: false })
    const top = await screen.findByRole('heading', { level: 2 })
    const swipe = (to: number, pointerType = 'touch') => {
      fireEvent.pointerDown(top, { pointerId: 3, clientY: 100, pointerType })
      fireEvent.pointerUp(top, { pointerId: 3, clientY: to, pointerType })
    }
    swipe(140)
    swipe(260, 'mouse')
    expect(onClose).not.toHaveBeenCalled()
    swipe(260)
    expect(onClose).toHaveBeenCalledTimes(1)
  })
})
