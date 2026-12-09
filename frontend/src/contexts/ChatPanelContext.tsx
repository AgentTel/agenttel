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
  context: ChatPanelPageContext | null
  /**
   * Opens the panel, and its question box takes focus at once. Every way of opening it comes here, and here, first,
   * each panel open beside it that gives way to it closes (a chart's drill-down, the phone's drawer: useRightPanel,
   * useGivesWayToChat). Open already, the panel is opened again, focus and all: every way of opening it ends in its
   * question box.
   * `opener` is the control that opened it, when that control says so (the sidebar's Ask Agent): focus goes back
   * there as the panel closes, wherever focus was as it opened. A click doesn't focus a button in Safari, or in
   * Firefox on macOS, so focus can still be in a panel that gave way to the chat, the drill-down's heading say.
   */
  open: (ctx?: ChatPanelPageContext, how?: { opener?: HTMLElement }) => void
  /** Goes up by one each time the panel is opened, open already or not. */
  focusRequest: number
  /** The control that opened it this time, when it said so (open's `opener`); otherwise null. */
  opener: HTMLElement | null
  close: () => void
  /**
   * The chat's shortcut (Ctrl+Shift+C): closes the panel when it's open with nothing open over it; otherwise opens it,
   * as `open` does. So with a panel open that gives way to it (the phone's drawer, over the chat open under it), that
   * panel closes and focus goes in the question box, as from the drawer's Ask Agent, and the chat stays open.
   */
  toggle: () => void
  setContext: (ctx: ChatPanelPageContext) => void
  /** See useGivesWayToChat: a panel that gives way to the chat is open, and this is how it closes. */
  givesWay: (close: () => void) => () => void
  /**
   * See useRightPanel: another panel on the right has opened, and this is how it closes; `returnTarget`, where its own
   * X sends focus back.
   */
  rightPanelOpened: (close: () => boolean | void, returnTarget?: () => HTMLElement | null) => () => void
  /**
   * Where the panel sends focus as it closes, when it opened in place of another panel on the right and what opened it
   * was in that panel or isn't known (gone from the page, as the command palette is): that panel's own return target (a
   * chart's drill-down's chart), so the person is back where that panel would have put them (UX, Run M answers 3). Null
   * otherwise, and once another panel on the right has closed it: focus is that panel's then.
   */
  handoffReturn: RefObject<(() => HTMLElement | null) | null>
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

/** Another panel open on the right: how it closes, and where its own X sends focus back (useRightPanel). */
interface RightPanel {
  close: () => boolean | void
  returnTarget?: () => HTMLElement | null
}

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
  const [opener, setOpener] = useState<HTMLElement | null>(null)
  const chatButtonRef = useRef<HTMLButtonElement | null>(null)
  // One panel on the right at a time: the chat, or the other one that opens there (a chart's drill-down, the trace
  // page's span panel), which the chat would cover. While the other one is open, how it closes, and where its own X
  // sends focus
  const other = useRef<RightPanel | null>(null)
  // And how one the URL names closes, before the page that shows it has it open
  const named = useRef<(() => boolean) | null>(null)
  // One panel at a time beside it too: the panels that don't close it as they open but give way to it as it opens,
  // each by how it closes (the phone's drawer, whose overlay covers the chat)
  const givingWay = useRef(new Set<() => void>())
  const [slide, setSlide] = useState(true)
  // The return target of the panel the chat opened in place of: kept while the chat is open and as it closes, for
  // its focus (ChatPanel). And whether the chat is open as open and close have left it, ahead of the render that
  // shows it: opened again while open, it keeps the target; opened afresh with nothing to close, it has none
  const handoffReturn = useRef<(() => HTMLElement | null) | null>(null)
  const shown = useRef(isOpen)

  const open = useCallback((ctx?: ChatPanelPageContext, how?: { opener?: HTMLElement }) => {
    // Taken first, so each closes once, even where closing takes a moment to make the panel go (Back landing): the
    // chat opened again meanwhile closes nothing more
    const givingWayNow = [...givingWay.current]
    givingWay.current.clear()
    givingWayNow.forEach(closeOne => closeOne())
    const closeOther = other.current
    other.current = null
    // With none open, a panel the URL names holds the edge all the same (its page, or the page's data, still on its
    // way), and so it does where the open one's page is on its way out, the browser gone on to another page (a link,
    // Back or Forward), which the open one says as it closes
    const closedOwn = closeOther != null && closeOther.close() !== false
    const closedNamed = !closedOwn && named.current?.() === true
    // One the URL names was never drawn, and has none; the drawer has none either, so in its place alone the chat
    // keeps the one it has
    if (closeOther != null || closedNamed) handoffReturn.current = closeOther?.returnTarget ?? null
    else if (!shown.current) handoffReturn.current = null
    shown.current = true
    setSlide(true)
    setIsOpen(true)
    // Open already, it's opened again: its question box takes focus all the same
    setFocusRequest(n => n + 1)
    setOpener(how?.opener ?? null)
    localStorage.setItem(STORAGE_KEY, 'true')
    if (ctx) setContextRaw(ctx)
  }, [])

  const close = useCallback(() => {
    shown.current = false
    setIsOpen(false)
    localStorage.setItem(STORAGE_KEY, 'false')
  }, [])

  // Whether it's open as open and close have left it, and whether a panel that gives way to it is open over it now
  const toggle = useCallback(() => {
    if (shown.current && givingWay.current.size === 0) close()
    else open()
  }, [open, close])

  const setContext = useCallback((ctx: ChatPanelPageContext) => {
    setContextRaw(ctx)
  }, [])

  const rightPanelOpened = useCallback(
    (closeOther: () => boolean | void, returnTarget?: () => HTMLElement | null) => {
      const panel: RightPanel = { close: closeOther, returnTarget }
      other.current = panel
      // Focus is that panel's as it opens: the chat sends none to the one it had opened in place of
      handoffReturn.current = null
      // At once: sliding off, it would be drawn over the panel that has just opened under it
      setSlide(false)
      close()
      return () => {
        if (other.current === panel) other.current = null
      }
    },
    [close],
  )

  const givesWay = useCallback((closeOne: () => void) => {
    givingWay.current.add(closeOne)
    return () => {
      givingWay.current.delete(closeOne)
    }
  }, [])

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
      isOpen, slide, context, open, focusRequest, opener, close, toggle, setContext, givesWay,
      rightPanelOpened, handoffReturn, rightPanelLinked, registerChatButton, chatButtonRef,
    }),
    [isOpen, slide, context, open, focusRequest, opener, close, toggle, setContext, givesWay, rightPanelOpened, rightPanelLinked, registerChatButton],
  )

  return <ChatPanelContext.Provider value={value}>{children}</ChatPanelContext.Provider>
}

