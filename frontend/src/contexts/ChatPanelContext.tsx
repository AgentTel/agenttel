import { createContext, useCallback, useContext, useMemo, useRef, useState, type ReactNode, type RefCallback, type RefObject } from 'react'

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
  /**
   * Opens the panel, and its question box takes focus. Open already, the panel stays as it is, unless `refocus`
   * asks for it again: then it's opened again, focus and all. The phone drawer's Ask Agent does, as it closes the
   * drawer over the open panel.
   */
  open: (ctx?: ChatPanelPageContext, options?: { refocus?: boolean }) => void
  /** Goes up by one each time an opener asks for the open panel again (`refocus`). */
  focusRequest: number
  close: () => void
  setContext: (ctx: ChatPanelPageContext) => void
  /**
   * The ref for the app's own chat button, the sidebar's Ask Agent (expanded or collapsed). When the panel closes
   * with focus in it and what opened it isn't known or can't take focus, focus goes there, when it can take it.
   */
  registerChatButton: RefCallback<HTMLButtonElement>
  /** The chat button registered last; it can have left the page since. */
  chatButtonRef: RefObject<HTMLButtonElement>
}

const ChatPanelContext = createContext<ChatPanelContextValue | null>(null)

const STORAGE_KEY = 'agenttel_chat_open'

export function ChatPanelProvider({ children }: { children: ReactNode }) {
  const [isOpen, setIsOpen] = useState(() => localStorage.getItem(STORAGE_KEY) === 'true')
  const [context, setContextRaw] = useState<ChatPanelPageContext | null>(null)
  const [focusRequest, setFocusRequest] = useState(0)
  const chatButtonRef = useRef<HTMLButtonElement | null>(null)

  const open = useCallback((ctx?: ChatPanelPageContext, options?: { refocus?: boolean }) => {
    setIsOpen(true)
    localStorage.setItem(STORAGE_KEY, 'true')
    if (ctx) setContextRaw(ctx)
    if (options?.refocus) setFocusRequest(n => n + 1)
  }, [])

  const close = useCallback(() => {
    setIsOpen(false)
    localStorage.setItem(STORAGE_KEY, 'false')
  }, [])

  const setContext = useCallback((ctx: ChatPanelPageContext) => {
    setContextRaw(ctx)
  }, [])

  // Keeps the last button given, never null. The collapsed button is a Radix tooltip's trigger, which hands React
  // a new ref each render: in the render that closes the panel, React passes null before the panel moves focus
  // and the button again after. A button that has left the page since is skipped there as gone.
  const registerChatButton = useCallback((el: HTMLButtonElement | null) => {
    if (el) chatButtonRef.current = el
  }, [])

  const value = useMemo<ChatPanelContextValue>(
    () => ({ isOpen, context, open, focusRequest, close, setContext, registerChatButton, chatButtonRef }),
    [isOpen, context, open, focusRequest, close, setContext, registerChatButton],
  )

  return <ChatPanelContext.Provider value={value}>{children}</ChatPanelContext.Provider>
}

export function useChatPanel(): ChatPanelContextValue {
  const ctx = useContext(ChatPanelContext)
  if (!ctx) throw new Error('useChatPanel must be used within ChatPanelProvider')
  return ctx
}
