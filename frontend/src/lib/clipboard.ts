import { toastDone, toastFailed } from '@/ui/toast'

/**
 * Copy text to the clipboard; true if it worked. The Clipboard API exists only
 * in a secure context (https or localhost), and most self-hosted installs run on
 * plain http (audit E8), so it falls back to a hidden textarea and
 * execCommand('copy'). Never throws.
 */
export async function copyText(text: string): Promise<boolean> {
  if (typeof window !== 'undefined' && window.isSecureContext && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      // Refused (permissions, or the page isn't focused): the fallback may still work
    }
  }
  return copyWithTextarea(text)
}

/** The pre-Clipboard-API way: select the text in a hidden textarea and copy. */
function copyWithTextarea(text: string): boolean {
  if (typeof document === 'undefined' || typeof document.execCommand !== 'function') return false
  const focused = document.activeElement instanceof HTMLElement ? document.activeElement : null
  const selection = document.getSelection()
  // Copies: the selection's own ranges move when the textarea is selected
  const ranges = selection ? Array.from({ length: selection.rangeCount }, (_, i) => selection.getRangeAt(i).cloneRange()) : []

  const area = document.createElement('textarea')
  area.value = text
  // Read-only so phones don't open the keyboard; fixed and transparent so nothing moves
  area.setAttribute('readonly', '')
  area.setAttribute('aria-hidden', 'true')
  area.style.position = 'fixed'
  area.style.top = '0'
  area.style.left = '0'
  area.style.opacity = '0'
  area.style.pointerEvents = 'none'
  // Inside an open dialog or menu (Copy Link sits in one), so its focus trap
  // doesn't pull focus back before the copy
  const host = focused?.closest('[role="dialog"], [role="alertdialog"], [role="menu"]') ?? document.body

  let copied = false
  try {
    host.appendChild(area)
    area.focus({ preventScroll: true })
    area.select()
    area.setSelectionRange(0, text.length) // iOS ignores select()
    copied = document.execCommand('copy')
  } catch {
    copied = false
  } finally {
    area.remove()
    // Focus first: focusing can move the selection
    focused?.focus({ preventScroll: true })
    if (selection) {
      selection.removeAllRanges()
      for (const range of ranges) selection.addRange(range)
    }
  }
  return copied
}

const SELECT_HINT = 'Select it and press ⌘C or Ctrl+C.'

export interface CopyToastOptions {
  /** What to try when the copy fails; null when the text isn't on screen to select. */
  hint?: string | null
  /** No toast on success, for a control that shows its own "Copied" state. */
  quiet?: boolean
}

/**
 * Copy, then say what actually happened: "Copied the API key", or that it
 * couldn't and how to copy it by hand. `what` names the thing ("API key").
 */
export async function copyWithToast(text: string, what?: string, options: CopyToastOptions = {}): Promise<boolean> {
  const { hint = SELECT_HINT, quiet = false } = options
  const copied = await copyText(text)
  if (copied) {
    if (!quiet) toastDone(what ? `Copied the ${what}` : 'Copied')
  } else {
    toastFailed(what ? `Couldn't copy the ${what}` : "Couldn't copy", hint ?? undefined)
  }
  return copied
}
