import { useCallback, useEffect, useState } from 'react'
import { useChatPanel } from '../contexts/ChatPanelContext'

/**
 * Global keyboard shortcuts:
 * - `?` (when no input focused): show keyboard shortcuts modal
 * - `Cmd+Shift+C` / `Ctrl+Shift+C`: toggle chat panel
 */
export function useGlobalKeyboardShortcuts() {
  const [showShortcuts, setShowShortcuts] = useState(false)
  const chatPanel = useChatPanel()

  const handleKeyDown = useCallback(
    (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement).tagName
      const isInputFocused = tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' ||
        (e.target as HTMLElement).isContentEditable

      // ? key — show keyboard shortcuts modal (only when no input is focused)
      if (e.key === '?' && !isInputFocused && !e.metaKey && !e.ctrlKey && !e.altKey) {
        e.preventDefault()
        setShowShortcuts(prev => !prev)
        return
      }

      // Cmd+Shift+C (Mac) or Ctrl+Shift+C (Windows/Linux) — toggle chat panel. With the phone's drawer open over the
      // chat, it opens the chat again rather than closing it under the drawer: the drawer closes and focus goes in the
      // question box, as from the drawer's Ask Agent
      if (e.key === 'C' && e.shiftKey && (e.metaKey || e.ctrlKey)) {
        e.preventDefault()
        chatPanel.toggle()
        return
      }
    },
    [chatPanel],
  )

  useEffect(() => {
    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [handleKeyDown])

  return {
    showShortcuts,
    setShowShortcuts,
  }
}
