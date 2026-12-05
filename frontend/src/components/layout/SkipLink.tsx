import type { MouseEvent } from 'react'
import { buttonClassName } from '@/ui/Button'
import { cn } from '@/lib/utils'

/** The page's own region, App's <main>: where Skip to content goes. */
export const MAIN_CONTENT_ID = 'main-content'

/**
 * Hidden (sr-only, so still read out) until it has focus; then, over the top bar at its top left, centred in its height
 * (the bar 40 px, the button 32 px).
 */
const PLACE = 'fixed left-2 top-1 z-[60] [&:not(:focus)]:sr-only'

/**
 * Skip to content: the first Tab stop on every signed-in page, past the top bar and the sidebar to the page's own
 * heading (WCAG 2.4.1 Bypass Blocks, technique G1: a link at the top of the page to its main content). A link to the
 * page's main landmark, styled as the design system's secondary button with its ring. Enter puts focus on the page's h1
 * (PageHeading, never a Tab stop), so a screen reader reads the page's name and the next Tab goes on from there. A page
 * with no heading yet, still loading, gets focus on its main region, focusable for as long as it has focus. Focus moves
 * by script, so the URL keeps no #fragment.
 */
export function SkipLink() {
  const skip = (e: MouseEvent<HTMLAnchorElement>) => {
    const main = document.getElementById(MAIN_CONTENT_ID)
    if (!main) return
    e.preventDefault()
    focusOn(main.querySelector<HTMLElement>('h1') ?? main)
  }
  return (
    <a href={`#${MAIN_CONTENT_ID}`} onClick={skip} className={cn(buttonClassName('secondary'), PLACE)}>
      Skip to content
    </a>
  )
}

/** Focus on the element; one that can't take it can while it has it (tabindex -1, never a Tab stop), then not. */
function focusOn(el: HTMLElement) {
  if (!el.hasAttribute('tabindex')) {
    el.setAttribute('tabindex', '-1')
    el.addEventListener('blur', () => el.removeAttribute('tabindex'), { once: true })
  }
  el.focus()
}
