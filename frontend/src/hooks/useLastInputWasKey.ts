import { useEffect, useRef } from 'react'

/**
 * Whether the last input was a key rather than a pointer, as a panel or a dialog closes (the chat, the command palette)
 * and gives focus back, its ring shown after a key only (takesFocus's `ring`): read on the way in (the capture phase on
 * the document), before anything acts on it. Any key counts, Ctrl+Shift+C and Ctrl+K too, though browsers leave a key
 * pressed with Ctrl, Alt or Cmd out of their own rule for :focus-visible.
 */
export function useLastInputWasKey(): { readonly current: boolean } {
  const key = useRef(false)
  useEffect(() => {
    const onKey = () => (key.current = true)
    const onPointer = () => (key.current = false)
    document.addEventListener('keydown', onKey, true)
    document.addEventListener('pointerdown', onPointer, true)
    return () => {
      document.removeEventListener('keydown', onKey, true)
      document.removeEventListener('pointerdown', onPointer, true)
    }
  }, [])
  return key
}
