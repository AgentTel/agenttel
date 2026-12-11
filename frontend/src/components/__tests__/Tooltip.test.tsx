import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ReactElement } from 'react'
import { act, fireEvent, screen, waitFor } from '@testing-library/react'
import { render } from '../../test/utils'
import { modelFocusVisible } from '../../test/focusVisible'
import { Tooltip } from '../Tooltip'

// How these tests drive :focus-visible. jsdom matches it on whatever has focus, so focus() alone stands for a focus
// that draws the ring. For one that doesn't, modelFocusVisible() puts in a browser's rule for the rest of the test:
// focus({ focusVisible }) as told, and a focus after a pointer press without the ring.
describe('Tooltip', () => {
  beforeEach(() => {
    // Radix places the tooltip with floating-ui, which measures with ResizeObserver; jsdom has none
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  async function open() {
    render(
      <Tooltip content="System theme" delayDuration={0}>
        <button type="button">Theme</button>
      </Tooltip>,
    )
    const button = screen.getByRole('button', { name: 'Theme' })
    act(() => button.focus())
    // The tooltip's words for screen readers sit inside the box that shows them
    return (await screen.findByRole('tooltip')).parentElement as HTMLElement
  }

  it('draws its box and arrow in the tooltip tokens, so dark mode gives dark words on light', async () => {
    const box = await open()
    expect(box).toHaveTextContent('System theme')
    expect(box.className).toContain('bg-[var(--tip)]')
    expect(box.className).toContain('text-[var(--tip-text)]')
    // --color-surface-900 is the text colour, light in dark mode, and the words were white on it
    expect(box.className).not.toContain('bg-surface-900')
    expect(box.className).not.toContain('text-white')
    const arrow = box.querySelector('svg')!
    expect(arrow.getAttribute('class')).toContain('fill-[var(--tip)]')
    expect(arrow.getAttribute('class')).not.toContain('fill-surface-900')
  })

  // While it's open, the tooltip describes its trigger, unless the trigger's name already says its text: then a
  // screen reader would say it twice
  async function openOn(trigger: ReactElement, content: string, before?: ReactElement) {
    render(<>{before}<Tooltip content={content} delayDuration={0}>{trigger}</Tooltip></>)
    const button = screen.getByRole('button')
    act(() => button.focus())
    expect(await screen.findByRole('tooltip')).toHaveTextContent(content)
    return button
  }

  it.each([
    ['is the name the trigger has by its aria-label', <button type="button" aria-label="Ask Agent"><svg /></button>, 'Ask Agent', 'Ask Agent'],
    ['is the name the trigger has by its text', <button type="button">Ask Agent</button>, 'Ask Agent', 'Ask Agent'],
    // The top bar's theme button, and a collapsed sidebar link named with its count
    ['is in the name, with more round it', <button type="button" aria-label="Theme: System theme. Click to cycle."><svg /></button>, 'System theme', 'Theme: System theme. Click to cycle.'],
    ['starts the name, a count after it', <button type="button" aria-label="Decisions 1"><svg /></button>, 'Decisions', 'Decisions 1'],
  ])('adds no description when its text %s', async (_, trigger, content, name) => {
    const button = await openOn(trigger, content)
    expect(button).toHaveAccessibleName(name)
    expect(button).not.toHaveAttribute('aria-describedby')
    expect(button).toHaveAccessibleDescription('')
  })

  it.each([
    ['a different text', <button type="button">Theme</button>, 'System theme'],
    // "Unlock" holds the letters of "lock", but doesn't say the word
    ['a name that holds its text only inside a longer word', <button type="button" aria-label="Unlock"><svg /></button>, 'lock'],
  ])('describes a trigger with %s by its text', async (_, trigger, content) => {
    const button = await openOn(trigger, content)
    expect(button).toHaveAccessibleDescription(content)
  })

  // aria-labelledby names it, over its aria-label: its props don't say its name, so the description stays
  it('describes a trigger named by aria-labelledby, even when its aria-label is the same text', async () => {
    const button = await openOn(
      <button type="button" aria-labelledby="tip-name" aria-label="System theme"><svg /></button>,
      'System theme',
      <span id="tip-name">Theme</span>,
    )
    expect(button).toHaveAccessibleName('Theme')
    expect(button).toHaveAccessibleDescription('System theme')
  })

  // Focus opens it only when the focus draws the ring (:focus-visible), so the two show together: a keyboard's focus
  // shows both and a click's neither, and a focus a script moves shows the tooltip exactly when it draws the ring
  describe('opens on focus only with the focus ring', () => {
    function renderTheme(onFocus?: () => void) {
      render(
        <>
          <button type="button">Elsewhere</button>
          <Tooltip content="Light mode" delayDuration={0}>
            <button type="button" aria-label="Theme" onFocus={onFocus}><svg /></button>
          </Tooltip>
        </>,
      )
      return screen.getByRole('button', { name: 'Theme' })
    }

    /** Past anything that could still open it: Radix opens on focus at once, and with no delay on hover. */
    const settle = () => act(() => new Promise(resolve => setTimeout(resolve, 50)))

    it('opens on a focus that draws the ring', async () => {
      modelFocusVisible()
      const theme = renderTheme()
      act(() => theme.focus({ focusVisible: true } as FocusOptions))
      expect(theme).toHaveFocus()
      expect(await screen.findByRole('tooltip')).toHaveTextContent('Light mode')
    })

    it('stays closed on a focus that draws no ring', async () => {
      modelFocusVisible()
      const theme = renderTheme()
      act(() => theme.focus({ focusVisible: false } as FocusOptions))
      await settle()
      expect(theme).toHaveFocus()
      expect(theme.matches(':focus-visible')).toBe(false)
      expect(screen.queryByRole('tooltip')).not.toBeInTheDocument()
      expect(theme).toHaveAttribute('data-state', 'closed')
    })

    // A script's focus that doesn't say the ring, which takes it from the input before it
    it('stays closed on a focus given back after a pointer press, and opens on one given back after a key', async () => {
      modelFocusVisible()
      const theme = renderTheme()
      const elsewhere = screen.getByRole('button', { name: 'Elsewhere' })
      fireEvent.pointerDown(elsewhere)
      act(() => elsewhere.focus())
      act(() => theme.focus())
      await settle()
      expect(theme).toHaveFocus()
      expect(screen.queryByRole('tooltip')).not.toBeInTheDocument()

      act(() => elsewhere.focus())
      fireEvent.keyDown(elsewhere, { key: 'Escape' })
      act(() => theme.focus())
      expect(await screen.findByRole('tooltip')).toHaveTextContent('Light mode')
    })

    it("still runs the trigger's own focus handler when it stays closed", async () => {
      modelFocusVisible()
      const onFocus = vi.fn()
      const theme = renderTheme(onFocus)
      act(() => theme.focus({ focusVisible: false } as FocusOptions))
      await settle()
      expect(onFocus).toHaveBeenCalledTimes(1)
      expect(screen.queryByRole('tooltip')).not.toBeInTheDocument()
    })

    it('opens on hover, as before', async () => {
      modelFocusVisible()
      const theme = renderTheme()
      fireEvent.pointerMove(theme, { pointerType: 'mouse' })
      expect(await screen.findByRole('tooltip')).toHaveTextContent('Light mode')
    })

    it('opens on hover over a trigger that has a focus with no ring', async () => {
      modelFocusVisible()
      const theme = renderTheme()
      act(() => theme.focus({ focusVisible: false } as FocusOptions))
      await settle()
      expect(screen.queryByRole('tooltip')).not.toBeInTheDocument()
      fireEvent.pointerMove(theme, { pointerType: 'mouse' })
      expect(await screen.findByRole('tooltip')).toHaveTextContent('Light mode')
    })

    it('closes with Escape, opened by focus or by hover', async () => {
      modelFocusVisible()
      const theme = renderTheme()
      act(() => theme.focus({ focusVisible: true } as FocusOptions))
      expect(await screen.findByRole('tooltip')).toBeInTheDocument()
      fireEvent.keyDown(theme, { key: 'Escape' })
      await waitFor(() => expect(screen.queryByRole('tooltip')).not.toBeInTheDocument())
      expect(theme).toHaveFocus()

      act(() => theme.blur())
      fireEvent.pointerMove(theme, { pointerType: 'mouse' })
      expect(await screen.findByRole('tooltip')).toBeInTheDocument()
      fireEvent.keyDown(document.body, { key: 'Escape' })
      await waitFor(() => expect(screen.queryByRole('tooltip')).not.toBeInTheDocument())
    })

    // A browser that doesn't know the selector throws on it: focus opens the tooltip there, as it always did
    it('opens on focus where :focus-visible is not known', async () => {
      const theme = renderTheme()
      const matches = Element.prototype.matches
      vi.spyOn(Element.prototype, 'matches').mockImplementation(function (this: Element, selectors: string) {
        if (selectors.includes(':focus-visible')) throw new SyntaxError(`'${selectors}' is not a valid selector`)
        return matches.call(this, selectors)
      })
      act(() => theme.focus())
      expect(await screen.findByRole('tooltip')).toHaveTextContent('Light mode')
      vi.restoreAllMocks()
    })
  })
})
