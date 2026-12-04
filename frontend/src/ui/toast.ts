import { toast } from 'sonner'

/**
 * Toasts confirm something you just did, with Undo where it can be undone.
 * System state (the LLM paused, short history) is a chip or a banner instead:
 * a toast is never used for routine system chatter.
 */
export function toastDone(
  message: string,
  options: {
    undo?: () => void
    detail?: string
    /**
     * When the toast goes without Undo: it timed out (the timer pauses while it's
     * hovered), someone swiped it away, or code dismissed it (toast.dismiss).
     * Undo itself doesn't call this.
     */
    onClose?: () => void
  } = {},
) {
  const { undo, detail, onClose } = options
  return toast(message, {
    description: detail,
    // Long enough to reach Undo after reading the message
    duration: undo ? 8000 : 4000,
    action: undo ? { label: 'Undo', onClick: undo } : undefined,
    onAutoClose: onClose,
    onDismiss: onClose,
  })
}

/** Something you asked for didn't happen: say what, and what to try. */
export function toastFailed(message: string, detail?: string) {
  return toast.error(message, { description: detail })
}

/**
 * A write the server refused for who's asking. The buttons explain before
 * this happens; this is for one that slipped through.
 */
export function toastRefused(code: 'read_only_demo' | 'forbidden_role', message: string) {
  if (code === 'read_only_demo') {
    return toastFailed("That isn't available in the live demo", 'This is a read-only demo. Run AgentTel yourself to try it.')
  }
  return toastFailed("You can't change this", message)
}
