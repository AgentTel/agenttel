import type { HTMLAttributes, ReactNode } from 'react'
import { cn } from '@/lib/utils'
import { useDocumentTitle } from '@/lib/pageTitle'

/**
 * Focus from Skip to content: the design system's ring after a key (2 px of accent, 2 px out), none after a pointer.
 * Tailwind's focus:outline-none otherwise, which forced colours still draw while it has focus.
 */
const FOCUS =
  'rounded-token-sm focus:outline-none focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent'

export interface PageHeadingProps extends Omit<HTMLAttributes<HTMLHeadingElement>, 'children'> {
  /** The heading's words, which title the tab too: "Decisions · AgentTel". */
  text: string
  /** What it shows, where that's more than its words (a service's name with its tier); its words by default. */
  children?: ReactNode
}

/**
 * A page's own heading, its one h1: the tab's title is its words (WCAG 2.4.2 Page Titled), and Skip to content puts
 * focus here (WCAG 2.4.1 Bypass Blocks). Never a Tab stop (tabIndex -1): it takes focus from a script only.
 */
export function PageHeading({ text, children, className, ...rest }: PageHeadingProps) {
  useDocumentTitle(text)
  return (
    <h1 tabIndex={-1} className={cn(FOCUS, className)} {...rest}>
      {children ?? text}
    </h1>
  )
}
