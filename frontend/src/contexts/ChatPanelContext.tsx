import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, type ReactNode, type RefCallback, type RefObject } from 'react'
import { urlTakesRightEdge } from '@/lib/right-edge'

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
  /** It opened in place of another panel on the right, which closed for it: focus goes straight to its question box. */
  handoff: boolean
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
  /** See useRightPanel: another panel on the right has opened, and this is how it closes. */
  rightPanelOpened: (close: () => boolean | void) => () => void
  /** See useLinkedRightPanel: how a panel the URL names closes while none is open on the right. */
  rightPanelLinked: (close: () => boolean) => () => void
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

const NO_PAGES: readonly string[] = []

export function ChatPanelProvider({
  children,
  rightEdgePages = NO_PAGES,
}: {
  children: ReactNode
  /**
   * The pages that keep another panel on the right in their URL (an SLO's, for its chart's drill-down), by their paths:
   * the route table's DRILL_PAGES, the same pages the URL holds that panel's edge on (useDrillLink). None by default.
   */
  rightEdgePages?: readonly string[]
}) {
  // A link that gives the right edge to another panel (a chart's drill-down) wins over the chat stored open: the chat
  // starts closed, stored so, as that panel opening would close it. Read from the URL the app loads on, since the chat
  // is drawn before the code of the page that opens the panel is in, and whether or not that page can open it. Only on
  // a page that keeps one: on any other, drill= means nothing, and the chat opens as it was stored
  const [linked] = useState(() => urlTakesRightEdge(window.location, rightEdgePages))
  const [isOpen, setIsOpen] = useState(() => !linked && localStorage.getItem(STORAGE_KEY) === 'true')
  useEffect(() => {
    if (linked) localStorage.setItem(STORAGE_KEY, 'false')
  }, [linked])
  const [context, setContextRaw] = useState<ChatPanelPageContext | null>(null)
  const [focusRequest, setFocusRequest] = useState(0)
  const chatButtonRef = useRef<HTMLButtonElement | null>(null)
  // One panel on the right at a time: the chat, or the other one that opens there (a chart's drill-down), which the
  // chat would cover. While the other one is open, how it closes
  const other = useRef<(() => boolean | void) | null>(null)
  // And how one the URL names closes, before the page that shows it has it open
  const named = useRef<(() => boolean) | null>(null)
  const [slide, setSlide] = useState(true)
  const [handoff, setHandoff] = useState(false)

  const open = useCallback((ctx?: ChatPanelPageContext, options?: { refocus?: boolean }) => {
    // Taken first, so it closes once, even where closing takes a moment to make the panel go (Back landing): the chat
    // opened again meanwhile closes nothing more
    const closeOther = other.current
    other.current = null
    // With none open, a panel the URL names holds the edge all the same (its page, or the page's data, still on its
    // way), and so it does where the open one's page is on its way out, the browser gone on to another page (a link,
    // Back or Forward), which the open one says as it closes
    const closedOwn = closeOther != null && closeOther() !== false
    const closedNamed = !closedOwn && named.current?.() === true
    if (closeOther != null || closedNamed) setHandoff(true)
    setSlide(true)
    setIsOpen(true)
    localStorage.setItem(STORAGE_KEY, 'true')
    if (ctx) setContextRaw(ctx)
    if (options?.refocus) setFocusRequest(n => n + 1)
  }, [])

  const close = useCallback(() => {
    setIsOpen(false)
    setHandoff(false)
    localStorage.setItem(STORAGE_KEY, 'false')
  }, [])

  const setContext = useCallback((ctx: ChatPanelPageContext) => {
    setContextRaw(ctx)
  }, [])

  const rightPanelOpened = useCallback(
    (closeOther: () => boolean | void) => {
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

  const rightPanelLinked = useCallback((closeNamed: () => boolean) => {
    named.current = closeNamed
    return () => {
      if (named.current === closeNamed) named.current = null
    }
  }, [])

  // Keeps the last button given, never null. The collapsed button is a Radix tooltip's trigger, which hands React
  // a new ref each render: in the render that closes the panel, React passes null before the panel moves focus
  // and the button again after. A button that has left the page since is skipped there as gone.
  const registerChatButton = useCallback((el: HTMLButtonElement | null) => {
    if (el) chatButtonRef.current = el
  }, [])

  const value = useMemo<ChatPanelContextValue>(
    () => ({
      isOpen, slide, handoff, context, open, focusRequest, close, setContext,
      rightPanelOpened, rightPanelLinked, registerChatButton, chatButtonRef,
    }),
    [isOpen, slide, handoff, context, open, focusRequest, close, setContext, rightPanelOpened, rightPanelLinked, registerChatButton],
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
 * together. It's open while `open`, by default while it's in the page; a panel kept in the URL is open while the URL
 * has it and its page is in, drawn or not yet (its chart's figures still on their way), and before its page is in the
 * URL holds the edge for it (useLinkedRightPanel). Opening it closes the chat (its conversation and question kept), and
 * opening the chat, by any of its ways, closes it with `close`, which should be what its own X does but for focus: the
 * chat puts that straight in its question box as the panel goes, so `close` leaves it be. A panel kept in the URL says
 * false there when the browser has gone on to another page's entry (a link, Back or Forward to it, still to be
 * drawn), whose own panel the URL's hold then closes. True once the chat has closed it, until it opens again, so the panel leaves focus
 * be too as it goes. Where there's no chat it does nothing.
 */
export function useRightPanel(close: () => boolean | void, open = true): { readonly current: boolean } {
  const rightPanelOpened = useContext(ChatPanelContext)?.rightPanelOpened
  const latest = useRef(close)
  const handedOff = useRef(false)
  // As the render is put in the page, not after the window draws it: a key pressed in between closes as that render does
  useLayoutEffect(() => {
    latest.current = close
  })
  // Before the panel is first drawn, so the window never shows the two together
  useLayoutEffect(() => {
    if (!open) return
    handedOff.current = false
    return rightPanelOpened?.(() => {
      handedOff.current = true
      return latest.current()
    })
  }, [open, rightPanelOpened])
  return handedOff
}

/**
 * For a panel a page keeps in its URL (a chart's drill-down): the URL holds the right edge for it, a level above the
 * page, from the first paint of a link, a reload, Back or Forward to it, until the page has it open (useRightPanel),
 * while the page's code or its data are still on their way. Opening the chat then, by any of its ways, calls `close`,
 * which closes the panel the URL names as its X would and says whether there was one: the chat puts focus straight in
 * its question box, as over the panel drawn. With a panel open on the right, the chat closes that one instead, and
 * calls no `close`, unless that one's page is on its way out (see useRightPanel). Where there's no chat it does nothing.
 */
export function useLinkedRightPanel(close: () => boolean): void {
  const rightPanelLinked = useContext(ChatPanelContext)?.rightPanelLinked
  const latest = useRef(close)
  useLayoutEffect(() => {
    latest.current = close
  })
  // In the first render's own commit, before the window draws it: a key pressed after that finds it
  useLayoutEffect(() => rightPanelLinked?.(() => latest.current()), [rightPanelLinked])
}
