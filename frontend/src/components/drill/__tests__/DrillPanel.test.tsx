import { afterAll, afterEach, beforeAll, beforeEach, describe, it, expect, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { StrictMode, useState } from 'react'
import { MemoryRouter } from 'react-router-dom'
import { toast } from 'sonner'
import { toastDone } from '@/ui/toast'
import { ThemeProvider } from '@/contexts/ThemeContext'
import { Toasts } from '@/ui/Toasts'
import { OFF_FACE } from '@/ui/Button'
import { RING_ATTRIBUTE, onMovingOn } from '@/lib/focus'
import { DrillPanel, createOwedFocus, focusBack, type DrillPanelProps } from '../DrillPanel'

// The panel's shell: the header with Earlier, Later and Close, the sections, and a footer that stays
// put; docked beside the page from 1024 px, a sheet from the bottom under it.

/**
 * The heading's ring with keyboard focus: the one the app's controls show, which the chart and most of the panel's
 * buttons have 2 px out, here with no offset, so it sits in the gap under the eyebrow (a browser checks where, in
 * e2e/slo-drill.spec.ts).
 */
const FOCUS_RING = ['focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:outline-offset-0', 'focus-visible:outline-accent']
/** Earlier's and Later's: the app's ring, 2 px out. */
const STEP_RING = ['focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:outline-offset-2', 'focus-visible:outline-accent']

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
            handedOff={{ current: false }}
            heldBack={{ current: null }}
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

  it('opens with focus on its heading, which has the ring the app gives keyboard focus', () => {
    setup()
    const heading = screen.getByRole('heading', { level: 2 })
    expect(heading).toHaveFocus()
    expect(heading).toHaveClass(...FOCUS_RING)
  })

  // Forced colours outline what has focus, and nothing else. Tailwind's focus:outline-none draws a
  // transparent outline only while the element has focus, which forced colours make visible; its unconditional
  // outline-none drew one always, with focus anywhere. On the heading, the panel itself and its sections' scroller (and
  // each section's heading, SloDrillPanel's tests), the places the app moves focus to
  it('its heading, the panel itself and its sections’ scroller have Tailwind’s focus:outline-none, never the unconditional outline-none', () => {
    setup()
    const heading = screen.getByRole('heading', { level: 2 })
    const panel = screen.getByRole('complementary')
    const scroller = screen.getByText('The sections').parentElement as HTMLElement
    for (const el of [heading, panel, scroller]) {
      expect(el).toHaveClass('focus:outline-none')
      expect(el).not.toHaveClass('outline-none')
      expect(el).not.toHaveClass('[outline:none]')
    }
    // The heading's ring after a key stays as it was
    expect(heading).toHaveClass(...FOCUS_RING)
  })

  it('a range reads with its length, and the last bucket says it is in progress', () => {
    setup({ when: '12 Nov 15:15 – 16:00', length: '45 min', inProgress: true, onLater: undefined })
    // The length reads after the time, as "in progress" does, and isn't part of the panel's name
    const panel = screen.getByRole('complementary', { name: 'Errors, 12 Nov 15:15 – 16:00 ·\u00a0in\u00a0progress' })
    const heading = within(panel).getByRole('heading', { name: '12 Nov 15:15 – 16:00 ·\u00a045 min ·\u00a0in\u00a0progress' })
    expect(within(heading).getByText('· 45 min')).toHaveClass('text-[13px]', 'font-normal', 'text-text-3')
    // The dot is kept with the length, as its number is with its unit; the space before the dot breaks
    expect(within(heading).getByText('· 45 min').textContent).toBe(' ·\u00a045 min')
    expect(within(heading).getByText('· in progress')).toHaveClass('text-[13px]', 'font-normal', 'text-text-3')
    // "· in progress" is kept together the same way, the dot with both words
    expect(within(heading).getByText('· in progress').textContent).toBe(' ·\u00a0in\u00a0progress')
    // Later is off on the last bucket
    expect(within(panel).getByRole('button', { name: 'Later' })).toHaveAttribute('aria-disabled', 'true')
    expect(within(panel).getByRole('button', { name: 'Earlier' })).not.toHaveAttribute('aria-disabled')
  })

  // Off on the last bucket, Later is still a Tab stop, and its ring is drawn whole. The fade
  // (Button's OFF_FACE) is on a face inside the button that draws its border, fill and chevron
  it('off, Later fades a face inside it that draws its border, fill and chevron, never the button with its ring; Earlier, on, is as it was', () => {
    setup({ when: '12 Nov 15:45 – 16:00', inProgress: true, onLater: undefined })
    const earlier = screen.getByRole('button', { name: 'Earlier' })
    const later = screen.getByRole('button', { name: 'Later' })
    expect(later).toHaveAttribute('aria-disabled', 'true')
    expect(later.className).not.toMatch(/opacity/)
    expect(later).toHaveClass(...STEP_RING, 'h-control', 'w-control', 'rounded-lg', 'place-items-center', 'cursor-not-allowed')
    for (const drawn of ['border', 'bg-surface']) expect(later).not.toHaveClass(drawn)
    expect(later.children).toHaveLength(1)
    const face = later.firstElementChild as HTMLElement
    expect(face.tagName).toBe('SPAN')
    expect(face).toHaveClass(...OFF_FACE.split(' '), 'h-full', 'w-full', 'place-items-center', 'border', 'border-line', 'bg-surface')
    expect(face.children[0]?.tagName.toLowerCase()).toBe('svg')
    // Off, the pointer changes nothing
    expect(`${later.className} ${face.className}`).not.toMatch(/hover:/)
    // On: as it always was, the chevron in the button
    expect(earlier.children[0]?.tagName.toLowerCase()).toBe('svg')
    expect(earlier.className).not.toMatch(/opacity/)
    expect(earlier).toHaveClass(...STEP_RING, 'h-control', 'w-control', 'rounded-lg', 'place-items-center', 'border', 'border-line', 'bg-surface', 'text-text-3', 'hover:bg-surface-2', 'hover:text-text')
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
    // A range's length as its heading gives it, the dot kept with it
    rerender(<Page when="12 Nov 15:15 – 16:00" length={'45\u00a0min'} inProgress />)
    expect(live?.textContent).toBe('12 Nov 15:15 – 16:00 ·\u00a045\u00a0min · in progress')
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

  it('Open in Traces going while it has focus leaves focus on Zoom page to this, the next control, not on the page', () => {
    const { rerender, Page } = setup({ tracesHref: '/traces?service=checkout&tab=errors' })
    screen.getByRole('link', { name: 'Open in Traces' }).focus()
    rerender(<Page tracesHref={null} />)
    expect(screen.queryByRole('link', { name: 'Open in Traces' })).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Zoom page to this' })).toHaveFocus()
    // Going with focus somewhere else, focus stays there
    rerender(<Page tracesHref="/traces?service=checkout&tab=errors" />)
    const other = screen.getByRole('button', { name: 'Somewhere else' })
    other.focus()
    rerender(<Page tracesHref={null} />)
    expect(other).toHaveFocus()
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

  it('Esc with focus in it closes it, and puts focus back on the chart', async () => {
    const user = userEvent.setup()
    const { onClose, chart } = setup()
    act(() => screen.getByRole('button', { name: 'Later' }).focus())
    await user.keyboard('{Escape}')
    expect(onClose).toHaveBeenCalledTimes(1)
    expect(onClose).toHaveBeenLastCalledWith('escape', true)
    expect(chart).toHaveFocus()
  })

  // The panel takes focus from a click on its plain text, so Escape then counts as from the panel:
  // focus goes to the chart with the ring forced, as for a key's close. A click in its sections puts focus on their
  // scroller, in the panel, so the keys that scroll move the sections, not the page behind the panel. Neither is ever a
  // Tab stop or draws the ring; a click on a control in it still focuses that control
  it('a click on its sections’ plain text puts focus on their scroller, in the panel, and Escape then sends focus to the chart with the ring', async () => {
    const user = userEvent.setup()
    const { onClose, chart } = setup()
    const panel = screen.getByRole('complementary')
    const scroller = screen.getByText('The sections').parentElement as HTMLElement
    expect(scroller).toHaveClass('overflow-y-auto')
    await user.click(screen.getByText('The sections'))
    // Not the panel itself, which doesn't scroll: the keys would scroll the page behind it
    expect(scroller).toHaveFocus()
    expect(panel.contains(scroller)).toBe(true)
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    await user.keyboard('{Escape}')
    expect(onClose).toHaveBeenLastCalledWith('escape', true)
    expect(chart).toHaveFocus()
    expect(focus.mock.contexts).toEqual([chart])
    expect(focus).toHaveBeenLastCalledWith({ focusVisible: true })
    focus.mockRestore()
  })

  it('a click on its eyebrow puts focus on the panel too; a press on a control in it focuses that control', async () => {
    const user = userEvent.setup()
    setup()
    const panel = screen.getByRole('complementary')
    await user.click(screen.getByText('Errors · POST /payments availability'))
    expect(panel).toHaveFocus()
    for (const name of ['Earlier', 'Later', 'Zoom page to this', 'Copy link', 'Close']) {
      act(() => panel.focus())
      const control = within(panel).getByRole('button', { name })
      // Close closes it: the rest only need focus
      if (name === 'Close') {
        await user.pointer({ keys: '[MouseLeft>]', target: control })
        expect(control).toHaveFocus()
        await user.pointer({ keys: '[/MouseLeft]', target: control })
      } else {
        await user.click(control)
        expect(control).toHaveFocus()
      }
    }
  })

  it('is never a Tab stop, forward or back, and has no ring of its own, its sections’ scroller neither', async () => {
    const user = userEvent.setup()
    setup()
    const panel = screen.getByRole('complementary')
    const scroller = screen.getByText('The sections').parentElement as HTMLElement
    for (const el of [panel, scroller]) {
      expect(el).toHaveAttribute('tabindex', '-1')
      // Never the ring: no class draws one, whatever focus-visible says. Tailwind's focus:outline-none, a transparent
      // outline while it has focus, which forced colours draw: the app puts focus back here (the toasts' Escape, below),
      // so those readers see where focus landed, and nothing while it hasn't
      expect(el).toHaveClass('focus:outline-none')
      expect(el.className).not.toMatch(/focus-visible:outline/)
    }
    const seen = new Set<Element | null>()
    for (let i = 0; i < 12; i++) {
      await user.tab()
      seen.add(document.activeElement)
    }
    for (let i = 0; i < 12; i++) {
      await user.tab({ shift: true })
      seen.add(document.activeElement)
    }
    expect(seen.has(panel)).toBe(false)
    expect(seen.has(scroller)).toBe(false)
    // The walk went through the panel's controls, both ways
    expect(seen.has(within(panel).getByRole('button', { name: 'Close' }))).toBe(true)
    expect(seen.has(within(panel).getByRole('button', { name: 'Copy link' }))).toBe(true)
  })

  // A close moves focus only when focus was in a panel that closed. Escape from elsewhere on the page
  // closes the docked panel and leaves focus where it is, its ring as it was, with no scroll: no focus() at all
  it.each([
    ['another control', () => screen.getByRole('button', { name: 'Somewhere else' }) as HTMLElement | null],
    ['the chart itself', () => screen.getByRole('application') as HTMLElement | null],
    ['nothing, the page itself', () => null],
  ])('Esc with focus on %s, outside it, closes it and moves no focus', async (_, where) => {
    const user = userEvent.setup()
    const { onClose } = setup()
    const target = where()
    act(() => (target ? target.focus() : (document.activeElement as HTMLElement | null)?.blur()))
    const focused = document.activeElement
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    await user.keyboard('{Escape}')
    expect(onClose).toHaveBeenCalledTimes(1)
    expect(onClose).toHaveBeenLastCalledWith('escape', false)
    expect(document.activeElement).toBe(focused)
    expect(focus).not.toHaveBeenCalled()
    focus.mockRestore()
  })

  it('says how it was closed: Esc, or a click on Close', async () => {
    const user = userEvent.setup()
    const { onClose } = setup()
    await user.keyboard('{Escape}')
    expect(onClose).toHaveBeenLastCalledWith('escape', true)
    await user.click(screen.getByRole('button', { name: 'Close' }))
    expect(onClose).toHaveBeenLastCalledWith('pointer', true)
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

  it('drawn again after the page held it back is not an open: it takes focus back only if it had it as it went, and nothing has it now; in strict mode too, as in development', () => {
    // The page's record, kept across the panel's comings and goings while the URL has it
    const heldBack = { current: null as boolean | null }
    const handedOff = { current: false }
    // Held back with its chart's figures on their way, so the chart is its placeholder: nothing to go back to
    let chartDrawn = true
    function Page({ shown }: { shown: boolean }) {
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
              returnFocus={() => (chartDrawn ? document.querySelector<HTMLElement>('[role="application"]') : null)}
              handedOff={handedOff}
              heldBack={heldBack}
              onClose={vi.fn()}
              onZoom={vi.fn()}
              onCopyLink={vi.fn()}
            />
          )}
        </>
      )
    }
    const page = (shown: boolean) => (
      <StrictMode>
        <MemoryRouter>
          <Page shown={shown} />
        </MemoryRouter>
      </StrictMode>
    )
    const heading = () => screen.getByRole('heading', { level: 2 })
    const other = () => screen.getByRole('button', { name: 'Somewhere else' })
    const { rerender } = render(page(true))
    // An open
    expect(heading()).toHaveFocus()
    // Held back with focus elsewhere (the top bar's range control): drawn again, it leaves focus there
    chartDrawn = false
    act(() => other().focus())
    rerender(page(false))
    expect(heldBack.current).toBe(false)
    rerender(page(true))
    expect(other()).toHaveFocus()
    // Held back with focus in it, which falls to the page: drawn again, it takes focus back
    act(() => heading().focus())
    rerender(page(false))
    expect(heldBack.current).toBe(true)
    expect(document.activeElement).toBe(document.body)
    rerender(page(true))
    expect(heading()).toHaveFocus()
    // Held back with focus in it, then put somewhere else before it's drawn again: it leaves focus there
    rerender(page(false))
    act(() => other().focus())
    rerender(page(true))
    expect(other()).toHaveFocus()
    // Closed, the page's record goes: opened again, focus goes to its heading
    rerender(page(false))
    heldBack.current = null
    rerender(page(true))
    expect(heading()).toHaveFocus()
  })
})

describe('DrillPanel, a sheet under 1024 px', () => {
  it('is a dialog over the dimmed page, named as the docked panel is, with focus on its heading', async () => {
    setup({ docked: false })
    const sheet = await screen.findByRole('dialog', { name: 'Errors, 12 Nov 14:30 – 14:45' })
    expect(within(sheet).getByText('Errors · POST /payments availability')).toBeInTheDocument()
    expect(within(sheet).getByRole('heading', { level: 2, name: '12 Nov 14:30 – 14:45' })).toHaveFocus()
    expect(within(sheet).getByRole('heading', { level: 2 })).toHaveClass(...FOCUS_RING)
    for (const name of ['Earlier', 'Later', 'Close', 'Zoom page to this', 'Copy link']) {
      expect(within(sheet).getByRole('button', { name })).toBeInTheDocument()
    }
    expect(screen.queryByRole('complementary')).not.toBeInTheDocument()
  })

  it('Esc and Close close it, saying how', async () => {
    const user = userEvent.setup()
    const { onClose } = setup({ docked: false })
    await screen.findByRole('dialog')
    await user.keyboard('{Escape}')
    expect(onClose).toHaveBeenLastCalledWith('escape', true)
    await user.click(screen.getByRole('button', { name: 'Close' }))
    expect(onClose).toHaveBeenLastCalledWith('pointer', true)
    expect(onClose).toHaveBeenCalledTimes(2)
  })

  it('puts focus back on the chart once it has gone', async () => {
    const { chart, close } = setup({ docked: false })
    await screen.findByRole('dialog')
    close()
    await waitFor(() => expect(chart).toHaveFocus())
  })

  it('Open in Traces going while it has focus leaves focus on Zoom page to this, not on the sheet', async () => {
    const { rerender, Page } = setup({ docked: false, tracesHref: '/traces?service=checkout&tab=errors' })
    const sheet = await screen.findByRole('dialog')
    within(sheet).getByRole('link', { name: 'Open in Traces' }).focus()
    rerender(<Page docked={false} tracesHref={null} />)
    // The dialog's own trap, which takes focus left on the page, has had its turn
    await act(async () => {})
    expect(within(sheet).getByRole('button', { name: 'Zoom page to this' })).toHaveFocus()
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

// The sections' scroller is a Tab stop only while it scrolls with nothing in it a person can Tab to
// (long agents' and What changed rows, no request links), the rule Chromium and Firefox apply themselves, made explicit
// so WebKit gets it too, docked and as a sheet: tabIndex 0, a group named by the panel's heading, the design system's
// ring after a key. Never while it doesn't scroll or holds a control; then tabIndex -1, docked and as a sheet alike (a
// click's target), since Firefox makes a scroller with no tabindex a Tab stop of its own whatever it holds. Read again as
// its content or its size changes. jsdom lays nothing out: the scroller's heights are given, and its ResizeObserver's
// calls made, by the test
describe('DrillPanel, the sections’ scroller as a Tab stop', () => {
  const sizes = { tall: 0, box: 0 }
  const isScroller = (el: Element) => el.classList.contains('overflow-y-auto')
  /** ResizeObservers, called by the test as a browser would once a size has changed: each that observes anything. */
  const observers = new Set<TestResizeObserver>()
  class TestResizeObserver {
    readonly targets = new Set<Element>()
    constructor(readonly cb: () => void) {
      observers.add(this)
    }
    observe(el: Element) {
      this.targets.add(el)
    }
    unobserve(el: Element) {
      this.targets.delete(el)
    }
    disconnect() {
      this.targets.clear()
    }
  }
  const resized = () => act(() => [...observers].filter(o => o.targets.size > 0).forEach(o => o.cb()))
  beforeEach(() => {
    sizes.tall = 0
    sizes.box = 0
    observers.clear()
    vi.stubGlobal('ResizeObserver', TestResizeObserver)
    vi.spyOn(Element.prototype, 'scrollHeight', 'get').mockImplementation(function (this: Element) {
      return isScroller(this) ? sizes.tall : 0
    })
    vi.spyOn(Element.prototype, 'clientHeight', 'get').mockImplementation(function (this: Element) {
      return isScroller(this) ? sizes.box : 0
    })
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  type Holds = 'rows' | 'a link' | 'an inert link' | 'a button' | 'a disabled button'
  /** The panel, docked or a sheet, its sections holding long rows (each with its section's heading) and maybe more. */
  function Panel({ docked, holds }: { docked: boolean; holds: Holds }) {
    return (
      <>
        <div role="application" tabIndex={0} aria-label="Errors of POST /payments availability" />
        <DrillPanel
          chart="Errors"
          subject="POST /payments availability"
          when="12 Nov 14:30 – 14:45"
          docked={docked}
          returnFocus={() => document.querySelector<HTMLElement>('[role="application"]')}
          handedOff={{ current: false }}
          heldBack={{ current: null }}
          onClose={vi.fn()}
          onZoom={vi.fn()}
          onCopyLink={vi.fn()}
        >
          <section>
            {/* A section's heading takes focus from a script only: not a Tab stop */}
            <h3 tabIndex={-1}>What the agents did</h3>
            <p>admin · Added a correction window: a long reason, row after row</p>
            {holds === 'a link' && <a href="/traces">A request</a>}
            {holds === 'an inert link' && (
              <div ref={el => el?.setAttribute('inert', '')}>
                <a href="/traces">A request</a>
              </div>
            )}
            {holds === 'a button' && <button type="button">Show more</button>}
            {holds === 'a disabled button' && (
              <button type="button" disabled>
                Show more
              </button>
            )}
          </section>
        </DrillPanel>
      </>
    )
  }
  const scrollerOf = () => document.querySelector<HTMLElement>('.overflow-y-auto') as HTMLElement
  const RING = ['focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:outline-offset-[-2px]', 'focus-visible:outline-accent']
  const forms = [
    ['docked', true],
    ['a sheet', false],
  ] as [string, boolean][]
  async function draw(docked: boolean, holds: Holds) {
    const utils = render(<Panel docked={docked} holds={holds} />, { wrapper: MemoryRouter })
    if (!docked) await screen.findByRole('dialog')
    return utils
  }
  /** Not a Tab stop: a click's target (tabIndex -1), docked and as a sheet alike; no role, no name, no ring. */
  function expectNoStop(scroller: HTMLElement) {
    expect(scroller).toHaveAttribute('tabindex', '-1')
    expect(scroller).not.toHaveAttribute('role')
    expect(scroller).not.toHaveAttribute('aria-labelledby')
    expect(scroller.className).not.toMatch(/focus-visible:outline/)
  }

  it.each(forms)('%s, scrolling with nothing in it to Tab to: a Tab stop, a group named by the panel’s heading, with the design system’s ring', async (_, docked) => {
    sizes.tall = 1601
    sizes.box = 741
    await draw(docked, 'rows')
    const scroller = scrollerOf()
    expect(scroller).toHaveAttribute('tabindex', '0')
    expect(scroller).toHaveAttribute('role', 'group')
    const heading = screen.getByRole('heading', { level: 2 })
    expect(scroller).toHaveAttribute('aria-labelledby', heading.id)
    expect(heading.id).not.toBe('')
    // Named by the heading, with no words of its own
    expect(screen.getByRole('group', { name: '12 Nov 14:30 – 14:45' })).toBe(scroller)
    expect(scroller).toHaveClass(...RING, 'focus:outline-none')
    // The Tab walk reaches it, from the panel's heading where it opened, forward and back
    const user = userEvent.setup()
    const seen = new Set<Element | null>()
    for (let i = 0; i < 8; i++) {
      await user.tab()
      seen.add(document.activeElement)
    }
    expect(seen.has(scroller)).toBe(true)
    act(() => screen.getByRole('button', { name: 'Zoom page to this' }).focus())
    await user.tab({ shift: true })
    expect(scroller).toHaveFocus()
    // The section's heading inside stays out of the Tab order
    expect(seen.has(screen.getByRole('heading', { level: 3 }))).toBe(false)
  })

  it.each(forms.flatMap(([form, docked]) => (['a link', 'a button'] as Holds[]).map(holds => [form, holds, docked] as const)))(
    '%s, scrolling with %s in it: not a Tab stop, the control is the way in',
    async (_, holds, docked) => {
      sizes.tall = 1601
      sizes.box = 741
      await draw(docked, holds)
      expectNoStop(scrollerOf())
      const user = userEvent.setup()
      const seen = new Set<Element | null>()
      for (let i = 0; i < 8; i++) {
        await user.tab()
        seen.add(document.activeElement)
      }
      expect(seen.has(scrollerOf())).toBe(false)
    },
  )

  it.each(forms)('%s, scrolling with only a disabled control in it: a Tab stop, as nothing in it takes one', async (_, docked) => {
    sizes.tall = 1601
    sizes.box = 741
    await draw(docked, 'a disabled button')
    expect(scrollerOf()).toHaveAttribute('tabindex', '0')
  })

  it.each(forms)('%s, scrolling with only a link in an inert part of it: a Tab stop, as nobody can Tab to that link', async (_, docked) => {
    sizes.tall = 1601
    sizes.box = 741
    await draw(docked, 'an inert link')
    expect(screen.getByText('A request').closest('[inert]')).not.toBeNull()
    expect(scrollerOf()).toHaveAttribute('tabindex', '0')
  })

  it.each(forms)('%s, with focus on it as a link comes in: still a Tab stop with its name and ring, until focus leaves it', async (_, docked) => {
    sizes.tall = 1601
    sizes.box = 741
    const { rerender } = await draw(docked, 'rows')
    const scroller = scrollerOf()
    act(() => scroller.focus())
    // Its size read again as well as its content: the link in, and it no longer scrolls
    rerender(<Panel docked={docked} holds="a link" />)
    await act(async () => {})
    sizes.box = 1700
    resized()
    expect(scroller).toHaveFocus()
    expect(scroller).toHaveAttribute('tabindex', '0')
    expect(scroller).toHaveAttribute('role', 'group')
    expect(scroller).toHaveAccessibleName('12 Nov 14:30 – 14:45')
    expect(scroller).toHaveClass(...RING)
    act(() => screen.getByRole('button', { name: 'Zoom page to this' }).focus())
    expectNoStop(scroller)
  })

  it.each(forms)('%s, not scrolling: not a Tab stop', async (_, docked) => {
    sizes.tall = 741
    sizes.box = 741
    await draw(docked, 'rows')
    expectNoStop(scrollerOf())
  })

  it.each(forms)('%s: read again as its content or its size changes, not only as it’s drawn', async (_, docked) => {
    sizes.tall = 1601
    sizes.box = 741
    const { rerender } = await draw(docked, 'rows')
    const scroller = scrollerOf()
    expect(scroller).toHaveAttribute('tabindex', '0')
    // A link comes in with the requests' read: not a Tab stop
    rerender(<Panel docked={docked} holds="a link" />)
    await waitFor(() => expectNoStop(scroller))
    // It goes again: a Tab stop
    rerender(<Panel docked={docked} holds="rows" />)
    await waitFor(() => expect(scroller).toHaveAttribute('tabindex', '0'))
    // The window grows, so it no longer scrolls
    sizes.box = 1700
    resized()
    expectNoStop(scroller)
    // Its rows grow taller than its box again
    sizes.tall = 1800
    resized()
    expect(scroller).toHaveAttribute('tabindex', '0')
    expect(scroller).toHaveAttribute('role', 'group')
  })

  // Firefox makes a scroller with no tabindex a Tab stop of its own, whatever it holds: the sheet's, its sections loaded
  // with request links, was a stop with no name before the first of them. tabIndex -1 there too, as docked, so no engine
  // makes it one; a click on its plain text then puts focus on it, in the dialog, and the keys that scroll move the
  // sections. Forced colours outline it while it has focus (focus:outline-none), and it has no ring
  it('a sheet, scrolling with a link in it: tabIndex -1, as docked, so no engine makes it a Tab stop of its own; a click on its plain text puts focus on it, in the dialog', async () => {
    sizes.tall = 1601
    sizes.box = 741
    await draw(false, 'a link')
    const scroller = scrollerOf()
    expect(scroller).toHaveAttribute('tabindex', '-1')
    expect(scroller).toHaveClass('focus:outline-none')
    expect(scroller.className).not.toMatch(/focus-visible:outline/)
    const user = userEvent.setup()
    await user.click(screen.getByText(/a long reason/))
    expect(scroller).toHaveFocus()
    expect(screen.getByRole('dialog').contains(scroller)).toBe(true)
  })

  it('docked, focus on it as a Tab stop, then Escape: focus back on the chart with the ring, as from anywhere in the panel', async () => {
    sizes.tall = 1601
    sizes.box = 741
    const user = userEvent.setup()
    await draw(true, 'rows')
    const scroller = scrollerOf()
    act(() => scroller.focus())
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    await user.keyboard('{Escape}')
    const chart = screen.getByRole('application')
    expect(chart).toHaveFocus()
    expect(focus.mock.contexts).toEqual([chart])
    expect(focus).toHaveBeenLastCalledWith({ focusVisible: true })
  })
})

describe('DrillPanel, focus back on the chart as the close came', () => {
  // The ring with focus on the chart after a key's close (Escape, Enter or Space on the X),
  // none after a pointer's (a click or a tap on the X), in every engine: focus()'s focusVisible, from the close itself.
  // The page goes with the panel as it closes, as the SLO page has it, so the sheet gives focus back once it has gone
  // A sheet a test before left drawn gives focus back a moment after it's taken away, to whichever chart is there then
  beforeEach(() => act(() => new Promise(resolve => setTimeout(resolve, 0))))
  function closing(docked: boolean) {
    const said: string[] = []
    function Page() {
      const [shown, setShown] = useState(true)
      return (
        <>
          <div role="application" tabIndex={0} aria-label="Errors of POST /payments availability" />
          {shown && (
            <DrillPanel
              chart="Errors"
              subject="POST /payments availability"
              when="12 Nov 14:30 – 14:45"
              docked={docked}
              returnFocus={() => document.querySelector<HTMLElement>('[role="application"]')}
              handedOff={{ current: false }}
              heldBack={{ current: null }}
              onClose={by => {
                said.push(by)
                setShown(false)
              }}
              onZoom={vi.fn()}
              onCopyLink={vi.fn()}
            />
          )}
        </>
      )
    }
    render(<Page />, { wrapper: MemoryRouter })
    const chart = screen.getByRole('application', { hidden: true })
    const focus = vi.spyOn(chart, 'focus')
    return { said, chart, focus }
  }
  const closeButton = () => screen.getByRole('button', { name: 'Close' })
  type User = ReturnType<typeof userEvent.setup>
  const ways: [string, (user: User) => Promise<void> | void, string, boolean][] = [
    ['Escape', user => user.keyboard('{Escape}'), 'escape', true],
    [
      'Enter on the X',
      async user => {
        act(() => closeButton().focus())
        await user.keyboard('{Enter}')
      },
      'key',
      true,
    ],
    [
      'Space on the X',
      async user => {
        act(() => closeButton().focus())
        await user.keyboard(' ')
      },
      'key',
      true,
    ],
    ['a mouse click on the X', user => user.click(closeButton()), 'pointer', false],
    // A tap's click counts it and names its pointer, as a touch screen's does
    ['a tap on the X', () => void fireEvent(closeButton(), new TestPointerEvent('click', { bubbles: true, cancelable: true, detail: 1, pointerType: 'touch' })), 'pointer', false],
    // A click that names its pointer is a pointer's, whatever its count says
    ...(['mouse', 'touch', 'pen'] as const).map(
      pointerType =>
        [
          `a click on the X naming its pointer (${pointerType}), its count 0`,
          () => void fireEvent(closeButton(), new TestPointerEvent('click', { bubbles: true, cancelable: true, detail: 0, pointerType })),
          'pointer',
          false,
        ] as [string, () => void, string, boolean],
    ),
  ]

  it.each(ways.flatMap(([how, close, by, ring]) => [true, false].map(docked => [how, docked ? 'docked' : 'a sheet', docked, close, by, ring] as const)))(
    '%s (%s): focus on the chart, its ring as the close came',
    async (_, __, docked, close, by, ring) => {
      const user = userEvent.setup()
      const { said, chart, focus } = closing(docked)
      if (!docked) await screen.findByRole('dialog')
      await close(user)
      expect(said).toEqual([by])
      await waitFor(() => expect(chart).toHaveFocus())
      expect(focus).toHaveBeenCalledTimes(1)
      expect(focus).toHaveBeenLastCalledWith({ focusVisible: ring })
    },
  )

  // jsdom's focus() reads no focusVisible, as an engine that doesn't know it: there the ring a key's close asks for is
  // takesFocus's attribute, which the chart's own ring rules match too, the way the chat gives focus back to the chart
  it.each(ways.flatMap(([how, close, by, ring]) => [true, false].map(docked => [how, docked ? 'docked' : 'a sheet', docked, close, by, ring] as const)))(
    '%s (%s), in an engine that reads no focusVisible: the chart carries the ring’s attribute as the close came',
    async (_, __, docked, close, by, ring) => {
      const user = userEvent.setup()
      const { said, chart } = closing(docked)
      if (!docked) await screen.findByRole('dialog')
      expect(chart).not.toHaveAttribute(RING_ATTRIBUTE)
      await close(user)
      expect(said).toEqual([by])
      await waitFor(() => expect(chart).toHaveFocus())
      expect(chart.hasAttribute(RING_ATTRIBUTE)).toBe(ring)
    },
  )

  // The dialog closes itself for a pointer down on the page dimmed behind it: a pointer's close, so no ring
  it('a mouse press on the page dimmed behind the sheet: a pointer’s close, no ring', async () => {
    const { said, chart, focus } = closing(false)
    await screen.findByRole('dialog')
    // The dialog listens for a press outside it from the frame after it opens
    await act(() => new Promise(resolve => setTimeout(resolve, 20)))
    const dimmed = document.querySelector('.bg-scrim') as HTMLElement
    expect(dimmed).not.toBeNull()
    fireEvent.pointerDown(dimmed, { pointerType: 'mouse', button: 0 })
    expect(said).toEqual(['pointer'])
    await waitFor(() => expect(chart).toHaveFocus())
    expect(focus).toHaveBeenCalledTimes(1)
    expect(focus).toHaveBeenLastCalledWith({ focusVisible: false })
  })

  it('a swipe down the sheet: a pointer’s close, no ring', async () => {
    const { said, chart, focus } = closing(false)
    const top = await screen.findByRole('heading', { level: 2 })
    fireEvent.pointerDown(top, { pointerId: 3, clientY: 100, pointerType: 'touch' })
    fireEvent.pointerUp(top, { pointerId: 3, clientY: 260, pointerType: 'touch' })
    expect(said).toEqual(['pointer'])
    await waitFor(() => expect(chart).toHaveFocus())
    expect(focus).toHaveBeenLastCalledWith({ focusVisible: false })
  })

  it.each([
    ['docked', true],
    ['a sheet', false],
  ])('closed another way (Back), with focus inside (%s): back on the chart as the browser decides, no ring said either way', async (_, docked) => {
    const { chart, close } = setup({ docked })
    if (!docked) await screen.findByRole('dialog')
    const focus = vi.spyOn(chart, 'focus')
    act(() => screen.getByRole('button', { name: 'Later', hidden: true }).focus())
    close()
    await waitFor(() => expect(chart).toHaveFocus())
    expect(focus).toHaveBeenCalledTimes(1)
    expect(focus.mock.lastCall).toEqual([])
  })
})

// A panel a link opened gave focus to its chart instead of its heading, in a dark set shot at 1440 px with full-page
// screenshots. Chromium, taking one, gives the page a window 1 px wide for a moment: the
// docked panel became a sheet and docked again. The race: the panel changing form as the window crosses where it docks
// (that, or a window widened or narrowed), the dialog gave focus back to the chart a moment after it had gone, after the
// docked panel had put it on its heading; the docked panel going sent it to the chart too. Changing form isn't a close:
// focus stays in the panel, on the new form's heading, and the chart is told nothing
describe('DrillPanel, changing form as the window crosses where it docks', () => {
  /** Settles the dialog's own moves, which come a moment after it opens or goes. */
  const moment = () => act(() => new Promise(resolve => setTimeout(resolve, 30)))

  it('a sheet with focus on its heading becomes the docked panel: focus on the docked panel’s heading, the chart told nothing', async () => {
    const { chart, rerender, Page } = setup({ docked: false })
    await screen.findByRole('dialog')
    await moment()
    expect(screen.getByRole('heading', { level: 2 })).toHaveFocus()
    const focus = vi.spyOn(chart, 'focus')
    rerender(<Page docked />)
    await moment()
    const panel = screen.getByRole('complementary', { name: 'Errors, 12 Nov 14:30 – 14:45' })
    expect(within(panel).getByRole('heading', { level: 2 })).toHaveFocus()
    expect(focus).not.toHaveBeenCalled()
  })

  it('the docked panel with focus in it becomes a sheet: focus on the sheet’s heading, the chart told nothing on the way', async () => {
    const { chart, rerender, Page } = setup()
    const later = screen.getByRole('button', { name: 'Later' })
    act(() => later.focus())
    const focus = vi.spyOn(chart, 'focus')
    rerender(<Page docked={false} />)
    const dialog = await screen.findByRole('dialog')
    await moment()
    expect(within(dialog).getByRole('heading', { level: 2 })).toHaveFocus()
    expect(focus).not.toHaveBeenCalled()
  })

  it('docked, a sheet for a moment, then docked again, as a full-page screenshot in Chromium makes it: focus back on the docked panel’s heading, the chart told nothing', async () => {
    const { chart, rerender, Page } = setup()
    const docked = () => screen.getByRole('complementary', { name: 'Errors, 12 Nov 14:30 – 14:45' })
    await waitFor(() => expect(within(docked()).getByRole('heading', { level: 2 })).toHaveFocus())
    const focus = vi.spyOn(chart, 'focus')
    rerender(<Page docked={false} />)
    await screen.findByRole('dialog')
    rerender(<Page docked />)
    await moment()
    await moment()
    expect(within(docked()).getByRole('heading', { level: 2 })).toHaveFocus()
    expect(focus).not.toHaveBeenCalled()
  })

  it('what stays: the sheet closed another way (Back), with focus inside, gives focus back to the chart a moment after', async () => {
    const { chart, close } = setup({ docked: false })
    await screen.findByRole('dialog')
    await moment()
    close()
    await waitFor(() => expect(chart).toHaveFocus())
  })
})

describe('DrillPanel and the toasts', () => {
  // "Link copied" comes up at the window's bottom right, where the panel's footer is: under the pointer that just
  // clicked Copy link, pausing there while hovered and over the footer's buttons. The panel keeps it clear.
  const toaster = async () => {
    act(() => {
      toastDone('Link copied')
    })
    return waitFor(() => {
      const found = document.querySelector<HTMLElement>('[data-sonner-toaster]')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
  }
  // In the app's light or dark, as App has them
  const renderToasts = () =>
    render(
      <ThemeProvider>
        <Toasts />
      </ThemeProvider>,
    )
  const offset = (el: HTMLElement, side: string) => el.style.getPropertyValue(`--offset-${side}`)
  const phoneOffset = (el: HTMLElement, side: string) => el.style.getPropertyValue(`--mobile-offset-${side}`)

  afterEach(() => {
    act(() => {
      toast.dismiss()
    })
    vi.restoreAllMocks()
  })

  // A target the app moves focus to keeps the forced-colours outline. The docked panel and its
  // sections' scroller are such targets: focus a click put there goes into the toasts (Alt+T, sonner's hotkey), and
  // Escape gives it back with a script's focus(). Hence Tailwind's focus:outline-none on both (above)
  it.each([
    ['the panel itself, after a click on its eyebrow', () => screen.getByRole('complementary')],
    ['its sections’ scroller, after a click in them', () => screen.getByText('The sections').parentElement as HTMLElement],
  ])('Escape in the toasts gives focus back to %s: a focus the app moves there', async (_, target) => {
    const user = userEvent.setup()
    renderToasts()
    setup()
    const el = await toaster()
    const into = target()
    act(() => into.focus())
    expect(into).toHaveFocus()
    // Focus into the toasts, from there
    const toastEl = el.querySelector<HTMLElement>('[data-sonner-toast]') as HTMLElement
    act(() => toastEl.focus())
    expect(toastEl).toHaveFocus()
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    await user.keyboard('{Escape}')
    expect(into).toHaveFocus()
    expect(focus.mock.contexts).toContain(into)
    // The panel stays: the toasts took the key
    expect(screen.getByRole('complementary')).toBeInTheDocument()
  })

  it('keep their place with no panel open', async () => {
    renderToasts()
    const el = await toaster()
    expect([offset(el, 'right'), offset(el, 'bottom'), phoneOffset(el, 'bottom')]).toEqual(['24px', '24px', '16px'])
  })

  it('sit beside a docked panel, in the page’s corner, and go back once it closes', async () => {
    renderToasts()
    const { close } = setup()
    const el = await toaster()
    // 420 px of panel and the toasts' own 24 px
    expect([offset(el, 'right'), offset(el, 'bottom')]).toEqual(['444px', '24px'])
    close()
    expect(offset(el, 'right')).toBe('24px')
  })

  // App draws the toasts before any page; a page drawn first adds its Esc listener before sonner's
  it.each(['the toasts', 'the panel'])(
    'Esc with focus in the toasts is theirs: the panel stays open, and the next Esc closes it, focus on the chart (%s drawn first)',
    async first => {
      const user = userEvent.setup()
      if (first === 'the toasts') renderToasts()
      const { onClose, chart } = setup()
      if (first === 'the panel') renderToasts()
      const copy = screen.getByRole('button', { name: 'Copy link' })
      await user.click(copy)
      const list = await toaster()
      // sonner's Alt+T puts focus on the toasts
      await user.keyboard('{Alt>}t{/Alt}')
      expect(list).toHaveFocus()
      await user.keyboard('{Escape}')
      expect(onClose).not.toHaveBeenCalled()
      expect(copy).toHaveFocus()
      await user.keyboard('{Escape}')
      expect(onClose).toHaveBeenCalledTimes(1)
      expect(chart).toHaveFocus()
    },
  )

  it('sit above a sheet’s footer, which spans the window, its height and the safe area under it', async () => {
    // The sheet ends at the window's bottom, 844 px down; its footer starts 57 px above that
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
      if (this.matches('[role="dialog"]')) return DOMRect.fromRect({ x: 0, y: 84, width: 390, height: 760 })
      if (this.lastElementChild?.textContent === 'Copy link') return DOMRect.fromRect({ x: 0, y: 787, width: 390, height: 57 })
      return DOMRect.fromRect({ x: 0, y: 0, width: 0, height: 0 })
    })
    renderToasts()
    setup({ docked: false })
    await screen.findByRole('dialog')
    const el = await toaster()
    await waitFor(() => expect(offset(el, 'bottom')).toBe('81px'))
    expect([offset(el, 'right'), phoneOffset(el, 'bottom')]).toEqual(['24px', '73px'])
  })
})

// What a close owes is let go on any input from the person after it, and from
// then until the page has drawn past where the close was made, the chart's card is told the person moved on, so the
// close's focus on the chart isn't handed to its placeholder: a move that would have waited. Paid or dropped by the page,
// or owed anew, there's nothing the person moved on from
describe('createOwedFocus, the person moving on', () => {
  const inputs: [string, () => void][] = [
    ['a pointer pressed', () => fireEvent.pointerDown(document.body, { pointerType: 'mouse', button: 0 })],
    ['the wheel', () => fireEvent.wheel(document.body, { deltaY: 120 })],
    ['a touch', () => fireEvent.touchStart(document.body)],
    ['another key', () => fireEvent.keyDown(document.body, { key: 'Shift', code: 'ShiftLeft' })],
    [
      'an Escape something else takes',
      () => {
        const taken = (e: KeyboardEvent) => e.preventDefault()
        document.addEventListener('keydown', taken)
        try {
          fireEvent.keyDown(document.body, { key: 'Escape', code: 'Escape' })
        } finally {
          document.removeEventListener('keydown', taken)
        }
      },
    ],
  ]
  it.each(inputs)('%s after a close: let go, and moved on until the page has drawn another location', async (_, input) => {
    const owed = createOwedFocus<string>()
    expect(owed.movedOn()).toBe(false)
    owed.owe('before', 'key')
    expect(owed.movedOn()).toBe(false)
    input()
    await waitFor(() => expect(owed.owed()).toBeNull())
    expect(owed.movedOn()).toBe(true)
    // Drawn where the close was made: still to come
    owed.settle('before')
    expect(owed.movedOn()).toBe(true)
    // Drawn past it: done with
    owed.settle('after')
    expect(owed.movedOn()).toBe(false)
  })

  it.each([
    ['the closing key held down, its repeat', () => fireEvent.keyDown(document.body, { key: 'Escape', code: 'Escape', repeat: true })],
    ['an Escape that nothing takes', () => fireEvent.keyDown(document.body, { key: 'Escape', code: 'Escape' })],
  ])('%s: still owed, and nobody moved on', async (_, input) => {
    const owed = createOwedFocus<string>()
    owed.owe('before', 'escape')
    input()
    await new Promise(r => setTimeout(r, 10))
    expect(owed.owed()).toEqual({ on: 'before', by: 'escape' })
    expect(owed.movedOn()).toBe(false)
  })

  it('focus a close moves back to the chart is not the person moving on', () => {
    const chart = document.createElement('button')
    document.body.append(chart)
    const owed = createOwedFocus<string>()
    owed.owe('before', 'key')
    focusBack(chart, 'key')
    expect(owed.owed()).not.toBeNull()
    expect(owed.movedOn()).toBe(false)
    chart.remove()
  })

  it('paid, dropped by the page, or owed anew: nothing the person moved on from', () => {
    const owed = createOwedFocus<string>()
    owed.owe('before', 'key')
    fireEvent.wheel(document.body, { deltaY: 120 })
    expect(owed.movedOn()).toBe(true)
    owed.owe('next', 'pointer')
    expect(owed.movedOn()).toBe(false)
    fireEvent.wheel(document.body, { deltaY: 120 })
    expect(owed.movedOn()).toBe(true)
    owed.drop()
    expect(owed.movedOn()).toBe(false)
    // Nothing owed: an input is no one moving on from a close
    fireEvent.wheel(document.body, { deltaY: 120 })
    expect(owed.movedOn()).toBe(false)
  })
})

// While the page holds the panel back, its chart's
// figures on their way, any input from the person means the panel drawn again moves nothing. Not a held key's repeats,
// nor Escape, the hold's own key, which closes the drill-down the panel is held for
describe('onMovingOn, the person moving on while the panel is held back', () => {
  it.each([
    ['a pointer pressed', () => fireEvent.pointerDown(document.body, { pointerType: 'mouse', button: 0 })],
    ['the wheel', () => fireEvent.wheel(document.body, { deltaY: -120 })],
    ['a touch', () => fireEvent.touchStart(document.body)],
    ['a key', () => fireEvent.keyDown(document.body, { key: 'ArrowUp', code: 'ArrowUp' })],
  ])('%s: heard once, then no longer listened for', (_, input) => {
    const then = vi.fn()
    onMovingOn(then)
    input()
    expect(then).toHaveBeenCalledTimes(1)
    input()
    fireEvent.wheel(document.body, { deltaY: -120 })
    expect(then).toHaveBeenCalledTimes(1)
  })

  it('a held key’s repeat, Escape, or focus moved by a script: not the person moving on', () => {
    const then = vi.fn()
    const stop = onMovingOn(then)
    fireEvent.keyDown(document.body, { key: 'ArrowUp', code: 'ArrowUp', repeat: true })
    fireEvent.keyDown(document.body, { key: 'Escape', code: 'Escape' })
    const chart = document.createElement('button')
    document.body.append(chart)
    focusBack(chart, 'key')
    expect(then).not.toHaveBeenCalled()
    chart.remove()
    stop()
  })

  it('stopped, as the panel is drawn again or the drill-down closes: nothing heard after', () => {
    const then = vi.fn()
    onMovingOn(then)()
    fireEvent.wheel(document.body, { deltaY: -120 })
    fireEvent.pointerDown(document.body, { pointerType: 'mouse', button: 0 })
    expect(then).not.toHaveBeenCalled()
  })
})
