import { useEffect, useLayoutEffect, useRef, useSyncExternalStore, type RefObject } from 'react'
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

/**
 * sonner's own hotkey, Alt+T, which puts focus on the toasts and holds them, even once focus has left them, until
 * Escape with focus in them, a pointer leaving them, or all but one of them going. Kept as one array: given none,
 * sonner makes a new one each time it draws, and adds its key listener again each time, after the page's own.
 */
const HOTKEY = ['altKey', 'KeyT']

/**
 * Escape with focus in the toasts (after Alt+T, or Tab to a toast or its Undo) is theirs: sonner lets go of them if
 * Alt+T held them, so each goes when its time is up, and focus goes back where it was before it came to them. Nothing
 * else acts on it: it's marked taken (defaultPrevented) at the window, before any listener on the page sees it,
 * whatever order they were added in, and a page's own Escape leaves a key something nearer took (the drill panel
 * stays open). Focus moves only once the key has passed every listener on the page, as sonner's own lets the toasts
 * go only while focus is still in them. sonner lets go only for the Escape key itself (its code), so a key remapped
 * to Escape moves focus back but leaves them held.
 *
 * Where focus was is noted here as it comes to them. sonner notes it too, and puts focus back there as focus leaves
 * them, but its note goes stale once a toast goes with focus on it: focus drops to the page with no blur, sonner never
 * hears it left, and later puts focus back on what had it before that toast, wherever focus came from since.
 */
function takeEscape(region: RefObject<HTMLElement>): () => void {
  const inToasts = (el: EventTarget | null): el is Element =>
    el instanceof Element && !!region.current?.contains(el) && el.closest('[data-sonner-toaster]') != null
  // What had focus just before it came to the toasts
  let back: HTMLElement | null = null
  const noteBack = (e: FocusEvent) => {
    if (!inToasts(e.target) || inToasts(e.relatedTarget)) return
    back = e.relatedTarget instanceof HTMLElement ? e.relatedTarget : null
  }
  let taken: KeyboardEvent | null = null
  const take = (e: KeyboardEvent) => {
    if (e.key !== 'Escape' || e.defaultPrevented || !inToasts(document.activeElement)) return
    e.preventDefault()
    taken = e
  }
  const giveBack = (e: KeyboardEvent) => {
    if (e !== taken) return
    taken = null
    const focused = document.activeElement
    if (!(focused instanceof HTMLElement) || !inToasts(focused)) return
    // sonner puts focus back on what it noted as focus leaves them; where its note is stale, this one wins
    focused.blur()
    if (back?.isConnected && document.activeElement !== back) back.focus({ preventScroll: true })
  }
  window.addEventListener('focusin', noteBack, true)
  window.addEventListener('keydown', take, true)
  window.addEventListener('keydown', giveBack)
  return () => {
    window.removeEventListener('focusin', noteBack, true)
    window.removeEventListener('keydown', take, true)
    window.removeEventListener('keydown', giveBack)
  }
}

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
 * Keeps the app's toasts clear of a panel at the window's bottom right while the calling component is mounted, and
 * `keeping` (a panel that stays in the page closed, as the chat does, keeps it while it's open): they sit `right` px
 * further left and `bottom` px higher than their usual place. A toast there would cover the panel's footer under the
 * pointer that just used one of its buttons ("Link copied" after Copy link), and pause there while hovered. Nothing
 * changes for any other page: without a panel, the toasts keep their place.
 */
export function useToastRoom(right: number, bottom: number, keeping = true) {
  useLayoutEffect(() => (keeping ? keep({ right, bottom }) : undefined), [right, bottom, keeping])
}

/** The app's toasts: bottom right, clear of a panel that keeps room there (useToastRoom), in the app's light or dark. */
export function Toasts() {
  const clear = useSyncExternalStore(subscribe, () => room, () => null)
  // sonner's region, "Notifications alt+T", around the list of toasts
  const region = useRef<HTMLElement>(null)
  useEffect(() => takeEscape(region), [])
  return (
    // No theme: the tokens follow the app's light or dark (.dark on <html>), and sonner's theme only picks its own
    // colours. Its dark one would still paint a toast's detail #e8e8e8 over the tokens, so the detail would vanish
    // on the dark page's light toast
    <Toaster
      ref={region}
      hotkey={HOTKEY}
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
