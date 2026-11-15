import { afterEach, describe, it, expect, vi } from 'vitest'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { toast } from 'sonner'
import { ThemeProvider } from '@/contexts/ThemeContext'
import { toastDone, toastFailed } from '../toast'
import { Toasts } from '../Toasts'

// The app's toasts are the design system's toast, in the tooltip's tokens (--tip, --tip-text): a dark toast on the
// light page and a light one on the dark page, an error like any other. sonner's own look (its white or black toast,
// red errors, type icons, button chips) never shows, in either theme.

/** The design system's toast: tokens, 8 px corners, 10/12 px padding, 13 px, gap 12 px, centred, the floating shadow. */
const DESIGN_SYSTEM_TOAST = [
  'bg-[var(--tip)]',
  'text-[var(--tip-text)]',
  'rounded-lg',
  'px-3',
  'py-2.5',
  'text-[13px]',
  'shadow-pop',
  'gap-3',
  'items-center',
]

function renderToasts() {
  return render(
    <ThemeProvider>
      <Toasts />
    </ThemeProvider>,
  )
}

/** Puts up a toast and gives it back: the toast whose words are `text`. */
async function shown(show: () => void, text: string) {
  act(() => {
    show()
  })
  const words = await screen.findByText(text)
  return words.closest<HTMLElement>('[data-sonner-toast]') as HTMLElement
}

/**
 * The colours, borders, padding, shadows and width sonner's own stylesheet gives an element: none when the tokens
 * draw it. sonner puts its stylesheet in the page as it loads; the app's own CSS isn't loaded in these tests.
 */
function sonnerLook(el: Element): string[] {
  const found: string[] = []
  for (const sheet of Array.from(document.styleSheets)) {
    for (const rule of Array.from(sheet.cssRules)) {
      if (!('selectorText' in rule)) continue
      const style = rule as CSSStyleRule
      let matches = false
      try {
        matches = el.matches(style.selectorText)
      } catch {
        // A selector jsdom can't read
      }
      if (!matches) continue
      for (const prop of ['color', 'background', 'background-color', 'border', 'border-color', 'padding', 'box-shadow', 'width']) {
        const value = style.style.getPropertyValue(prop)
        if (value) found.push(`${style.selectorText} { ${prop}: ${value} }`)
      }
    }
  }
  return found
}

/** The app's own choice of light or dark, as Settings keeps it. */
function chooseTheme(theme: 'light' | 'dark') {
  localStorage.setItem('agenttel_theme', theme)
}

afterEach(() => {
  act(() => {
    toast.dismiss()
  })
  document.documentElement.classList.remove('dark')
})

describe.each(['light', 'dark'] as const)('Toasts, in the app’s %s theme', theme => {
  it('are the design system’s toast, with none of sonner’s own look', async () => {
    chooseTheme(theme)
    renderToasts()
    const el = await shown(() => toastDone('Link copied'), 'Link copied')
    // The tokens are the theme's: .dark on <html> gives the dark ones
    expect(document.documentElement.classList.contains('dark')).toBe(theme === 'dark')
    expect(el.className.split(' ')).toEqual(expect.arrayContaining(DESIGN_SYSTEM_TOAST))
    expect(el).toHaveAttribute('data-styled', 'false')
    for (const part of [el, ...Array.from(el.querySelectorAll('*'))]) expect(sonnerLook(part)).toEqual([])
  })

  it('an error is the same toast: no red, no icon', async () => {
    chooseTheme(theme)
    renderToasts()
    const done = await shown(() => toastDone('Link copied'), 'Link copied')
    const failed = await shown(() => toastFailed("Couldn't copy the link"), "Couldn't copy the link")
    expect(failed).toHaveAttribute('data-type', 'error')
    expect(failed.className).toBe(done.className)
    expect(failed).not.toHaveAttribute('data-rich-colors', 'true')
    expect(failed.querySelector('[data-icon]')).toBeNull()
    for (const part of [failed, ...Array.from(failed.querySelectorAll('*'))]) expect(sonnerLook(part)).toEqual([])
  })

  it('a detail reads in the toast’s own colour', async () => {
    chooseTheme(theme)
    renderToasts()
    const el = await shown(() => toastFailed('Couldn’t copy the Markdown', 'Your browser blocked the clipboard.'), 'Couldn’t copy the Markdown')
    const detail = el.querySelector('[data-description]') as HTMLElement
    expect(detail).toHaveTextContent('Your browser blocked the clipboard.')
    // sonner's dark theme gave it #e8e8e8, gone on the dark page's light toast, and its light look #3f3f3f
    expect(sonnerLook(detail)).toEqual([])
  })

  it('have no close button, of any kind the app puts up, as the design system draws them', async () => {
    chooseTheme(theme)
    renderToasts()
    const kinds: [string, () => void][] = [
      ['Link copied', () => toastDone('Link copied')],
      ['Accepted 2 SLOs for checkout', () => toastDone('Accepted 2 SLOs for checkout', { undo: () => {} })],
      ['Couldn’t copy the Markdown', () => toastFailed('Couldn’t copy the Markdown', 'Your browser blocked the clipboard.')],
      ['Password changed', () => toast.success('Password changed')],
      ['Still trying. Last Test will show how it went.', () => toast.info('Still trying. Last Test will show how it went.')],
    ]
    for (const [text, show] of kinds) {
      const el = await shown(show, text)
      expect(el.querySelector('[data-close-button]')).toBeNull()
      // Undo is the only button a toast has
      expect(Array.from(el.querySelectorAll('button'), b => b.textContent)).toEqual(text.startsWith('Accepted') ? ['Undo'] : [])
    }
    expect(screen.queryByRole('button', { name: 'Close toast' })).toBeNull()
  })
})

