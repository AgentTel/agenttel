/** Moves focus to the element and says whether it took it: one that's gone, inert or not rendered doesn't. */
export function takesFocus(el: HTMLElement | null | undefined): boolean {
  if (!el?.isConnected) return false
  el.focus()
  return document.activeElement === el
}
