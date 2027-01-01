import { afterEach, describe, it, expect, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useLayoutEffect, useRef, useState, type ReactNode } from 'react'
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query'
import { FOCUS_VISIBLE, RING_ATTRIBUTE, takesFocus } from '@/lib/focus'
import { modelFocusVisible } from '@/test/focusVisible'
import { ChartCard, useChartRead } from '../ChartCard'

const chart = <div data-testid="chart" />

// A test's spy on focus() is put back after it, so the next test's spy starts with no calls of its own
afterEach(() => {
  vi.restoreAllMocks()
})

describe('ChartCard', () => {
  it('titles the chart as a section of the page, with its line under the title', () => {
    render(
      <ChartCard title="Burn rate" description="15 min buckets · 1×, 6× and 14.4× lines" loading={false}>
        {chart}
      </ChartCard>,
    )
    expect(screen.getByRole('heading', { level: 2, name: 'Burn rate' })).toBeInTheDocument()
    expect(screen.getByText('15 min buckets · 1×, 6× and 14.4× lines')).toBeInTheDocument()
    expect(screen.getByTestId('chart')).toBeInTheDocument()
  })

  it('can title it one level down, under a heading of its own', () => {
    render(
      <ChartCard as="h3" title="Requests" description="per minute" loading={false}>
        {chart}
      </ChartCard>,
    )
    expect(screen.getByRole('heading', { level: 3, name: 'Requests' })).toBeInTheDocument()
  })

  it('holds the chart’s height with a placeholder while it loads', () => {
    const { container, rerender } = render(
      <ChartCard title="Errors" description="15 min buckets" loading>
        {chart}
      </ChartCard>,
    )
    const placeholder = container.querySelector('[aria-busy="true"]')
    expect(placeholder).toHaveStyle({ height: '190px' })
    expect(screen.queryByTestId('chart')).not.toBeInTheDocument()

    rerender(
      <ChartCard title="Errors" description="15 min buckets" loading height={170}>
        {chart}
      </ChartCard>,
    )
    expect(container.querySelector('[aria-busy="true"]')).toHaveStyle({ height: '170px' })
  })

  it('is outlined while its chart’s panel is open, and not otherwise', () => {
    const { container, rerender } = render(
      <ChartCard title="Errors" description="15 min buckets" loading={false}>
        {chart}
      </ChartCard>,
    )
    const card = container.firstElementChild as HTMLElement
    expect(card).toHaveClass('min-w-0')
    expect(card).not.toHaveClass('outline')
    rerender(
      <ChartCard title="Errors" description="15 min buckets" loading={false} selected>
        {chart}
      </ChartCard>,
    )
    expect(card).toHaveClass('outline', 'outline-2', 'outline-offset-2', 'outline-accent')
  })

  it('says the chart could not load, in its place, and tries again', async () => {
    const onRetry = vi.fn()
    render(
      <ChartCard title="Errors" description="15 min buckets" loading error={new Error('API error: 503')} onRetry={onRetry}>
        {chart}
      </ChartCard>,
    )
    expect(screen.getByText(/Couldn't load this chart\. API error: 503/)).toBeInTheDocument()
    // The error wins over the placeholder
    expect(document.querySelector('[aria-busy="true"]')).toBeNull()
    expect(screen.queryByTestId('chart')).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(onRetry).toHaveBeenCalledOnce()
  })

  // The server's message is read as a sentence: if it doesn't end in . ! or ?, the card adds a full stop
  it.each([
    ['in none of . ! or ?: a full stop added', 'API error: 500', "Couldn't load this chart. API error: 500. Try again"],
    ['in a full stop: kept as it is', "The telemetry store isn't answering.", "Couldn't load this chart. The telemetry store isn't answering. Try again"],
    ['in !: kept as it is', 'Too many reads at once!', "Couldn't load this chart. Too many reads at once! Try again"],
    ['in ?: kept as it is', 'Is the telemetry store up?', "Couldn't load this chart. Is the telemetry store up? Try again"],
    ['in a full stop and then spaces: read up to its last word, no second full stop', 'API error: 500.  ', "Couldn't load this chart. API error: 500. Try again"],
    ['in none of . ! or ? and then spaces: read up to its last word, a full stop added', 'API error: 500 ', "Couldn't load this chart. API error: 500. Try again"],
  ])('reads the server’s message as a sentence, one ending %s', (_, message, says) => {
    render(
      <ChartCard title="Errors" description="15 min buckets" loading={false} error={new Error(message)} onRetry={vi.fn()}>
        {chart}
      </ChartCard>,
    )
    expect(screen.getByRole('button', { name: 'Try again' }).parentElement).toHaveTextContent(says, { normalizeWhitespace: false })
  })

  it.each([
    ['empty', ''],
    ['only spaces', '   '],
  ])('adds no full stop of its own to a message with no words: %s', (_, message) => {
    render(
      <ChartCard title="Errors" description="15 min buckets" loading={false} error={new Error(message)} onRetry={vi.fn()}>
        {chart}
      </ChartCard>,
    )
    expect(screen.getByRole('button', { name: 'Try again' }).parentElement?.textContent).not.toMatch(/\.\s*\./)
  })
})

// The chart keeps focus across its own reload. The placeholder takes focus only when the chart had it; it carries the
// chart's name (the page's, for the chart on its way; with none, the old chart's) and aria-busy, with no new words,
// outside the Tab order; it hands focus, with no scroll, to whatever takes its place, the new chart or the failed
// state's Try again; the ring shows afterwards only if it showed before; and if focus has moved elsewhere meanwhile,
// nothing moves
describe('ChartCard, the chart’s focus across its own reload', () => {
  const NAME = 'Errors of POST /checkout availability, Last 24 hours. Arrow keys move between buckets'
  type Holds = 'chart' | 'loading' | 'failed'
  /**
   * The card, holding a chart that takes focus as a picking chart does; and a button beside it, elsewhere. `named`: the
   * page gives the card its chart's name, as the pages do.
   */
  function Page({
    holds,
    label = NAME,
    extra,
    named = false,
    onRetry = () => {},
  }: {
    holds: Holds
    label?: string
    extra?: ReactNode
    named?: boolean
    onRetry?: () => void
  }) {
    return (
      <>
        <button type="button">Elsewhere</button>
        {extra}
        <ChartCard
          title="Errors"
          description="15 min buckets"
          loading={holds === 'loading'}
          error={holds === 'failed' ? new Error('Server error') : null}
          onRetry={onRetry}
          label={named ? label : undefined}
        >
          <figure role="application" tabIndex={0} aria-label={label} />
        </ChartCard>
      </>
    )
  }
  const theChart = () => screen.getByRole('application')
  const placeholder = () => document.querySelector<HTMLElement>('[aria-busy="true"]')
  /** focus()'s calls, each with what it was called on. */
  const told = (spy: { mock: { calls: unknown[][]; contexts: unknown[] } }) => spy.mock.calls.map((args, i) => [spy.mock.contexts[i], ...args])

  it.each([
    ['a key', true],
    ['the mouse', false],
  ] as const)('the chart focused by %s: its placeholder holds focus with its name, then the new chart takes it, the ring as it was', async (by, ring) => {
    const user = userEvent.setup()
    modelFocusVisible()
    const { rerender } = render(<Page holds="chart" />)
    if (by === 'a key') {
      await user.tab()
      await user.tab()
    } else await user.click(theChart())
    expect(theChart()).toHaveFocus()
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    // Its range moves: the placeholder, its figures on their way
    rerender(<Page holds="loading" />)
    const held = placeholder() as HTMLElement
    expect(held).toHaveFocus()
    // The chart's own name and aria-busy, outside the Tab order, with no words of its own
    expect(held).toHaveAttribute('role', 'img')
    expect(held).toHaveAccessibleName(NAME)
    expect(held).toHaveAttribute('aria-busy', 'true')
    expect(held).toHaveAttribute('tabindex', '-1')
    expect(held).toHaveTextContent('')
    expect(held.matches(':focus-visible')).toBe(ring)
    // In, on the new range: the chart takes focus, with no scroll, its ring as it was
    rerender(<Page holds="chart" label={NAME.replace('Last 24 hours', 'Last 12 hours')} />)
    expect(theChart()).toHaveFocus()
    expect(theChart().matches(':focus-visible')).toBe(ring)
    expect(told(focus)).toEqual([
      [held, { preventScroll: true, focusVisible: ring }],
      [theChart(), { preventScroll: true, focusVisible: ring }],
    ])
  })

  // In an engine that doesn't read focus()'s focusVisible, focus a close gives back to the chart (the drill-down's, or
  // the chat's that opened in its place) has the ring a key's close asks for by takesFocus's attribute, not by the
  // browser's own rule, which can draw none then (a pointer used last, or a key pressed with Ctrl): the placeholder and
  // the chart on the new range keep that ring, and none where none was asked for
  it.each([
    ['with the ring, as after a key’s close', true],
    ['without it, as after a pointer’s', false],
  ] as const)('the chart given focus back %s, where the engine reads no focusVisible: its placeholder, then the new chart, the ring as it was', async (_, ring) => {
    const user = userEvent.setup()
    modelFocusVisible({ readsFocusVisible: false })
    const { rerender } = render(<Page holds="chart" />)
    // A pointer used last: the browser's own rule draws no ring for a focus a script moves
    await user.click(screen.getByRole('button', { name: 'Elsewhere' }))
    act(() => {
      takesFocus(theChart(), ring)
    })
    expect(theChart()).toHaveFocus()
    expect(theChart().matches(':focus-visible')).toBe(false)
    expect(theChart().hasAttribute(RING_ATTRIBUTE)).toBe(ring)
    rerender(<Page holds="loading" />)
    const held = placeholder() as HTMLElement
    expect(held).toHaveFocus()
    expect(held.matches(FOCUS_VISIBLE)).toBe(ring)
    rerender(<Page holds="chart" label={NAME.replace('Last 24 hours', 'Last 12 hours')} />)
    expect(theChart()).toHaveFocus()
    expect(theChart().matches(FOCUS_VISIBLE)).toBe(ring)
  })

  // The pulse is on an element inside the placeholder, so the element that holds focus, its
  // name and the ring never fades with it: a solid 2 px of the accent at 2 px, the pulse running on while it shows. The
  // placeholder keeps its height, radius, colour, name, role and focus as before
  it('the placeholder holding focus never pulses itself: its ring is on an element whose opacity never moves, the pulse inside it', async () => {
    const user = userEvent.setup()
    modelFocusVisible()
    const { rerender } = render(<Page holds="chart" />)
    await user.tab()
    await user.tab()
    expect(theChart()).toHaveFocus()
    rerender(<Page holds="loading" />)
    const held = placeholder() as HTMLElement
    // What holds focus: the chart's name, role and focus, its ring after a key, its height and radius, and no animation
    expect(held).toHaveFocus()
    expect(held.matches(':focus-visible')).toBe(true)
    expect(held).toHaveAttribute('role', 'img')
    expect(held).toHaveAccessibleName(NAME)
    expect(held).toHaveAttribute('tabindex', '-1')
    expect(held).toHaveStyle({ height: '190px' })
    expect(held).toHaveClass(
      'rounded-token-sm',
      'focus-visible:outline',
      'focus-visible:outline-2',
      'focus-visible:outline-offset-2',
      'focus-visible:outline-accent',
    )
    expect(Array.from(held.classList).filter(c => /animate|opacity|transition/.test(c))).toEqual([])
    expect(new Set(held.classList).size, 'each class once').toBe(held.classList.length)
    expect(held.style.animation).toBe('')
    expect(held.style.opacity).toBe('')
    // The pulse, and the colour it pulses, on the one element inside, which fills it, its radius the same
    expect(held.children).toHaveLength(1)
    const pulse = held.firstElementChild as HTMLElement
    expect(pulse).toHaveClass('animate-pulse', 'bg-surface-2', 'h-full', 'rounded-token-sm')
    expect(pulse).not.toHaveAttribute('tabindex')
    expect(pulse).not.toHaveAttribute('role')
    expect(held).not.toHaveClass('bg-surface-2')
    expect(held).toHaveTextContent('')
  })

  it('a placeholder nobody focused pulses inside too, outside the Tab order, with no name of its own', () => {
    const { container } = render(<Page holds="loading" />)
    const box = container.querySelector<HTMLElement>('[aria-busy="true"]') as HTMLElement
    expect(box).not.toHaveAttribute('tabindex')
    expect(box).not.toHaveAttribute('role')
    expect(box).toHaveClass('rounded-token-sm')
    expect(Array.from(box.classList).filter(c => /animate|focus-visible/.test(c))).toEqual([])
    expect(box.firstElementChild).toHaveClass('animate-pulse', 'bg-surface-2', 'h-full', 'rounded-token-sm')
  })

  // The placeholder stands for the chart that's coming, so it carries the name the page gives it for
  // the new range, not the name the chart had, which named the range before. With no name from the page, the chart's own
  it('the placeholder carries the name the page gives the chart on its way, its new range, not the old chart’s', () => {
    const NEW = NAME.replace('Last 24 hours', 'Last 3 days')
    const { rerender } = render(<Page holds="chart" named />)
    act(() => theChart().focus())
    rerender(<Page holds="loading" label={NEW} named />)
    const held = placeholder() as HTMLElement
    expect(held).toHaveFocus()
    expect(held).toHaveAccessibleName(NEW)
    // The page's name follows its range while the placeholder holds focus
    const NEWER = NAME.replace('Last 24 hours', 'Last 12 hours')
    rerender(<Page holds="loading" label={NEWER} named />)
    expect(held).toHaveAccessibleName(NEWER)
    rerender(<Page holds="chart" label={NEWER} named />)
    expect(theChart()).toHaveFocus()
    expect(theChart()).toHaveAccessibleName(NEWER)
  })

  it.each([
    ['a key', true],
    ['the mouse', false],
  ] as const)('the chart focused by %s, its new figures failing: Try again takes focus from the placeholder, the ring as it was', async (by, ring) => {
    const user = userEvent.setup()
    modelFocusVisible()
    const { rerender } = render(<Page holds="chart" />)
    if (by === 'a key') {
      await user.tab()
      await user.tab()
    } else await user.click(theChart())
    rerender(<Page holds="loading" />)
    expect(placeholder()).toHaveFocus()
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    rerender(<Page holds="failed" />)
    const retry = screen.getByRole('button', { name: 'Try again' })
    expect(retry).toHaveFocus()
    expect(retry.matches(':focus-visible')).toBe(ring)
    expect(told(focus)).toEqual([[retry, { preventScroll: true, focusVisible: ring }]])
  })

  it.each([
    ['another control', () => screen.getByRole('button', { name: 'Elsewhere' }).focus()],
    ['the page, a click on no control', () => (document.activeElement as HTMLElement).blur()],
  ])('focus moved to %s while the placeholder had it: nothing moves once the chart is in, or once it fails', (_, move) => {
    for (const end of ['chart', 'failed'] as const) {
      const { rerender, unmount } = render(<Page holds="chart" />)
      act(() => theChart().focus())
      rerender(<Page holds="loading" />)
      expect(placeholder()).toHaveFocus()
      act(() => move())
      const was = document.activeElement
      const focus = vi.spyOn(HTMLElement.prototype, 'focus')
      rerender(<Page holds={end} />)
      expect(document.activeElement).toBe(was)
      expect(focus).not.toHaveBeenCalled()
      focus.mockRestore()
      unmount()
    }
  })

  it('takes focus only when the chart had it: with focus elsewhere as the chart goes, the placeholder is as it was, and focus stays', () => {
    const { rerender } = render(<Page holds="chart" />)
    const elsewhere = screen.getByRole('button', { name: 'Elsewhere' })
    act(() => elsewhere.focus())
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    rerender(<Page holds="loading" />)
    const held = placeholder() as HTMLElement
    expect(elsewhere).toHaveFocus()
    expect(held).not.toHaveAttribute('tabindex')
    expect(held).not.toHaveAttribute('role')
    expect(held).not.toHaveAttribute('aria-label')
    rerender(<Page holds="chart" />)
    expect(elsewhere).toHaveFocus()
    expect(focus).not.toHaveBeenCalled()
  })

  // Focus put on the chart by the same draw that takes it out (a drill-down panel going beside it sends focus back to
  // its chart as it goes) wasn't the chart's: it falls to the page with it, as before, for the page's own rules
  it('focus put on the chart by the very draw that takes it out is not the chart’s to keep: it falls to the page', () => {
    /** Beside the card: as it goes, it sends focus to the chart, as a docked drill-down panel does. */
    function SendsFocusAsItGoes() {
      useLayoutEffect(() => () => document.querySelector<HTMLElement>('[role="application"]')?.focus(), [])
      return <button type="button">In the panel</button>
    }
    const { rerender } = render(<Page holds="chart" extra={<SendsFocusAsItGoes />} />)
    act(() => screen.getByRole('button', { name: 'In the panel' }).focus())
    rerender(<Page holds="loading" />)
    expect(document.activeElement).toBe(document.body)
    expect(placeholder()).not.toHaveAttribute('tabindex')
    rerender(<Page holds="chart" />)
    expect(document.activeElement).toBe(document.body)
  })

  // Focus that something else on the page takes in the very draw that takes the placeholder out (a drill-down panel
  // opening beside it puts focus on its heading as it's drawn) stays there: the placeholder hands on only focus that fell
  // to the page with it
  it('focus something else takes in the very draw that takes the placeholder out stays there: the hand-off moves nothing', () => {
    /** Beside the card: drawn with `now`, it takes focus as it's drawn, as a drill-down panel's heading does. */
    function TakesFocus({ now }: { now: boolean }) {
      const el = useRef<HTMLButtonElement>(null)
      useLayoutEffect(() => {
        if (now) el.current?.focus()
      }, [now])
      return (
        <button ref={el} type="button">
          Takes focus
        </button>
      )
    }
    for (const end of ['chart', 'failed'] as const) {
      const { rerender, unmount } = render(<Page holds="chart" extra={<TakesFocus now={false} />} />)
      act(() => theChart().focus())
      rerender(<Page holds="loading" extra={<TakesFocus now={false} />} />)
      expect(placeholder()).toHaveFocus()
      const focus = vi.spyOn(HTMLElement.prototype, 'focus')
      rerender(<Page holds={end} extra={<TakesFocus now />} />)
      const took = screen.getByRole('button', { name: 'Takes focus' })
      expect(took).toHaveFocus()
      expect(focus.mock.contexts).toEqual([took])
      focus.mockRestore()
      unmount()
    }
  })

  // The card keeps focus across all its own states, the failed one too. Whatever holds focus hands it,
  // with no scroll, to whatever replaces it, the ring only if it showed. (a) A chart that goes straight to its failed
  // state hands focus to Try again; (b) Try again, pressed, hands it through the placeholder to the new chart, or back to
  // Try again when the read fails again
  const retry = () => screen.getByRole('button', { name: 'Try again' })

  it.each([
    ['a key', true],
    ['the mouse', false],
  ] as const)('(a) the chart focused by %s, its figures failing with no placeholder between: Try again takes focus, the ring as it was', async (by, ring) => {
    const user = userEvent.setup()
    modelFocusVisible()
    const { rerender } = render(<Page holds="chart" />)
    if (by === 'a key') {
      await user.tab()
      await user.tab()
    } else await user.click(theChart())
    expect(theChart()).toHaveFocus()
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    rerender(<Page holds="failed" />)
    expect(retry()).toHaveFocus()
    expect(retry().matches(':focus-visible')).toBe(ring)
    expect(told(focus)).toEqual([[retry(), { preventScroll: true, focusVisible: ring }]])
  })

  // Try again pressed: Enter and Space keep focus on it, as a click does where the browser gives a button focus
  const presses = [
    ['Enter', true, (user: ReturnType<typeof userEvent.setup>) => user.keyboard('{Enter}')],
    ['Space', true, (user: ReturnType<typeof userEvent.setup>) => user.keyboard(' ')],
    ['a click', false, (user: ReturnType<typeof userEvent.setup>) => user.click(retry())],
  ] as const
  /**
   * The chart focused (a key for a key's press, the mouse for a click), then failed straight, so Try again has focus.
   * Try again draws what `retry` says next, as a read starting again does.
   */
  async function failedWithFocus(user: ReturnType<typeof userEvent.setup>, byKey: boolean, next: Holds | null = 'loading') {
    const set: { current: (holds: Holds) => void } = { current: () => {} }
    function Reads() {
      const [holds, setHolds] = useState<Holds>('chart')
      set.current = setHolds
      return <Page holds={holds} onRetry={() => next && setHolds(next)} />
    }
    const { unmount } = render(<Reads />)
    const draw = (holds: Holds) => act(() => set.current(holds))
    if (byKey) {
      await user.tab()
      await user.tab()
    } else await user.click(theChart())
    draw('failed')
    expect(retry()).toHaveFocus()
    return { draw, unmount }
  }
  /** focus()'s calls on anything but a button: what the card did, not the press (userEvent focuses what it clicks). */
  const cardTold = (spy: Parameters<typeof told>[0]) => told(spy).filter(([el]) => !(el as Element).matches('button'))

  it.each(presses)('(b) Try again pressed by %s: its placeholder holds focus, then the new chart takes it, the ring as it was', async (_, ring, press) => {
    const user = userEvent.setup()
    modelFocusVisible()
    const { draw } = await failedWithFocus(user, ring)
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    await press(user)
    const held = placeholder() as HTMLElement
    expect(held).toHaveFocus()
    expect(held).toHaveAttribute('role', 'img')
    expect(held).toHaveAttribute('aria-busy', 'true')
    expect(held).toHaveAttribute('tabindex', '-1')
    expect(held.matches(':focus-visible')).toBe(ring)
    draw('chart')
    expect(theChart()).toHaveFocus()
    expect(theChart().matches(':focus-visible')).toBe(ring)
    expect(cardTold(focus)).toEqual([
      [held, { preventScroll: true, focusVisible: ring }],
      [theChart(), { preventScroll: true, focusVisible: ring }],
    ])
  })

  it.each(presses)('(b) Try again pressed by %s, the read failing again: focus back on Try again from the placeholder, the ring as it was', async (_, ring, press) => {
    const user = userEvent.setup()
    modelFocusVisible()
    const { draw } = await failedWithFocus(user, ring)
    await press(user)
    expect(placeholder()).toHaveFocus()
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    draw('failed')
    expect(retry()).toHaveFocus()
    expect(retry().matches(':focus-visible')).toBe(ring)
    expect(told(focus)).toEqual([[retry(), { preventScroll: true, focusVisible: ring }]])
  })

  it.each([
    ['another control', () => screen.getByRole('button', { name: 'Elsewhere' }).focus()],
    ['the page, a click on no control', () => (document.activeElement as HTMLElement).blur()],
  ])('(b) Try again pressed, then focus moved to %s before the chart is in: nothing moves, once it is in or fails again', async (_, move) => {
    for (const end of ['chart', 'failed'] as const) {
      const user = userEvent.setup()
      const { draw, unmount } = await failedWithFocus(user, true)
      await user.keyboard('{Enter}')
      expect(placeholder()).toHaveFocus()
      act(() => move())
      const was = document.activeElement
      const focus = vi.spyOn(HTMLElement.prototype, 'focus')
      draw(end)
      expect(document.activeElement).toBe(was)
      expect(focus).not.toHaveBeenCalled()
      focus.mockRestore()
      unmount()
    }
  })

  // Focus on Try again as a later read brings the chart in with no placeholder between (the chart's own refresh) goes to
  // the chart, as from the placeholder
  it('Try again with focus, the chart in with no placeholder between: the chart takes focus, the ring as it was', async () => {
    const user = userEvent.setup()
    modelFocusVisible()
    const { draw } = await failedWithFocus(user, true, null)
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    draw('chart')
    expect(theChart()).toHaveFocus()
    expect(theChart().matches(':focus-visible')).toBe(true)
    expect(told(focus)).toEqual([[theChart(), { preventScroll: true, focusVisible: true }]])
  })

  // Focus a close put on the chart, the person moving on (any input) before the
  // chart gives way, is a move that would have waited for them: not made, to the placeholder or to Try again. Focus falls
  // to the page with the chart, and nothing moves once the new one is in. Told nothing of the sort, the card hands it on
  it.each([
    ['its placeholder', 'loading'],
    ['Try again, its read failing straight', 'failed'],
  ] as const)('the person moved on since a close put focus on the chart (focusLetGo): nothing takes it as the chart gives way to %s', (_, next) => {
    let letGo = true
    function Card({ holds }: { holds: Holds }) {
      return (
        <ChartCard title="Errors" description="15 min buckets" loading={holds === 'loading'} error={holds === 'failed' ? new Error('Server error') : null} onRetry={() => {}} focusLetGo={() => letGo}>
          <figure role="application" tabIndex={0} aria-label={NAME} />
        </ChartCard>
      )
    }
    const { rerender } = render(<Card holds="chart" />)
    act(() => theChart().focus())
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    rerender(<Card holds={next} />)
    expect(document.activeElement).toBe(document.body)
    if (next === 'loading') {
      expect(placeholder()).not.toHaveAttribute('tabindex')
      rerender(<Card holds="chart" />)
      expect(document.activeElement).toBe(document.body)
    }
    expect(focus).not.toHaveBeenCalled()
    // Told the person hasn't moved on, the card keeps the chart's focus
    letGo = false
    rerender(<Card holds="chart" />)
    act(() => theChart().focus())
    rerender(<Card holds={next} />)
    expect(next === 'loading' ? placeholder() : retry()).toHaveFocus()
  })

  it('focusLetGo once the placeholder has focus: nothing waits, and the chart on the new range takes it', () => {
    let letGo = false
    function Card({ holds }: { holds: Holds }) {
      return (
        <ChartCard title="Errors" description="15 min buckets" loading={holds === 'loading'} focusLetGo={() => letGo}>
          <figure role="application" tabIndex={0} aria-label={NAME} />
        </ChartCard>
      )
    }
    const { rerender } = render(<Card holds="chart" />)
    act(() => theChart().focus())
    rerender(<Card holds="loading" />)
    expect(placeholder()).toHaveFocus()
    letGo = true
    rerender(<Card holds="chart" />)
    expect(theChart()).toHaveFocus()
  })

  // A click where the browser gives a button no focus (Safari), or a script's: nothing in the card had focus, so nothing
  // moves as it reloads
  it('Try again pressed with focus elsewhere: nothing takes focus as the card reloads', () => {
    const { rerender } = render(<Page holds="chart" />)
    const set: { current: (holds: Holds) => void } = { current: () => {} }
    function Reads() {
      const [holds, setHolds] = useState<Holds>('failed')
      set.current = setHolds
      return <Page holds={holds} onRetry={() => setHolds('loading')} />
    }
    rerender(<Reads />)
    const elsewhere = screen.getByRole('button', { name: 'Elsewhere' })
    act(() => elsewhere.focus())
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    act(() => retry().click())
    expect(placeholder()).not.toHaveAttribute('tabindex')
    act(() => set.current('chart'))
    expect(elsewhere).toHaveFocus()
    expect(focus).not.toHaveBeenCalled()
  })

  it('has the design system’s ring on Try again, never the browser’s own', () => {
    render(<Page holds="failed" />)
    expect(retry()).toHaveClass('focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:outline-offset-2', 'focus-visible:outline-accent')
  })

  it('has focus:outline-none’s outline, which forced colours draw, on Try again and on the placeholder that takes its focus', () => {
    const { rerender } = render(<Page holds="failed" />)
    expect(retry()).toHaveClass('focus:outline-none')
    act(() => retry().focus())
    rerender(<Page holds="loading" />)
    expect(placeholder()).toHaveFocus()
    expect(placeholder()).toHaveClass('focus:outline-none')
  })
})

// A refresh nobody asked for (the page's 30 s refetch, a window-focus refetch, any background read)
// keeps the failed state and Try again on screen; the placeholder shows only on a first load and on the person's own Try
// again. If such a refresh succeeds, the chart takes Try again's place and its focus, in place, the ring as it was; if
// it fails again, nothing changes on screen and focus doesn't move. The card with its read as the pages give it one
// (useChartRead), on a real query
describe('ChartCard with its read: a refresh nobody asked for', () => {
  const NAME = 'SLI of POST /checkout availability, Last 24 hours'
  /** The card's query: each read waits on the wire until the test answers it. */
  function setup() {
    const reads: { resolve: (v: string) => void; reject: (e: Error) => void }[] = []
    const fn = vi.fn(() => new Promise<string>((resolve, reject) => reads.push({ resolve, reject })))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    /**
     * The query as the card last drew it, from what useChartRead already reads of it (so the query tells the card no
     * more often than it does on a page): whether a read is on its way with no figures yet, and the figures.
     */
    let drawn: { loading: boolean; data: string | undefined } | null = null
    function Read({ range }: { range: string }) {
      const query = useQuery({ queryKey: ['series', range], queryFn: fn })
      const read = useChartRead(query)
      const { isLoading, data } = query
      // After the card's own work on the same commit (a child's runs first), so once it's here, so is the card
      useLayoutEffect(() => {
        drawn = { loading: isLoading, data }
      })
      return (
        <>
          <button type="button">Elsewhere</button>
          <ChartCard title="Availability (SLI)" description="15 min buckets" label={NAME} {...read}>
            <figure role="img" aria-label={NAME} tabIndex={-1} />
          </ChartCard>
        </>
      )
    }
    const page = (range: string) => (
      <QueryClientProvider client={client}>
        <Read range={range} />
      </QueryClientProvider>
    )
    const utils = render(page('24h'))
    /**
     * Answers the read on its way, then waits until the card has drawn its end: the query tells its observers a moment
     * later, and how long that takes depends on the machine, so this waits for the card, not for a time. Every read
     * answered here is on its way as the card draws it (a first load, a refresh, a Try again), so its end is the read no
     * longer on its way: with the figures, or without them, failed.
     */
    const answer = async (how: 'fails' | 'in') => {
      await waitFor(() => expect(reads.length).toBeGreaterThan(0))
      const read = reads.shift()!
      expect(drawn?.loading).toBe(true)
      await act(async () => {
        if (how === 'fails') read.reject(new Error('Server error'))
        else read.resolve('figures')
      })
      await waitFor(() => expect(drawn).toEqual(how === 'in' ? { loading: false, data: 'figures' } : { loading: false, data: undefined }))
    }
    /**
     * A read nobody asked for: the page's own refetch, as its 30 s interval or a window's focus makes one. It waits until
     * the card has drawn the read on its way, which on a failed card changes nothing on screen.
     */
    const refresh = async () => {
      await act(async () => {
        void client.refetchQueries({ queryKey: ['series'] })
      })
      await waitFor(() => expect(drawn?.loading).toBe(true))
    }
    return { ...utils, fn, reads, answer, refresh, range: (r: string) => utils.rerender(page(r)) }
  }
  const placeholder = () => document.querySelector<HTMLElement>('[aria-busy="true"]')
  const retry = () => screen.getByRole('button', { name: 'Try again' })
  const theChart = () => screen.getByRole('img', { name: NAME })
  const told = (spy: { mock: { calls: unknown[][]; contexts: unknown[] } }) => spy.mock.calls.map((args, i) => [spy.mock.contexts[i], ...args])

  it('a first load shows the placeholder; failed, the card says so with Try again', async () => {
    const { answer } = setup()
    expect(placeholder()).not.toBeNull()
    await answer('fails')
    expect(placeholder()).toBeNull()
    expect(screen.getByText(/Couldn't load this chart\. Server error/)).toBeInTheDocument()
    expect(retry()).toBeInTheDocument()
  })

  it('failed, focus on Try again: a refresh nobody asked for keeps the failed state and Try again on screen, and failing again moves nothing', async () => {
    const { answer, refresh, fn } = setup()
    await answer('fails')
    const button = retry()
    act(() => button.focus())
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    for (let i = 0; i < 3; i++) {
      await refresh()
      expect(fn).toHaveBeenCalledTimes(2 + i)
      // On its way: no placeholder, the same Try again, with focus
      expect(placeholder()).toBeNull()
      expect(retry()).toBe(button)
      expect(button).toHaveFocus()
      expect(screen.getByText(/Couldn't load this chart\. Server error/)).toBeInTheDocument()
      await answer('fails')
      expect(retry()).toBe(button)
      expect(button).toHaveFocus()
    }
    expect(focus).not.toHaveBeenCalled()
  })

  it.each([
    ['a key', true],
    ['the mouse', false],
  ] as const)('focus on Try again by %s, a refresh nobody asked for succeeding: the chart takes its place and its focus, in place, the ring as it was', async (by, ring) => {
    const user = userEvent.setup()
    modelFocusVisible()
    const { answer, refresh } = setup()
    await answer('fails')
    if (by === 'a key') {
      fireEvent.keyDown(document.body, { key: 'Tab', code: 'Tab' })
      act(() => retry().focus())
    } else {
      // A press that gives the button focus and lets go off it, so nothing is clicked
      await user.pointer({ keys: '[MouseLeft>]', target: retry() })
      expect(retry()).toHaveFocus()
    }
    await refresh()
    expect(placeholder()).toBeNull()
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    await answer('in')
    expect(theChart()).toHaveFocus()
    expect(theChart().matches(':focus-visible')).toBe(ring)
    expect(told(focus)).toEqual([[theChart(), { preventScroll: true, focusVisible: ring }]])
  })

  it('focus elsewhere, a refresh nobody asked for succeeding: the chart comes in, and focus stays where it is', async () => {
    const { answer, refresh } = setup()
    await answer('fails')
    const elsewhere = screen.getByRole('button', { name: 'Elsewhere' })
    act(() => elsewhere.focus())
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    await refresh()
    await answer('in')
    expect(theChart()).toBeInTheDocument()
    expect(elsewhere).toHaveFocus()
    expect(focus).not.toHaveBeenCalled()
  })

  it.each([
    ['as it fails', false],
    ['with a refresh nobody asked for on its way', true],
  ] as const)('the person’s own Try again, %s: the placeholder, which holds focus, then the chart', async (_, refreshing) => {
    const user = userEvent.setup()
    const { answer, refresh } = setup()
    await answer('fails')
    if (refreshing) await refresh()
    expect(placeholder()).toBeNull()
    await user.click(retry())
    const held = placeholder() as HTMLElement
    expect(held).not.toBeNull()
    expect(held).toHaveFocus()
    await answer('in')
    expect(theChart()).toHaveFocus()
  })

  it('the person’s own Try again failing again: Try again back from the placeholder, with focus', async () => {
    const user = userEvent.setup()
    const { answer } = setup()
    await answer('fails')
    await user.click(retry())
    expect(placeholder()).toHaveFocus()
    await answer('fails')
    expect(placeholder()).toBeNull()
    expect(retry()).toHaveFocus()
  })

  it('another range read after a failure is a first load: the placeholder; and a range read again once figures came in, too', async () => {
    const { answer, range } = setup()
    await answer('fails')
    range('12h')
    expect(placeholder()).not.toBeNull()
    await answer('in')
    expect(theChart()).toBeInTheDocument()
    // Back to the range whose read failed: its query kept that failure, but the card has had figures since
    range('24h')
    expect(placeholder()).not.toBeNull()
    expect(screen.queryByRole('button', { name: 'Try again' })).toBeNull()
  })
})

// A range whose read failed, another picked whose read is still on its way, then back to the first: its query kept that
// failure, but the card has shown another range's placeholder since, so it's a first load again
describe('ChartCard with its read: a range’s old failure', () => {
  const NAME = 'SLI of POST /checkout availability'
  it('isn’t shown on the way back to it from a range still loading; its new read failing is', async () => {
    const reads: { range: string; reject: (e: Error) => void }[] = []
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    function Read({ range }: { range: string }) {
      const query = useQuery({ queryKey: ['series', range], queryFn: () => new Promise<string>((_, reject) => reads.push({ range, reject })) })
      return (
        <ChartCard title="Availability (SLI)" description="15 min buckets" label={NAME} {...useChartRead(query)}>
          <figure role="img" aria-label={NAME} tabIndex={-1} />
        </ChartCard>
      )
    }
    const page = (range: string) => (
      <QueryClientProvider client={client}>
        <Read range={range} />
      </QueryClientProvider>
    )
    const placeholder = () => document.querySelector('[aria-busy="true"]')
    const { rerender } = render(page('24h'))
    await act(async () => reads[0]!.reject(new Error('The old failure')))
    await screen.findByText(/The old failure/)
    rerender(page('12h'))
    expect(placeholder()).not.toBeNull()
    rerender(page('24h'))
    expect(reads.map(r => r.range)).toEqual(['24h', '12h', '24h'])
    expect(screen.queryByText(/The old failure/)).toBeNull()
    expect(placeholder()).not.toBeNull()
    await act(async () => reads[2]!.reject(new Error('The new failure')))
    expect(await screen.findByText(/The new failure/)).toBeInTheDocument()
  })
})

// A refresh that fails once the card has drawn its figures says so the way a failed first load does, with Try again,
// in place of the figures: a line that stopped coming in reads as a drop. Refreshes nobody asked for keep that on
// screen, and the next read that succeeds brings the chart back, without a reload
describe('ChartCard with its read: a refresh failing after its figures came in', () => {
  const NAME = 'checkout requests per minute, Last 1 hour'
  function setup() {
    const reads: { resolve: (v: string) => void; reject: (e: Error) => void }[] = []
    const fn = vi.fn(() => new Promise<string>((resolve, reject) => reads.push({ resolve, reject })))
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    /** The query as the card last drew it: whether a read is on its way, and the figures. */
    let drawn: { fetching: boolean; data: string | undefined } | null = null
    function Read() {
      const query = useQuery({ queryKey: ['series', '1h'], queryFn: fn })
      const read = useChartRead(query)
      const { isFetching, data } = query
      useLayoutEffect(() => {
        drawn = { fetching: isFetching, data }
      })
      return (
        <ChartCard title="Requests" description="per minute" label={NAME} {...read}>
          <figure role="img" aria-label={NAME} tabIndex={-1}>
            {data}
          </figure>
        </ChartCard>
      )
    }
    render(
      <QueryClientProvider client={client}>
        <Read />
      </QueryClientProvider>,
    )
    /** Answers the read on its way, then waits until the card has drawn its end. */
    const answer = async (how: 'fails' | 'in', figures = 'figures') => {
      await waitFor(() => expect(reads.length).toBeGreaterThan(0))
      const read = reads.shift()!
      expect(drawn?.fetching).toBe(true)
      await act(async () => {
        if (how === 'fails') read.reject(new Error("The telemetry store isn't answering."))
        else read.resolve(figures)
      })
      await waitFor(() => expect(drawn?.fetching).toBe(false))
    }
    /** A read nobody asked for, as the page's 30 s refetch makes one. */
    const refresh = async () => {
      await act(async () => {
        void client.refetchQueries({ queryKey: ['series'] })
      })
      await waitFor(() => expect(drawn?.fetching).toBe(true))
    }
    return { answer, refresh, fn }
  }
  const placeholder = () => document.querySelector<HTMLElement>('[aria-busy="true"]')
  const failed = () => screen.queryByText(/Couldn't load this chart\. The telemetry store isn't answering\./)
  const retry = () => screen.getByRole('button', { name: 'Try again' })
  const theChart = () => screen.queryByRole('img', { name: NAME })

  it('the figures in, a refresh failing: the failed state with Try again in place of the figures, as on a first load', async () => {
    const { answer, refresh } = setup()
    await answer('in')
    expect(theChart()).toHaveTextContent('figures')
    await refresh()
    // On its way: the figures stay, no placeholder
    expect(theChart()).toBeInTheDocument()
    expect(placeholder()).toBeNull()
    await answer('fails')
    expect(theChart()).toBeNull()
    expect(placeholder()).toBeNull()
    expect(failed()).toBeInTheDocument()
    expect(retry()).toBeInTheDocument()
  })

  it('then refreshes nobody asked for: the failed state and the same Try again stay, with focus, failing again; the next read that succeeds brings the chart back, with focus', async () => {
    const { answer, refresh, fn } = setup()
    await answer('in')
    await refresh()
    await answer('fails')
    const button = retry()
    act(() => button.focus())
    for (let i = 0; i < 2; i++) {
      await refresh()
      expect(fn).toHaveBeenCalledTimes(3 + i)
      expect(placeholder()).toBeNull()
      expect(retry()).toBe(button)
      expect(button).toHaveFocus()
      await answer('fails')
      expect(retry()).toBe(button)
      expect(button).toHaveFocus()
    }
    await refresh()
    await answer('in', 'new figures')
    expect(failed()).toBeNull()
    expect(theChart()).toHaveTextContent('new figures')
    expect(theChart()).toHaveFocus()
  })

  it('the person’s own Try again: the placeholder, holding focus, then the chart; or Try again back, with focus, failing again', async () => {
    const user = userEvent.setup()
    const { answer, refresh } = setup()
    await answer('in')
    await refresh()
    await answer('fails')
    await user.click(retry())
    expect(placeholder()).not.toBeNull()
    expect(placeholder()).toHaveFocus()
    expect(failed()).toBeNull()
    await answer('fails')
    expect(placeholder()).toBeNull()
    expect(retry()).toHaveFocus()
    await user.click(retry())
    expect(placeholder()).toHaveFocus()
    await answer('in', 'new figures')
    expect(theChart()).toHaveTextContent('new figures')
    expect(theChart()).toHaveFocus()
  })
})

/**
 * A card on a query the app's way (main.tsx's QueryClient: no retry option of its own, so TanStack's three more tries, a
 * second or more apart), its reads answered by the test one try at a time. `hold` is useChartRead's holdFigures.
 */
function readTheAppsWay({ hold = false }: { hold?: boolean } = {}) {
  const NAME = 'checkout requests per minute, Last 1 hour'
  const reads: { resolve: (v: string) => void; reject: (e: Error) => void }[] = []
  const fn = vi.fn(() => new Promise<string>((resolve, reject) => reads.push({ resolve, reject })))
  const client = new QueryClient({ defaultOptions: { queries: { refetchInterval: 30_000, staleTime: 10_000 } } })
  let drawn: { fetching: boolean; failures: number } | null = null
  function Read({ holdFigures }: { holdFigures: boolean }) {
    const query = useQuery({ queryKey: ['series', '1h'], queryFn: fn })
    const read = useChartRead(query, { holdFigures })
    const { isFetching, failureCount, data } = query
    useLayoutEffect(() => {
      drawn = { fetching: isFetching, failures: failureCount }
    })
    return (
      <ChartCard title="Requests" description="per minute" label={NAME} {...read}>
        <figure role="img" aria-label={NAME} tabIndex={-1}>
          {data}
        </figure>
      </ChartCard>
    )
  }
  const page = (holdFigures: boolean) => (
    <QueryClientProvider client={client}>
      <Read holdFigures={holdFigures} />
    </QueryClientProvider>
  )
  const view = render(page(hold))
  /** Answers the try on its way. */
  const answer = async (how: 'fails' | 'in', figures = 'figures') => {
    await waitFor(() => expect(reads.length).toBeGreaterThan(0), { timeout: 3000 })
    const read = reads.shift()!
    await act(async () => {
      if (how === 'fails') read.reject(new Error("The telemetry store isn't answering."))
      else read.resolve(figures)
    })
  }
  /** A read nobody asked for, as the page's 30 s refetch makes one. */
  const refresh = async () => {
    await act(async () => {
      void client.refetchQueries({ queryKey: ['series'] })
    })
    await waitFor(() => expect(drawn?.fetching).toBe(true))
  }
  return {
    answer,
    refresh,
    fn,
    drawn: () => drawn,
    holdFigures: (on: boolean) => view.rerender(page(on)),
    failed: () => screen.queryByText(/Couldn't load this chart\. The telemetry store isn't answering\./),
    placeholder: () => document.querySelector<HTMLElement>('[aria-busy="true"]'),
    theChart: () => screen.queryByRole('img', { name: NAME }),
  }
}

// A refresh's first try fails, and another range is picked while the query still tries again: that range's first load
// shows its placeholder, never the other range's failure
it('useChartRead: a failed try of one range isn’t shown on another range’s first load', async () => {
  const reads: { range: string; resolve: (v: string) => void; reject: (e: Error) => void }[] = []
  const client = new QueryClient()
  function Read({ range }: { range: string }) {
    const query = useQuery({ queryKey: ['series', range], queryFn: () => new Promise<string>((resolve, reject) => reads.push({ range, resolve, reject })) })
    return (
      <ChartCard title="Requests" description="per minute" label="Requests" {...useChartRead(query)}>
        <figure role="img" aria-label="Requests" tabIndex={-1} />
      </ChartCard>
    )
  }
  const page = (range: string) => (
    <QueryClientProvider client={client}>
      <Read range={range} />
    </QueryClientProvider>
  )
  const { rerender } = render(page('24h'))
  await act(async () => reads[0]!.resolve('figures'))
  await act(async () => void client.refetchQueries({ queryKey: ['series', '24h'] }))
  await waitFor(() => expect(reads).toHaveLength(2))
  await act(async () => reads[1]!.reject(new Error('The other range’s failure')))
  expect(await screen.findByText(/The other range’s failure/)).toBeInTheDocument()
  rerender(page('12h'))
  expect(reads[2]?.range).toBe('12h')
  expect(screen.queryByText(/The other range’s failure/)).toBeNull()
  expect(document.querySelector('[aria-busy="true"]')).not.toBeNull()
})

// A drill-down open on a chart holds its figures, the panel's band on them: a read of the chart that fails meanwhile
// takes nothing away, and once they're let go the card says the read failed
describe('ChartCard with its read: figures held (holdFigures)', () => {
  it('a refresh that fails keeps drawing them; let go, the failed state shows', async () => {
    const { answer, refresh, holdFigures, failed, theChart } = readTheAppsWay({ hold: true })
    await answer('in')
    await waitFor(() => expect(theChart()).toHaveTextContent('figures'))
    await refresh()
    await answer('fails')
    await act(async () => void (await new Promise(r => setTimeout(r, 20))))
    expect(theChart()).toHaveTextContent('figures')
    expect(failed()).toBeNull()
    holdFigures(false)
    expect(failed()).toBeInTheDocument()
    expect(theChart()).toBeNull()
  })
})

// With the app's own retries (three more tries, a second or more apart, each after the client's own two), a refresh's
// read can take a minute to give up. The figures it held stop being current at its first failed try: the failed state
// shows then, while the read tries again, and a try that succeeds brings the chart back
describe('ChartCard with its read: a refresh failing, with the app’s own retries', () => {
  it('the figures in, a refresh’s first try failing: the failed state at once, as the read tries again; the try that succeeds brings the chart back', async () => {
    const { answer, refresh, fn, drawn, failed, placeholder, theChart } = readTheAppsWay()
    await answer('in')
    await waitFor(() => expect(theChart()).toHaveTextContent('figures'))
    await refresh()
    await answer('fails')
    // Still trying: the read hasn't given up, and the old line is gone already
    await waitFor(() => expect(failed()).toBeInTheDocument())
    expect(drawn()).toEqual({ fetching: true, failures: 1 })
    expect(theChart()).toBeNull()
    expect(placeholder()).toBeNull()
    // The next try, a second later, succeeds
    await answer('in', 'new figures')
    expect(fn).toHaveBeenCalledTimes(3)
    await waitFor(() => expect(theChart()).toHaveTextContent('new figures'))
    expect(failed()).toBeNull()
  })

  it('a first load whose first try fails keeps its placeholder while the read tries again', async () => {
    const { answer, drawn, failed, placeholder, theChart } = readTheAppsWay()
    await answer('fails')
    await waitFor(() => expect(drawn()?.failures).toBe(1))
    expect(placeholder()).not.toBeNull()
    expect(failed()).toBeNull()
    await answer('in')
    await waitFor(() => expect(theChart()).toHaveTextContent('figures'))
  })
})