describe('Toasts', () => {
  it('have no type icon for a success either', async () => {
    renderToasts()
    const el = await shown(() => toast.success('Password changed'), 'Password changed')
    expect(el.querySelector('[data-icon]')).toBeNull()
    expect(el.querySelector('svg')).toBeNull()
  })

  it('draw Undo as the design system’s action: no chrome, 600, underlined 2 px under the words', async () => {
    renderToasts()
    await shown(() => toastDone('Accepted 2 SLOs for checkout', { undo: () => {} }), 'Accepted 2 SLOs for checkout')
    const undo = screen.getByRole('button', { name: 'Undo' })
    expect(undo.className.split(' ')).toEqual(expect.arrayContaining(['font-semibold', 'underline', 'underline-offset-2']))
    // No colour or background of its own: it takes the toast's
    expect(undo.className).not.toMatch(/\b(bg|text)-\[/)
    expect(sonnerLook(undo)).toEqual([])
  })

  it('are as wide as their words, as the design system draws them', async () => {
    renderToasts()
    const el = await shown(() => toastDone('Link copied'), 'Link copied')
    // sonner's own look made every toast 356 px (its --width); nothing gives one a width now
    expect(el.className).not.toMatch(/(^|\s)(min-)?w-/)
    expect(sonnerLook(el)).toEqual([])
  })

  it('never fold: an older toast shows in full above the newest, with nothing hovered', async () => {
    renderToasts()
    await shown(() => toastDone('Link copied'), 'Link copied')
    const front = await shown(() => toastFailed("Couldn't copy the link"), "Couldn't copy the link")
    const behind = screen.getByText('Link copied').closest('[data-sonner-toast]') as HTMLElement
    expect(front).toHaveAttribute('data-front', 'true')
    expect(behind).toHaveAttribute('data-front', 'false')
    // sonner laid them out one above the other only while hovered, and folded them behind the newest otherwise
    await waitFor(() => expect(behind).toHaveAttribute('data-expanded', 'true'))
  })

  it('stack 8 px apart, as the design system’s toast host does', async () => {
    renderToasts()
    await shown(() => toastDone('Link copied'), 'Link copied')
    const toaster = document.querySelector('[data-sonner-toaster]') as HTMLElement
    // sonner's own gap is 14 px
    expect(toaster.style.getPropertyValue('--gap')).toBe('8px')
  })

  it('show keyboard focus in rings that read in both themes, the toast keeping its shadow', async () => {
    renderToasts()
    const el = await shown(() => toastDone('Accepted 2 SLOs for checkout', { undo: () => {} }), 'Accepted 2 SLOs for checkout')
    const ring = ['focus-visible:outline', 'focus-visible:outline-2']
    // The toast: the app's accent ring, 2 px out, over the floating shadow, not sonner's grey ring in its place
    expect(el.className.split(' ')).toEqual(
      expect.arrayContaining([...ring, 'focus-visible:outline-offset-2', 'focus-visible:outline-accent', '[&[data-sonner-toast]:focus-visible]:shadow-pop']),
    )
    // Undo, inside the toast: the toast's text colour (the accent is 2.18:1 on the dark theme's light toast)
    const undo = screen.getByRole('button', { name: 'Undo' })
    expect(undo.className.split(' ')).toEqual(expect.arrayContaining([...ring, 'focus-visible:outline-offset-2', 'focus-visible:outline-current']))
  })
})

describe('Toasts and the keyboard', () => {
  // sonner's Alt+T puts focus on the toasts and holds them. Escape with focus in them is theirs: they go when their
  // time is up, focus goes back where it was, and nothing on the page acts on it (the drill panel stays open)

  /** A page with a button before the toasts in tab order. */
  const page = () =>
    render(
      <ThemeProvider>
        <button type="button">Copy link</button>
        <Toasts />
      </ThemeProvider>,
    )
  /** Puts up a toast while the clock is the test's own: sonner adds it on the next tick. */
  const showNow = async (show: () => void) => {
    act(() => {
      show()
    })
    await act(() => vi.advanceTimersByTimeAsync(0))
  }
  const list = () => document.querySelector<HTMLElement>('[data-sonner-toaster]')
  // The test's own clock, which runs on by itself too: user-event waits a tick after each key
  const startClock = () => vi.useFakeTimers({ shouldAdvanceTime: true })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('add sonner’s key listener once, however often they draw, and keep its region’s name', async () => {
    const add = vi.spyOn(document, 'addEventListener')
    page()
    await shown(() => toastDone('Link copied'), 'Link copied')
    await shown(() => toastFailed("Couldn't copy the link"), "Couldn't copy the link")
    // sonner made a new hotkey each time it drew, and added its listener again with it: after the page's own
    expect(add.mock.calls.filter(([type]) => type === 'keydown')).toHaveLength(1)
    expect(screen.getByRole('region', { name: 'Notifications alt+T' })).toBeInTheDocument()
  })

  it('Escape after Alt+T lets them go when their time is up, and puts focus back where it was', async () => {
    startClock()
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
    page()
    const before = screen.getByRole('button', { name: 'Copy link' })
    before.focus()
    await showNow(() => toastDone('Link copied'))
    await user.keyboard('{Alt>}t{/Alt}')
    expect(list()).toHaveFocus()
    // Held while focus is on them, long past their 4 s
    await act(() => vi.advanceTimersByTimeAsync(10_000))
    expect(screen.getByText('Link copied')).toBeInTheDocument()
    await user.keyboard('{Escape}')
    expect(before).toHaveFocus()
    await act(() => vi.advanceTimersByTimeAsync(3_500))
    expect(screen.getByText('Link copied')).toBeInTheDocument()
    await act(() => vi.advanceTimersByTimeAsync(1_000))
    expect(screen.queryByText('Link copied')).toBeNull()
  })

  it('Escape on a toast’s Undo, reached with Tab, puts focus back where it was and leaves the toast its time', async () => {
    startClock()
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
    const undo = vi.fn()
    page()
    await showNow(() => toastDone('Accepted 2 SLOs for checkout', { undo }))
    const before = screen.getByRole('button', { name: 'Copy link' })
    before.focus()
    // The toast, then its Undo
    await user.tab()
    await user.tab()
    expect(screen.getByRole('button', { name: 'Undo' })).toHaveFocus()
    await user.keyboard('{Escape}')
    expect(before).toHaveFocus()
    expect(undo).not.toHaveBeenCalled()
    await act(() => vi.advanceTimersByTimeAsync(8_500))
    expect(screen.queryByText('Accepted 2 SLOs for checkout')).toBeNull()
  })

  it('Escape puts focus back where it was this time, after a toast went with focus on it', async () => {
    startClock()
    const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
    render(
      <ThemeProvider>
        <button type="button">Copy link</button>
        <Toasts />
        <button type="button">Earlier</button>
      </ThemeProvider>,
    )
    const earlier = screen.getByRole('button', { name: 'Earlier' })
    earlier.focus()
    await showNow(() => toastDone('Link copied'))
    await act(() => vi.advanceTimersByTimeAsync(2_000))
    await showNow(() => toastFailed("Couldn't copy the link"))
    // Back from Earlier onto the older toast, which goes on its 4 s with focus on it: focus drops to the page
    await user.tab({ shift: true })
    expect(screen.getByText('Link copied').closest('[data-sonner-toast]')).toHaveFocus()
    await act(() => vi.advanceTimersByTimeAsync(2_500))
    expect(screen.queryByText('Link copied')).toBeNull()
    expect(document.body).toHaveFocus()
    // Then on from Copy link: Escape puts focus back there, not on Earlier
    const copy = screen.getByRole('button', { name: 'Copy link' })
    copy.focus()
    await user.keyboard('{Alt>}t{/Alt}')
    expect(list()).toHaveFocus()
    await user.keyboard('{Escape}')
    expect(copy).toHaveFocus()
  })

  it('Escape in them is taken for the page, whenever its listeners were added; anywhere else it is the page’s', async () => {
    const seen: string[] = []
    const stopListening = new AbortController()
    const listen = (name: string, capture: boolean) => {
      const onKeyDown = (e: KeyboardEvent) => {
        if (e.key === 'Escape') seen.push(`${name}: ${e.defaultPrevented ? 'taken' : 'not taken'}`)
      }
      document.addEventListener('keydown', onKeyDown, { capture, signal: stopListening.signal })
    }
    try {
      // Before the toasts are drawn, as a page drawn first adds them, and after
      listen('before, capturing', true)
      listen('before', false)
      const user = userEvent.setup()
      page()
      listen('after', false)
      await shown(() => toastDone('Link copied'), 'Link copied')
      screen.getByRole('button', { name: 'Copy link' }).focus()
      await user.keyboard('{Escape}')
      expect(seen).toEqual(['before, capturing: not taken', 'before: not taken', 'after: not taken'])
      seen.length = 0
      await user.keyboard('{Alt>}t{/Alt}')
      expect(list()).toHaveFocus()
      await user.keyboard('{Escape}')
      expect(seen).toEqual(['before, capturing: taken', 'before: taken', 'after: taken'])
    } finally {
      stopListening.abort()
    }
  })
})
