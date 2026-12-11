import { onTestFinished } from 'vitest'
import { FOCUS_VISIBLE, RING_ATTRIBUTE } from '@/lib/focus'

/**
 * jsdom has no :focus-visible of its own: it matches whatever has focus, ring or not. For a test that needs the ring as
 * a browser decides it, a model of theirs, for the rest of the test: focus() given focusVisible draws the ring as told;
 * focus without it (a script's, or a click's or a key's) draws it after a key, or before any input, and not after a
 * pointer pressed. The app's own read of the ring (FOCUS_VISIBLE) gets the same answer, or takesFocus's attribute where
 * that's on. It reads focus() itself, so a spy on focus set up after it still sees every call. Call it after
 * userEvent.setup(), which puts its own focus() in place the first time.
 *
 * `readsFocusVisible` false models an engine that doesn't know focus()'s focusVisible: the option is never read, so
 * focus draws the ring by the rule alone, and takesFocus marks the element with its attribute instead.
 */
export function modelFocusVisible({ readsFocusVisible = true }: { readsFocusVisible?: boolean } = {}): void {
  const ring = new WeakMap<Element, boolean>()
  let byKey = true
  const onKey = () => {
    byKey = true
  }
  const onPointer = () => {
    byKey = false
  }
  const pointers = ['pointerdown', 'mousedown', 'touchstart']
  for (const type of pointers) document.addEventListener(type, onPointer, true)
  document.addEventListener('keydown', onKey, true)
  const focusWas = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'focus')
  const matchesWas = Object.getOwnPropertyDescriptor(Element.prototype, 'matches')
  const realFocus = HTMLElement.prototype.focus
  const realMatches = Element.prototype.matches
  Object.defineProperty(HTMLElement.prototype, 'focus', {
    configurable: true,
    writable: true,
    value: function focus(this: HTMLElement, options?: FocusOptions & { focusVisible?: boolean }) {
      ring.set(this, (readsFocusVisible ? options?.focusVisible : undefined) ?? byKey)
      return realFocus.call(this, options)
    },
  })
  const ringNow = (el: Element) => el === document.activeElement && (ring.get(el) ?? byKey)
  Object.defineProperty(Element.prototype, 'matches', {
    configurable: true,
    writable: true,
    value: function matches(this: Element, selectors: string) {
      if (selectors === ':focus-visible') return ringNow(this)
      // The ring as the app reads it: the browser's, or takesFocus's attribute where it stands in for that
      if (selectors === FOCUS_VISIBLE) return ringNow(this) || realMatches.call(this, `[${RING_ATTRIBUTE}]`)
      return realMatches.call(this, selectors)
    },
  })
  // After the test's afterEach hooks, which put back any spy set up over these
  onTestFinished(() => {
    if (focusWas) Object.defineProperty(HTMLElement.prototype, 'focus', focusWas)
    if (matchesWas) Object.defineProperty(Element.prototype, 'matches', matchesWas)
    for (const type of pointers) document.removeEventListener(type, onPointer, true)
    document.removeEventListener('keydown', onKey, true)
  })
}
