import { afterEach, describe, it, expect } from 'vitest'
import { act, render, waitFor } from '@testing-library/react'
import { toast } from 'sonner'
import { ThemeProvider } from '@/contexts/ThemeContext'
import { toastDone, toastFailed } from '../toast'
import { Toasts } from '../Toasts'

// The app's toasts are light or dark as the app is, which can differ from the system's. sonner's own default is
// light: a white toast on the dark page.

const realMatchMedia = window.matchMedia

/** A system that asks for dark, or for light. */
function systemDark(dark: boolean) {
  window.matchMedia = (query: string) =>
    ({
      matches: dark && query === '(prefers-color-scheme: dark)',
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    }) as MediaQueryList
}

function renderToasts() {
  return render(
    <ThemeProvider>
      <Toasts />
    </ThemeProvider>,
  )
}

/** Puts up a toast and gives back the toasts' list, which sonner draws only while one is up. */
async function toaster(show: () => void = () => toastDone('Link copied')) {
  act(() => {
    show()
  })
  return waitFor(() => {
    const found = document.querySelector<HTMLElement>('[data-sonner-toaster]')
    expect(found).not.toBeNull()
    return found as HTMLElement
  })
}

afterEach(() => {
  act(() => {
    toast.dismiss()
  })
  window.matchMedia = realMatchMedia
  document.documentElement.classList.remove('dark')
})

describe('Toasts', () => {
  it('are dark when the app is', async () => {
    localStorage.setItem('agenttel_theme', 'dark')
    renderToasts()
    expect((await toaster()).dataset.sonnerTheme).toBe('dark')
  })

  it('are light when the app is, on a system that asks for dark', async () => {
    systemDark(true)
    localStorage.setItem('agenttel_theme', 'light')
    renderToasts()
    expect((await toaster()).dataset.sonnerTheme).toBe('light')
  })

  it('follow the system along with the app', async () => {
    systemDark(true)
    renderToasts()
    expect((await toaster()).dataset.sonnerTheme).toBe('dark')
  })

  it('an error keeps its own colours in the dark', async () => {
    localStorage.setItem('agenttel_theme', 'dark')
    renderToasts()
    const el = await toaster(() => toastFailed("Couldn't copy the link"))
    expect(el.dataset.sonnerTheme).toBe('dark')
    const error = el.querySelector<HTMLElement>('[data-sonner-toast][data-type="error"]')
    expect(error).toHaveAttribute('data-rich-colors', 'true')
    expect(error).toHaveTextContent("Couldn't copy the link")
  })
})
