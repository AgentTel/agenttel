import { toast } from 'sonner'

/**
 * Toasts confirm something you just did, with Undo where it can be undone.
 * System state (the LLM paused, short history) is a chip or a banner instead:
 * a toast is never used for routine system chatter (#206).
 */
export function toastDone(message: string, options: { undo?: () => void; detail?: string } = {}) {
  const { undo, detail } = options
  return toast(message, {
    description: detail,
    // Long enough to reach Undo after reading the message
    duration: undo ? 8000 : 4000,
    action: undo ? { label: 'Undo', onClick: undo } : undefined,
  })
}

/** Something you asked for didn't happen: say what, and what to try. */
export function toastFailed(message: string, detail?: string) {
  return toast.error(message, { description: detail })
}
