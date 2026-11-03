import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from 'react'

export interface ChatPanelPageContext {
  page: string
  service?: string
  /** What the caller calls this context; see ChatPanel's `label`. */
  label?: string
  sloId?: string
  prefill?: string
}

export interface ChatPanelContextValue {
  isOpen: boolean
  context: ChatPanelPageContext | null
  open: (ctx?: ChatPanelPageContext) => void
  close: () => void
  setContext: (ctx: ChatPanelPageContext) => void
}

const ChatPanelContext = createContext<ChatPanelContextValue | null>(null)

const STORAGE_KEY = 'agenttel_chat_open'

export function ChatPanelProvider({ children }: { children: ReactNode }) {
  const [isOpen, setIsOpen] = useState(() => localStorage.getItem(STORAGE_KEY) === 'true')
  const [context, setContextRaw] = useState<ChatPanelPageContext | null>(null)

  const open = useCallback((ctx?: ChatPanelPageContext) => {
    setIsOpen(true)
    localStorage.setItem(STORAGE_KEY, 'true')
    if (ctx) setContextRaw(ctx)
  }, [])

  const close = useCallback(() => {
    setIsOpen(false)
    localStorage.setItem(STORAGE_KEY, 'false')
  }, [])

  const setContext = useCallback((ctx: ChatPanelPageContext) => {
    setContextRaw(ctx)
  }, [])

  const value = useMemo<ChatPanelContextValue>(
    () => ({ isOpen, context, open, close, setContext }),
    [isOpen, context, open, close, setContext],
  )

  return <ChatPanelContext.Provider value={value}>{children}</ChatPanelContext.Provider>
}

export function useChatPanel(): ChatPanelContextValue {
  const ctx = useContext(ChatPanelContext)
  if (!ctx) throw new Error('useChatPanel must be used within ChatPanelProvider')
  return ctx
}
