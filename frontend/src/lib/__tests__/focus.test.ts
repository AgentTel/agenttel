import { afterEach, describe, expect, it, vi } from 'vitest'
import { FOCUS_VISIBLE, RING_ATTRIBUTE, takesFocus } from '../focus'

// jsdom's focus() takes no options: it reads none, as a browser that doesn't know focusVisible would. `knowsFocusVisible`
// gives it the rule of one that does: the option is read, and the element takes focus.
const realFocus = HTMLElement.prototype.focus
function knowsFocusVisible() {
  const seen: (boolean | undefined)[] = []
  vi.spyOn(HTMLElement.prototype, 'focus').mockImplementation(function (this: HTMLElement, options?: FocusOptions) {
    seen.push((options as { focusVisible?: boolean } | undefined)?.focusVisible)
    realFocus.call(this)
  })
  return seen
}

function button(name: string): HTMLButtonElement {
  const el = document.createElement('button')
  el.textContent = name
  document.body.append(el)
  return el
}

describe('takesFocus', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    document.body.innerHTML = ''
  })

  it("says it took focus, and leaves the ring to the browser's own rule when it isn't asked about it", () => {
    const seen = knowsFocusVisible()
    const el = button('Ask Agent')
    expect(takesFocus(el)).toBe(true)
    expect(el).toHaveFocus()
    expect(seen).toEqual([undefined])
    expect(el).not.toHaveAttribute(RING_ATTRIBUTE)
  })

  it("says it didn't when the element is gone, or can't take focus", () => {
    const gone = button('Gone')
    gone.remove()
    expect(takesFocus(gone, true)).toBe(false)
    const cant = button('Inert')
    vi.spyOn(cant, 'focus').mockImplementation(() => {})
    expect(takesFocus(cant, true)).toBe(false)
    expect(cant).not.toHaveAttribute(RING_ATTRIBUTE)
    expect(takesFocus(null, true)).toBe(false)
  })

  it.each([
    ['shows the ring, as after a key', true],
    ['shows none, as after a pointer', false],
  ])("%s, by focus()'s focusVisible where the browser knows it: no attribute", (_, ring) => {
    const seen = knowsFocusVisible()
    const el = button('Ask Agent')
    expect(takesFocus(el, ring)).toBe(true)
    expect(el).toHaveFocus()
    expect(seen).toEqual([ring])
    expect(el).not.toHaveAttribute(RING_ATTRIBUTE)
  })

  // Browsers show the ring of a field a person types into however focus came, a pointer's way too
  it.each([
    ['a text field', () => Object.assign(document.createElement('input'), { type: 'search' })],
    ['a textarea', () => document.createElement('textarea')],
    // jsdom has no isContentEditable of its own: as a browser reports it
    ['anything contenteditable', () => Object.defineProperty(Object.assign(document.createElement('div'), { tabIndex: 0 }), 'isContentEditable', { value: true })],
  ])('leaves the ring of %s to the browser after a pointer, which shows it; after a key, asks for it', (_, make) => {
    const seen = knowsFocusVisible()
    const el = make()
    document.body.append(el)
    expect(takesFocus(el, false)).toBe(true)
    expect(el).toHaveFocus()
    expect(takesFocus(el, true)).toBe(true)
    expect(seen).toEqual([undefined, true])
  })

  it.each([
    ['a checkbox', () => Object.assign(document.createElement('input'), { type: 'checkbox' })],
    ['a link', () => Object.assign(document.createElement('a'), { href: '#' })],
  ])("asks for no ring on %s after a pointer: it isn't typed into", (_, make) => {
    const seen = knowsFocusVisible()
    const el = make()
    document.body.append(el)
    expect(takesFocus(el, false)).toBe(true)
    expect(seen).toEqual([false])
  })

  it.each([
    ["left to the browser's rule", undefined],
    ['shown', true],
    ['not shown', false],
  ])('scrolls nothing to the element only when asked not to, its ring %s; not asked, focus() is told nothing of it', (_, ring) => {
    const scrolls: (boolean | undefined)[] = []
    const told: string[][] = []
    vi.spyOn(HTMLElement.prototype, 'focus').mockImplementation(function (this: HTMLElement, options?: FocusOptions) {
      scrolls.push(options?.preventScroll)
      told.push(Object.keys(options ?? {}))
      realFocus.call(this)
    })
    const el = button('Ask a question')
    expect(takesFocus(el, ring, { preventScroll: true })).toBe(true)
    expect(takesFocus(el, ring)).toBe(true)
    expect(takesFocus(el, ring, { preventScroll: false })).toBe(true)
    expect(scrolls).toEqual([true, undefined, undefined])
    expect(told.slice(1).every(keys => !keys.includes('preventScroll'))).toBe(true)
  })

  describe("where the browser doesn't know focusVisible", () => {
    it('marks the element with the attribute its own ring rule matches, from before it takes focus', () => {
      const el = button('Ask Agent')
      const atFocus: boolean[] = []
      el.addEventListener('focus', () => atFocus.push(el.matches(FOCUS_VISIBLE)))
      expect(takesFocus(el, true)).toBe(true)
      expect(el).toHaveFocus()
      expect(atFocus).toEqual([true])
      expect(el).toHaveAttribute(RING_ATTRIBUTE, '')
      expect(el.matches(FOCUS_VISIBLE)).toBe(true)
    })

    it('takes it off when focus leaves the element', () => {
      const el = button('Ask Agent')
      const other = button('Elsewhere')
      takesFocus(el, true)
      other.focus()
      expect(el).not.toHaveAttribute(RING_ATTRIBUTE)
    })

    it('takes it off at the next pointer down, anywhere, focus staying where it is', () => {
      const el = button('Ask Agent')
      takesFocus(el, true)
      document.body.dispatchEvent(new Event('pointerdown', { bubbles: true }))
      expect(el).toHaveFocus()
      expect(el).not.toHaveAttribute(RING_ATTRIBUTE)
    })

    it('never marks it when no ring is asked for', () => {
      const el = button('Ask Agent')
      expect(takesFocus(el, false)).toBe(true)
      expect(el).not.toHaveAttribute(RING_ATTRIBUTE)
    })
  })
})
