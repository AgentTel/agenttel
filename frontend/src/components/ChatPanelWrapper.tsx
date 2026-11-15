import { useChatPanel } from '../contexts/ChatPanelContext'
import { ChatPanel } from './ChatPanel'
import { KeyboardShortcutsModal } from './KeyboardShortcutsModal'
import { useGlobalKeyboardShortcuts } from '../hooks/useGlobalKeyboardShortcuts'

export function ChatPanelWrapper() {
  const { isOpen, close, context, chatButtonRef } = useChatPanel()
  const { showShortcuts, setShowShortcuts } = useGlobalKeyboardShortcuts()

  return (
    <>
      <ChatPanel
        isOpen={isOpen}
        onClose={close}
        context={context ?? undefined}
        chatButtonRef={chatButtonRef}
      />
      <KeyboardShortcutsModal
        open={showShortcuts}
        onClose={() => setShowShortcuts(false)}
      />
    </>
  )
}
