import { onTestFinished } from 'vitest'

/**
 * jsdom has no :focus-visible of its own: it matches whatever has focus, ring or not. For a test that needs the ring as
 * a browser decides it, a model of theirs, for the rest of the test: focus() given focusVisible draws the ring as told;
 * focus without it (a script's, or a click's or a key's) draws it after a key, or before any input, and not after a
 * pointer pressed. A pointer pressed on what has focus with the ring moves no focus, and browsers keep the ring: the
 * next focus without focusVisible draws it too, as after a key. It reads focus() itself, so a spy on focus set up after
 * it still sees every call. Call it after userEvent.setup(), which puts its own focus() in place the first time.
 */
export function modelFocusVisible(): void {
  const ring = new WeakMap<Element, boolean>()
  let byKey = true
  const onKey = () => {
    byKey = true
  }
  const onPointer = (e: Event) => {
    const active = document.activeElement
    const onRinged = active && active !== document.body && e.target instanceof Node && active.contains(e.target) && (ring.get(active) ?? byKey)
    if (!onRinged) byKey = false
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
      ring.set(this, options?.focusVisible ?? byKey)
      return realFocus.call(this, options)
    },
  })
  Object.defineProperty(Element.prototype, 'matches', {
    configurable: true,
    writable: true,
    value: function matches(this: Element, selectors: string) {
      if (selectors === ':focus-visible') return this === document.activeElement && (ring.get(this) ?? byKey)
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
