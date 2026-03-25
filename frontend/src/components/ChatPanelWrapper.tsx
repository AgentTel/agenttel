import { useChatPanel } from '../contexts/ChatPanelContext'
import { ChatPanel } from './ChatPanel'

export function ChatPanelWrapper() {
  const { isOpen, close, context } = useChatPanel()

  return (
    <ChatPanel
      isOpen={isOpen}
      onClose={close}
      context={context ?? undefined}
    />
  )
}
