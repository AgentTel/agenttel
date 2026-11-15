import { useLayoutEffect, useSyncExternalStore } from 'react'
import { Toaster } from 'sonner'
import { useTheme } from '@/contexts/ThemeContext'

/** sonner's own margins from the window's edges: 24 px, and 16 px where it lays toasts out for a phone (600 px). */
const MARGIN = 24
const PHONE_MARGIN = 16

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

/** The app's toasts: bottom right, clear of a panel that keeps room there (useToastRoom), light or dark as the app is. */
export function Toasts() {
  // The app's own light or dark, which can differ from the system's: sonner's own default is light, white on a dark page
  const { resolvedTheme } = useTheme()
  const clear = useSyncExternalStore(subscribe, () => room, () => null)
  return (
    <Toaster
      theme={resolvedTheme}
      position="bottom-right"
      richColors
      closeButton
      offset={clear ? { right: MARGIN + clear.right, bottom: MARGIN + clear.bottom } : undefined}
      mobileOffset={clear ? { bottom: PHONE_MARGIN + clear.bottom } : undefined}
    />
  )
}
