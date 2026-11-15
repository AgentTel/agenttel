import { createContext, useCallback, useContext, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'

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
  /** It slides in and out at the window's edge; not as another panel opening there closes it, or it would cross that one. */
  slide: boolean
  context: ChatPanelPageContext | null
  open: (ctx?: ChatPanelPageContext) => void
  close: () => void
  setContext: (ctx: ChatPanelPageContext) => void
  /** See useRightPanel: another panel on the right has opened, and this is how it closes. */
  rightPanelOpened: (close: () => void) => () => void
}

const ChatPanelContext = createContext<ChatPanelContextValue | null>(null)

const STORAGE_KEY = 'agenttel_chat_open'

export function ChatPanelProvider({ children }: { children: ReactNode }) {
  const [isOpen, setIsOpen] = useState(() => localStorage.getItem(STORAGE_KEY) === 'true')
  const [context, setContextRaw] = useState<ChatPanelPageContext | null>(null)
  // One panel on the right at a time: the chat, or the other one that opens there (a chart's drill-down), which the
  // chat would cover. While the other one is open, how it closes
  const other = useRef<(() => void) | null>(null)
  const [slide, setSlide] = useState(true)

  const open = useCallback((ctx?: ChatPanelPageContext) => {
    // Taken first, so it closes once, even where closing takes a moment to make the panel go (Back landing): the chat
    // opened again meanwhile closes nothing more
    const closeOther = other.current
    other.current = null
    closeOther?.()
    setSlide(true)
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

  const rightPanelOpened = useCallback(
    (closeOther: () => void) => {
      other.current = closeOther
      // At once: sliding off, it would be drawn over the panel that has just opened under it
      setSlide(false)
      close()
      return () => {
        if (other.current === closeOther) other.current = null
      }
    },
    [close],
  )

  const value = useMemo<ChatPanelContextValue>(
    () => ({ isOpen, slide, context, open, close, setContext, rightPanelOpened }),
    [isOpen, slide, context, open, close, setContext, rightPanelOpened],
  )

  return <ChatPanelContext.Provider value={value}>{children}</ChatPanelContext.Provider>
}

export function useChatPanel(): ChatPanelContextValue {
  const ctx = useContext(ChatPanelContext)
  if (!ctx) throw new Error('useChatPanel must be used within ChatPanelProvider')
  return ctx
}

/**
 * For a panel that opens on the window's right edge, as the chat does (a chart's drill-down): the two are never open
 * together. Opening it closes the chat (its conversation and question kept), and opening the chat, by any of its ways,
 * closes it with `close`, which should be what its own X does. Where there's no chat it does nothing.
 */
export function useRightPanel(close: () => void): void {
  const rightPanelOpened = useContext(ChatPanelContext)?.rightPanelOpened
  const latest = useRef(close)
  // As the render is put in the page, not after the window draws it: a key pressed in between closes as that render does
  useLayoutEffect(() => {
    latest.current = close
  })
  // Before the panel is first drawn, so the window never shows the two together
  useLayoutEffect(() => rightPanelOpened?.(() => latest.current()), [rightPanelOpened])
}
