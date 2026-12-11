import type { HTMLAttributes, ReactNode } from 'react'
import { cn } from '@/lib/utils'
import { useDocumentTitle } from '@/lib/pageTitle'

/**
 * Focus from Skip to content: the design system's ring after a key (2 px of accent, 2 px out), none after a pointer.
 * Tailwind's focus:outline-none otherwise, which forced colours still draw while it has focus. No transition, so the
 * ring is drawn whole at once: with reduced motion every property eases over 0.01 ms (styles/index.css), and WebKit (as
 * Playwright runs it) can hold the first focus ring a page moves by script at the outline's starting values, 3 px of
 * the text's colour, for seconds.
 */
const FOCUS =
  'rounded-token-sm transition-none focus:outline-none focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent'

/**
 * The ring goes around the heading's words, not the whole column: the box as wide as they are, and never wider than the
 * column, where they wrap. Their place doesn't change: a heading centred in its line (text-center) needs mx-auto too.
 */
const FITS = 'w-fit max-w-full'

export interface PageHeadingProps extends Omit<HTMLAttributes<HTMLHeadingElement>, 'children'> {
  /** The heading's words, which title the tab too: "Decisions · AgentTel". */
  text: string
  /** The part of the app the page is in, named in the tab's title as its breadcrumb names it: "General · Settings · AgentTel". */
  within?: string
  /** What it shows, where that's more than its words (a service's name with its tier); its words by default. */
  children?: ReactNode
  /** Read out and never shown (sr-only), as Home's is: its 1 px box, which draws no ring. */
  visuallyHidden?: boolean
}

/**
 * A page's own heading, its one h1: the tab's title is its words (WCAG 2.4.2 Page Titled), and Skip to content puts
 * focus here (WCAG 2.4.1 Bypass Blocks). It has no tabindex of its own, so a click on it leaves focus where it was:
 * Skip to content makes it focusable (tabindex -1) only while it has focus, never a Tab stop.
 */
export function PageHeading({ text, within, children, visuallyHidden, className, ...rest }: PageHeadingProps) {
  useDocumentTitle(text, within)
  return (
    <h1 className={cn(FOCUS, visuallyHidden ? 'sr-only' : FITS, className)} {...rest}>
      {children ?? text}
    </h1>
  )
}
