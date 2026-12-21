/**
 * Where a browser doesn't take focus()'s focusVisible, takesFocus marks the element with this attribute instead, for as
 * long as the ring is to show. Each :focus-visible rule in the app's CSS also matches it (postcss.config.js), the
 * design system's ring for a control with no ring of its own (styles/index.css) too: either way the ring the element
 * draws on :focus-visible, not a new one.
 */
export const RING_ATTRIBUTE = 'data-focus-visible'

/** The focus a keyboard gives, the ring showing: :focus-visible, or takesFocus's attribute where that stands in for it. */
export const FOCUS_VISIBLE = `:focus-visible, [${RING_ATTRIBUTE}]`

/**
 * Moves focus to the element and says whether it took it: one that's gone, inert or not rendered doesn't.
 *
 * `ring`, when given, says whether the element shows its focus ring there, whatever the browser's own rule for a focus a
 * script moves would say (:focus-visible's): true as after a key, false as after a pointer. That's focus()'s
 * focusVisible. A browser that doesn't know that option never reads it (a WebIDL dictionary reads only the members it
 * defines), and there the element carries RING_ATTRIBUTE instead, from just before it takes focus (so its own focus
 * handlers see the ring, as a chart reading out its bucket does) until focus leaves it or a pointer next goes down.
 * Left out, the browser decides, as for any focus a script moves. So it does with `ring` false on a field a person types
 * into, as focus there after a pointer shows the ring: browsers show such a field's ring however focus came to it
 * (Selectors 4's heuristics for :focus-visible: an element that takes keyboard input always matches it when focused).
 *
 * `preventScroll` is focus()'s: true, nothing scrolls to bring the element into view, as a dialog gives focus back as
 * it closes (HTML's dialog close steps: "the viewport should not be scrolled"). Left out, focus() is told nothing of it,
 * and scrolls as it does by default: focus() is told only what's asked for.
 */
export function takesFocus(
  el: HTMLElement | null | undefined,
  ring?: boolean,
  { preventScroll = false }: { preventScroll?: boolean } = {},
): boolean {
  if (!el?.isConnected) return false
  const scroll: FocusOptions = preventScroll ? { preventScroll } : {}
  if (ring === undefined || (!ring && takesTyping(el))) {
    el.focus(scroll)
    return document.activeElement === el
  }
  let known = false
  if (ring) el.setAttribute(RING_ATTRIBUTE, '')
  el.focus({
    ...scroll,
    get focusVisible() {
      known = true
      return ring
    },
  } as FocusOptions)
  const took = document.activeElement === el
  if (ring && (known || !took)) el.removeAttribute(RING_ATTRIBUTE)
  else if (ring) keepRingWhileFocused(el)
  return took
}

/** The input types that are text fields, a person typing into them. */
const TYPED = new Set(['text', 'search', 'email', 'url', 'tel', 'password', 'number'])

/** A field a person types into: a text field, a textarea, or anything contenteditable. */
function takesTyping(el: HTMLElement): boolean {
  return el.isContentEditable || el instanceof HTMLTextAreaElement || (el instanceof HTMLInputElement && TYPED.has(el.type))
}

/** The attribute stays until focus leaves the element, or until a pointer goes down anywhere: the input is a pointer's then. */
function keepRingWhileFocused(el: HTMLElement): void {
  const clear = () => {
    el.removeAttribute(RING_ATTRIBUTE)
    el.removeEventListener('blur', clear)
    document.removeEventListener('pointerdown', clear, true)
  }
  el.addEventListener('blur', clear)
  document.addEventListener('pointerdown', clear, true)
}

const MOVING_ON = ['pointerdown', 'wheel', 'touchstart', 'keydown'] as const

/**
 * Listens for the person moving on while a focus move waits: any input from them meanwhile, and it isn't made
 * (OwedFocus's let-go rule holds for any move that waits). Two wait on it. The page holds its drill-down panel back
 * while its chart's figures are on their way after the top bar's range has moved: drawn again once they're in, the
 * panel takes focus back and the page keeps its card in view. And a list's Show more moves focus to the first row it
 * added once the rows are in (useShowMoreFocus). A pointer pressed, the wheel, a touch, or a key, but not a held
 * key's repeats, nor Escape, the held panel's own key, which closes the drill-down the panel is held for, as its X would
 * (useHeldDrillEscape). Focus moved elsewhere needs no listening: what waits reads where focus is then. The
 * listeners are the document's, in the capture phase. Calls `then` once, at the first such input; the function returned
 * stops listening.
 */
export function onMovingOn(then: () => void): () => void {
  if (typeof document === 'undefined') return () => {}
  const stop = () => {
    for (const type of MOVING_ON) document.removeEventListener(type, heard, { capture: true })
  }
  const heard = (e: Event) => {
    if (e.type === 'keydown' && ((e as KeyboardEvent).repeat || (e as KeyboardEvent).key === 'Escape')) return
    stop()
    then()
  }
  for (const type of MOVING_ON) document.addEventListener(type, heard, { capture: true, passive: true })
  return stop
}
