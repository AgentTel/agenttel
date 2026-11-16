import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { ReactElement } from 'react'
import { fireEvent, screen } from '@testing-library/react'
import { render } from '../../test/utils'
import { Tooltip } from '../Tooltip'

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
    fireEvent.focus(screen.getByRole('button', { name: 'Theme' }))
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
    fireEvent.focus(button)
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
})
