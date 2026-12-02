import { useLayoutEffect, useRef, type HTMLAttributes } from 'react'
import { useSidebar } from './SidebarContext'

/**
 * A layer under the phone drawer's overlay: the page, and the chat panel. While the drawer is open below md, it's
 * inert, out of the tab order and the screen reader's reading, so Tab goes from the top bar into the drawer and
 * reaches nothing under it. It's a disclosure, not a modal dialog: no Tab trap and no aria-modal, and the top bar
 * stays reachable, so a screen reader on a phone, with no Escape key, closes the drawer with the menu button.
 */
export function UnderDrawer(props: HTMLAttributes<HTMLDivElement>) {
  const { drawerOpen, focusMenuButton } = useSidebar()
  const ref = useRef<HTMLDivElement>(null)

  // Focus can't stay in it once it's inert: focus left here as the drawer opens (after a click that leaves focus
  // where it was, as Safari's does, or the window narrowing below md with the drawer left open) goes to the menu
  // button.
  useLayoutEffect(() => {
    if (drawerOpen && ref.current?.contains(document.activeElement)) focusMenuButton()
  }, [drawerOpen, focusMenuButton])

  return <div ref={ref} {...props} inert={drawerOpen ? '' : undefined} />
}
