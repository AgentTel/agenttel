import { useLayoutEffect, useSyncExternalStore } from 'react'
import { Toaster, type ToastClassnames } from 'sonner'

/** sonner's own margins from the window's edges: 24 px, and 16 px where it lays toasts out for a phone (600 px). */
const MARGIN = 24
const PHONE_MARGIN = 16
/**
 * The space between toasts up at once, the design system's 8 px (sonner's is 14). They never fold behind the newest
 * (`expand`): each shows in full, one above the other, as wide as its words, their right edges lined up. That's three
 * at most, sonner's own `visibleToasts`: a fourth, the oldest, is hidden until a newer one goes, or its time is up.
 */
const GAP = 8

/** A focus ring in the toast's own text colour, which reads on the toast in both themes: for what sits inside it. */
const RING_ON_TOAST = 'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-current'

/**
 * The design system's toast, in the tooltip's tokens: dark on the light page, light on the dark one, as wide as its
 * words. 8 px corners, 10/12 px padding, 13 px, the floating shadow; its action (Undo) a plain underlined word, and
 * no close button, as the design system draws none: a toast goes when its time is up, or on its Undo or a swipe. An
 * error looks like any other toast, with no red and no icon: red means SLO status. These classes are all of its look
 * (sonner's own is off, `unstyled`); sonner still places, stacks and times the toasts.
 */
const TOAST: ToastClassnames = {
  toast:
    'flex items-center gap-3 rounded-lg bg-[var(--tip)] px-3 py-2.5 font-sans text-[13px] text-[var(--tip-text)] shadow-pop ' +
    // Keyboard focus: the app's accent ring, over the toast's own shadow, where sonner would put its grey ring
    'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent ' +
    '[&[data-sonner-toast]:focus-visible]:shadow-pop',
  content: 'flex flex-col gap-0.5',
  description: 'leading-[1.4]',
  // Right after the words, the design system's 12 px on; at the end of a phone's full-width toast
  actionButton: `ml-auto shrink-0 font-semibold underline underline-offset-2 ${RING_ON_TOAST}`,
}

/** No type icons: a toast says what happened in words, whatever its type. */
const NO_ICONS = { success: null, info: null, warning: null, error: null }
const OPTIONS = { unstyled: true, classNames: TOAST }

/** Room a panel keeps clear of the toasts while it's open, in px past their margins from the window's right and bottom. */
interface ToastRoom {
  right: number
  bottom: number
}

// The room kept, by whichever panel asked last: one is open at a time
let room: ToastRoom | null = null
let owner: symbol | null = null
const listeners = new Set<() => void>()

function emit() {
  for (const listener of listeners) listener()
}

function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

function keep(next: ToastRoom): () => void {
  const me = Symbol('toast room')
  owner = me
  room = next
  emit()
  return () => {
    if (owner !== me) return
    owner = null
    room = null
    emit()
  }
}

/**
 * Keeps the app's toasts clear of a panel at the window's bottom right while the calling component is mounted: they
 * sit `right` px further left and `bottom` px higher than their usual place. A toast there would cover the panel's
 * footer under the pointer that just used one of its buttons ("Link copied" after Copy link), and pause there while
 * hovered. Nothing changes for any other page: without a panel, the toasts keep their place.
 */
export function useToastRoom(right: number, bottom: number) {
  useLayoutEffect(() => keep({ right, bottom }), [right, bottom])
}

/** The app's toasts: bottom right, clear of a panel that keeps room there (useToastRoom), in the app's light or dark. */
export function Toasts() {
  const clear = useSyncExternalStore(subscribe, () => room, () => null)
  return (
    // No theme: the tokens follow the app's light or dark (.dark on <html>), and sonner's theme only picks its own
    // colours. Its dark one would still paint a toast's detail #e8e8e8 over the tokens, so the detail would vanish
    // on the dark page's light toast
    <Toaster
      position="bottom-right"
      expand
      gap={GAP}
      icons={NO_ICONS}
      toastOptions={OPTIONS}
      offset={clear ? { right: MARGIN + clear.right, bottom: MARGIN + clear.bottom } : undefined}
      mobileOffset={clear ? { bottom: PHONE_MARGIN + clear.bottom } : undefined}
    />
  )
}
