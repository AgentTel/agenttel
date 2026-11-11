import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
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
})
