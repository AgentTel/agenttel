import * as RadixTooltip from '@radix-ui/react-tooltip'
import { isValidElement, type FocusEvent as ReactFocusEvent, type ReactNode } from 'react'

export interface TooltipProps {
  content: string
  children: ReactNode
  side?: 'top' | 'right' | 'bottom' | 'left'
  delayDuration?: number
}

export function TooltipProvider({ children }: { children: ReactNode }) {
  return <RadixTooltip.Provider delayDuration={300}>{children}</RadixTooltip.Provider>
}

/**
 * The trigger's name as its own props give it: its aria-label, or with none its text when that's all it holds.
 * Undefined when its props don't say: named by aria-labelledby, or holding more than one string.
 */
function nameInProps(trigger: ReactNode): string | undefined {
  if (!isValidElement<{ 'aria-label'?: string; 'aria-labelledby'?: string; children?: ReactNode }>(trigger)) return undefined
  const { 'aria-label': label, 'aria-labelledby': labelledBy, children } = trigger.props
  if (labelledBy) return undefined
  if (label) return label
  return typeof children === 'string' ? children : undefined
}

// A letter or a digit: two side by side are one word
const inWord = (c: string | undefined) => c !== undefined && /[\p{L}\p{N}]/u.test(c)

/**
 * Whether `name` already says `text`: holds it as whole words, neither end inside a longer word. "Decisions 1"
 * says "Decisions" and "Theme: System theme. Click to cycle." says "System theme"; "Unlock" doesn't say "lock".
 * Case and spacing count, as written: no trimming or case folding.
 */
function says(name: string, text: string): boolean {
  if (!text) return false
  for (let at = name.indexOf(text); at !== -1; at = name.indexOf(text, at + 1)) {
    const startsWord = !(inWord(name[at - 1]) && inWord(text[0]))
    const endsWord = !(inWord(text[text.length - 1]) && inWord(name[at + text.length]))
    if (startsWord && endsWord) return true
  }
  return false
}

/**
 * Whether the focused element draws the focus ring, as the browser decides it (:focus-visible). Where the selector
 * isn't known it throws, and the focus counts as one with the ring, so it opens the tooltip as it always did.
 */
function ringShows(el: Element): boolean {
  try {
    return el.matches(':focus-visible')
  } catch {
    return true
  }
}

/**
 * Radix opens the tooltip on any focus; here only a focus that draws the ring opens it, so the two show together. A
 * keyboard's focus shows both and a click's neither. A focus a script moves (a dialog giving focus back as it closes)
 * shows the tooltip exactly when it draws the ring: the browser's choice, or the one the script asks for with focus()'s
 * focusVisible. Marking the event taken (preventDefault) is how Radix's handler, which runs after this one, is skipped;
 * the trigger's own handlers have run by then. Hover, Escape and touch are Radix's, as before.
 */
function openOnRingOnly(e: ReactFocusEvent<HTMLElement>) {
  if (!ringShows(e.target)) e.preventDefault()
}

export function Tooltip({ content, children, side = 'top', delayDuration = 300 }: TooltipProps) {
  // While it's open, Radix describes the trigger by the tooltip (aria-describedby). When the trigger's name already
  // says the tooltip's text (the same string, or that and more: "Decisions 1" with "Decisions"), that says it
  // twice, so the description is left off: Radix sets it before the props given to Trigger, and an undefined one
  // there takes its place. Every other tooltip keeps it, as does one whose name its props don't give.
  const name = nameInProps(children)
  const saidByName = name !== undefined && says(name, content)
  return (
    <RadixTooltip.Root delayDuration={delayDuration}>
      <RadixTooltip.Trigger asChild onFocus={openOnRingOnly} {...(saidByName ? { 'aria-describedby': undefined } : {})}>
        {children}
      </RadixTooltip.Trigger>
      <RadixTooltip.Portal>
        {/* Under reduced motion no animation once closed, so it's gone as focus moves on (ui/motion.ts says why) */}
        <RadixTooltip.Content
          side={side}
          sideOffset={4}
          className="z-[300] px-2.5 py-1.5 bg-[var(--tip)] text-[var(--tip-text)] text-xs rounded-md shadow-lg max-w-xs animate-fade-in motion-reduce:data-[state=closed]:animate-none"
        >
          {content}
          <RadixTooltip.Arrow className="fill-[var(--tip)]" />
        </RadixTooltip.Content>
      </RadixTooltip.Portal>
    </RadixTooltip.Root>
  )
}
