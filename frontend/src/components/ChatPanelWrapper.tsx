import { useChatPanel } from '../contexts/ChatPanelContext'
import { ChatPanel } from './ChatPanel'
import { KeyboardShortcutsModal } from './KeyboardShortcutsModal'
import { useGlobalKeyboardShortcuts } from '../hooks/useGlobalKeyboardShortcuts'

export function ChatPanelWrapper() {
  const { isOpen, slide, close, context } = useChatPanel()
  const { showShortcuts, setShowShortcuts } = useGlobalKeyboardShortcuts()

  return (
    <>
      <ChatPanel
        isOpen={isOpen}
        slide={slide}
        onClose={close}
        context={context ?? undefined}
      />
      <KeyboardShortcutsModal
        open={showShortcuts}
        onClose={() => setShowShortcuts(false)}
      />
    </>
  )
}
