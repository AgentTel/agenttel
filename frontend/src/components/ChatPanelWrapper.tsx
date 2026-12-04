import { useChatPanel } from '../contexts/ChatPanelContext'
import { useSidebar } from './layout/SidebarContext'
import { ChatPanel } from './ChatPanel'
import { KeyboardShortcutsModal } from './KeyboardShortcutsModal'
import { useGlobalKeyboardShortcuts } from '../hooks/useGlobalKeyboardShortcuts'

export function ChatPanelWrapper() {
  const { isOpen, slide, handoff, close, context, handoffReturn, chatButtonRef, focusRequest, opener } = useChatPanel()
  const { focusMenuButton } = useSidebar()
  const { showShortcuts, setShowShortcuts } = useGlobalKeyboardShortcuts()

  return (
    <>
      <ChatPanel
        isOpen={isOpen}
        slide={slide}
        handoff={handoff}
        onClose={close}
        context={context ?? undefined}
        handoffReturn={handoffReturn}
        chatButtonRef={chatButtonRef}
        focusMenuButton={focusMenuButton}
        focusRequest={focusRequest}
        opener={opener}
      />
      <KeyboardShortcutsModal
        open={showShortcuts}
        onClose={() => setShowShortcuts(false)}
      />
    </>
  )
}