export function useChatPanel(): ChatPanelContextValue {
  const ctx = useContext(ChatPanelContext)
  if (!ctx) throw new Error('useChatPanel must be used within ChatPanelProvider')
  return ctx
}

/**
 * For a panel that opens on the window's right edge, as the chat does (a chart's drill-down, the trace page's span
 * panel): the two are never open together. It's open while `open`, by default while it's in the page; a panel kept in
 * the URL is open while the URL has it and its page is in, drawn or not yet (its chart's figures still on their way),
 * and before its page is in the URL holds the edge for it (useLinkedRightPanel). Opening it closes the chat (its
 * conversation and question kept), and opening the chat, by any of its ways, closes it with `close`, which should be
 * what its own X does but for focus: the chat puts that straight in its question box as the panel goes, so `close`
 * leaves it be. A panel kept in the URL says false there when the browser has gone on to another page's entry (a link,
 * Back or Forward to it, still to be drawn), whose own panel the URL's hold then closes. True once the chat has closed
 * it, until it opens again, so the panel leaves focus be too as it goes. `returnTarget` is where its own X sends focus
 * back, still once it has closed (a drill-down's chart): the chat that opened in its place sends focus there as it
 * closes, when what opened the chat was in this panel or isn't known (ChatPanelContext's handoffReturn). Where there's
 * no chat it does nothing.
 */
export function useRightPanel(
  close: () => boolean | void,
  open = true,
  returnTarget?: () => HTMLElement | null,
): { readonly current: boolean } {
  const rightPanelOpened = useContext(ChatPanelContext)?.rightPanelOpened
  const latest = useRef(close)
  const latestTarget = useRef(returnTarget)
  const handedOff = useRef(false)
  // As the render is put in the page, not after the window draws it: a key pressed in between closes as that render does
  useLayoutEffect(() => {
    latest.current = close
    latestTarget.current = returnTarget
  })
  // Before the panel is first drawn, so the window never shows the two together
  useLayoutEffect(() => {
    if (!open) return
    handedOff.current = false
    return rightPanelOpened?.(
      () => {
        handedOff.current = true
        return latest.current()
      },
      () => latestTarget.current?.() ?? null,
    )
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

/**
 * For a panel beside the chat that gives way to it while `open`, and doesn't close it as it opens (the phone's drawer,
 * whose overlay covers the chat, inert, until it closes): opening the chat, by any of its ways, closes it first with
 * `close`, as it closes a panel on the right (useRightPanel). The chat then puts focus straight in its question box, so
 * `close` leaves focus be. Where there's no chat it does nothing.
 */
export function useGivesWayToChat(open: boolean, close: () => void): void {
  const givesWay = useContext(ChatPanelContext)?.givesWay
  const latest = useRef(close)
  useLayoutEffect(() => {
    latest.current = close
  })
  useLayoutEffect(() => (open ? givesWay?.(() => latest.current()) : undefined), [open, givesWay])
}
