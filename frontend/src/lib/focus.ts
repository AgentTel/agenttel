/**
 * Moves focus to the element and says whether it took it: one that's gone, inert or not rendered doesn't.
 *
 * `ring`, when given, says whether the element shows its focus ring there, whatever the browser's own rule for a focus a
 * script moves would say (:focus-visible's): true as after a key, false as after a pointer. That's focus()'s
 * focusVisible; a browser that doesn't know that option ignores it and decides as it would without. Left out, the
 * browser decides, as for any focus a script moves. So it does with `ring` false on a field a person types into, as
 * browsers show such a field's ring however focus came to it.
 */
export function takesFocus(el: HTMLElement | null | undefined, ring?: boolean): boolean {
  if (!el?.isConnected) return false
  if (ring === undefined || (!ring && takesTyping(el))) el.focus()
  else {
    const options: FocusOptions & { focusVisible: boolean } = { focusVisible: ring }
    el.focus(options)
  }
  return document.activeElement === el
}

/** The input types that are text fields, a person typing into them. */
const TYPED = new Set(['text', 'search', 'email', 'url', 'tel', 'password', 'number'])

/** A field a person types into: a text field, a textarea, or anything contenteditable. */
function takesTyping(el: HTMLElement): boolean {
  return el.isContentEditable || el instanceof HTMLTextAreaElement || (el instanceof HTMLInputElement && TYPED.has(el.type))
}
