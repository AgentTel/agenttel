import { useState, useRef, useEffect, useLayoutEffect, useCallback, useMemo, useId, type RefObject } from 'react'
import { X, Send, Bot, User, Loader2, ArrowRight } from 'lucide-react'
import { useNavigate } from 'react-router-dom'
import { extensions } from '@extensions'
import { useChat, type ChatMessage } from '../hooks/useChat'
import type { ChatHost } from '../extensions/types'
import { AgentMarkdown } from './AgentMarkdown'
import { formatRelativeTime } from '../lib/format'
import { takesFocus } from '../lib/focus'
import { useMediaQuery } from '../hooks/useMediaQuery'
import { useToastRoom } from '../ui/Toasts'
import { MD_UP } from './layout/SidebarContext'

export interface ChatPanelContext {
  page: string
  service?: string
  /** What the caller calls this context, e.g. the record it was opened from; shown when there's no service. */
  label?: string
  sloId?: string
}

export interface ChatPanelProps {
  isOpen: boolean
  /**
   * Slides in and out at the window's right edge, unless false: then it opens or closes at once, with no transition at
   * all. Reduced motion cuts every transition to 0.01 ms rather than taking it away, and that still draws a frame or two
   * of where it was.
   */
  slide?: boolean
  onClose: () => void
  context?: ChatPanelContext
  className?: string
  /**
   * Opened in place of another panel at the same edge: where that panel's own X sends focus (a drill-down's chart; the
   * trace page's span panel: the selected span's row).
   * Focus goes there as the panel closes when its opener isn't known or has gone, as one in that panel has
   * (ChatPanelContext's).
   */
  handoffReturn?: RefObject<(() => HTMLElement | null) | null>
  /** The app's own chat button: focus goes there when the panel closes and its opener isn't known or can't take it. */
  chatButtonRef?: RefObject<HTMLElement>
  /**
   * Next, when the chat button can't take it either (below md it's in the phone's closed drawer): moves focus to the
   * menu button that opens the drawer, its ring shown or not as `ring` says (takesFocus's), and says whether it took
   * it. SidebarContext's, which is stable.
   */
  focusMenuButton?: (ring?: boolean) => boolean
  /**
   * Goes up each time it's opened (ChatPanelContext's `open`), open already or not: it's opened again, so what has
   * focus then is its opener, and its question box takes focus at once. Only a new request does: the value it's drawn
   * with isn't one, so drawn open (restored open at load, or drawn again with the layout it's in, as after signing out
   * and in) the box takes no focus.
   */
  focusRequest?: number
  /**
   * The control that opened it this time, when it said so (the sidebar's Ask Agent); ChatPanelContext's. Then that is
   * its opener, wherever focus is as it opens: a click doesn't focus a button in Safari, or in Firefox on macOS.
   */
  opener?: HTMLElement | null
}

function getContextLabel(context?: ChatPanelContext): string {
  if (!context) return 'General'
  if (context.service) return `Context: ${context.service}`
  if (context.label) return `Context: ${context.label}`
  if (context.sloId) return `Context: SLO ${context.sloId}`
  if (context.page.includes('dashboard')) return 'Context: Platform Overview'
  if (context.page.includes('slos')) return 'Context: SLO Dashboard'
  return 'General'
}

export function ChatPanel({
  isOpen, slide = true, onClose, context, className = '', handoffReturn, chatButtonRef, focusMenuButton,
  focusRequest, opener: namedOpener,
}: ChatPanelProps) {
  const chatExt = extensions.chat
  const { messages, isLoading, sendMessage, addMessage } = useChat()
  const navigate = useNavigate()
  const [input, setInput] = useState('')
  const [extensionBusy, setExtensionBusy] = useState(false)
  const panelRef = useRef<HTMLElement>(null)
  const headingId = useId()
  const messagesEndRef = useRef<HTMLDivElement>(null)
  const footerRef = useRef<HTMLDivElement>(null)
  const inputRef = useRef<HTMLTextAreaElement>(null)
  // What had focus when the panel opened, or was asked for again: focus goes back there when the panel closes
  const openerRef = useRef<HTMLElement | null>(null)
  const lastInputKey = useLastInputWasKey()

  const host = useMemo<ChatHost>(() => ({ addMessage, setBusy: setExtensionBusy }), [addMessage])

  // The toasts keep clear of it while it's open, as they do of the drill panel: never on it
  const toastRoom = useRoomForToasts(panelRef, footerRef)
  useToastRoom(toastRoom.right, toastRoom.bottom, isOpen)

  useEffect(() => {
    messagesEndRef.current?.scrollIntoView({ behavior: 'smooth' })
  }, [messages])

  // Closed, the panel is inert, so focus can't stay in it: it goes back to the opener, when that's still on the page
  // and takes it. When the opener isn't known (open at load, the shortcut from the page body) or has gone from the page
  // (the command palette, or a control in the panel this one opened in place of, gone with that panel), it goes where
  // that panel's own X would have sent it, when it opened in place of one (a drill-down's chart; the trace page's span
  // panel: the selected span's row). Then, or when the opener is there but can't take it, it goes to the app's own chat
  // button, when that takes it, and then, below md, where that button is in the closed drawer, to the menu button.
  // Otherwise it goes to the page body.
  // The opener is the control that opened it when that says so (the sidebar's Ask Agent), and otherwise what has focus
  // as it opens. Wherever it goes, it shows its focus ring when the close came from a key (Escape, Ctrl+Shift+C, Enter
  // or Space on the X), and none when it came from a pointer (a click or a tap on the X), all through takesFocus; a
  // field a person types into (a page's search field that opened it) shows its own all the same, as browsers always
  // draw it there. Left to the browser, the ring of focus a script moves is left out after some key closes: in Chromium
  // and WebKit after Ctrl+Shift+C (a key pressed with Ctrl isn't keyboard use to them) when a pointer put focus on a
  // control in the chat (the X) or a script did (a suggested question clicked), though not after a click in the box
  // focused already; in Firefox after Ctrl+Shift+C, and after some Escapes that follow a pointer's use
  useLayoutEffect(() => {
    const panel = panelRef.current
    if (!panel) return
    if (isOpen) {
      const active = document.activeElement
      openerRef.current =
        namedOpener ?? (active instanceof HTMLElement && active !== document.body && !panel.contains(active) ? active : null)
      return
    }
    const opener = openerRef.current
    openerRef.current = null
    const active = document.activeElement
    const ring = lastInputKey.current
    if (
      !panel.contains(active) ||
      takesFocus(opener, ring) ||
      (!opener?.isConnected && takesFocus(handoffReturn?.current?.(), ring)) ||
      takesFocus(chatButtonRef?.current, ring) ||
      focusMenuButton?.(ring)
    )
      return
    // Nothing outside took it. A browser moves focus off an inert element only at its next paint, and WebKit
    // keeps the question box's caret even then, so typing still lands in the closed panel: the panel lets go now.
    if (active instanceof HTMLElement) active.blur()
  }, [isOpen, focusRequest, namedOpener, handoffReturn, chatButtonRef, focusMenuButton, lastInputKey])

  // Opened, or asked for again, it puts focus in its question box at once, whatever opened it: with no stop on the way,
  // on the opener, in a panel that gave way to it (the drill-down's chart, the drawer's menu button), or on the page's
  // body, where focus drops as the command palette goes; open already, focus goes straight there. An effect, not a
  // layout effect, so a dialog's focus trap (the drill's sheet, the palette) has let go of focus first. Open at load,
  // restored as it was left, with nothing asking for it, it takes no focus: focus stays where the page puts it, or where
  // the person has put it since. A redraw isn't an open: only a request made since it was drawn moves focus, so drawn
  // again still open (its context keeps the last request, and the layout it's in comes back after signing out and in),
  // it takes none either. Without scrolling: the box is still sliding in, and is in view once the slide ends, so
  // nothing on the page or in the panel moves for it
  const seenRequest = useRef(focusRequest)
  useEffect(() => {
    if (!isOpen || focusRequest === seenRequest.current) return
    seenRequest.current = focusRequest
    inputRef.current?.focus({ preventScroll: true })
  }, [isOpen, focusRequest])

  const handleSend = useCallback(() => {
    const trimmed = input.trim()
    if (!trimmed || isLoading || extensionBusy) return
    setInput('')
    if (chatExt.interceptSend?.(trimmed, host, navigate)) return
    sendMessage(trimmed)
  }, [input, isLoading, extensionBusy, sendMessage, host, navigate, chatExt])

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault()
        handleSend()
      }
    },
    [handleSend],
  )

  // Escape with focus in it closes it, as its X does, and focus goes back as it does from there; the question stays in
  // its box. The key is marked taken (defaultPrevented), so nothing on the page acts on it too. Not during an IME's
  // composition, whose own key it is; and not when something in it that holds Escape (a menu, a popover, a list of
  // suggestions) took it first and marked it taken: nearer the key's target, or in the capture phase as Radix's do.
  // This is React's onKeyDown, as the key bubbles, so both come first; the toasts' own Escape rule, with focus in them,
  // comes before anything on the page.
  const handlePanelKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (e.key !== 'Escape' || !isOpen || e.defaultPrevented || e.nativeEvent.isComposing || e.keyCode === 229) return
      e.preventDefault()
      onClose()
    },
    [isOpen, onClose],
  )

  const handleSuggestionClick = useCallback(
    (question: string) => {
      setInput(question)
      inputRef.current?.focus({ preventScroll: true })
    },
    [],
  )

  const handleLinkClick = useCallback(
    (href: string) => {
      navigate(href)
    },
    [navigate],
  )

  const anyLoading = isLoading || extensionBusy
  const ExtensionBubble = chatExt.MessageBubble
  const ExtensionTyping = chatExt.TypingIndicator

  return (
    // A complementary landmark, as the drill panel is, named by its visible heading. Closed, it slides off the screen
    // and is inert: out of the tab order and the screen reader's reading, landmark and all.
    // React 18 drops a boolean `inert` with a warning, so '' sets the attribute and undefined removes it.
    <aside
      ref={panelRef}
      aria-labelledby={headingId}
      inert={isOpen ? undefined : ''}
      onKeyDown={handlePanelKeyDown}
      className={`fixed top-[40px] right-0 h-[calc(100vh-40px)] w-96 z-40 flex flex-col
        bg-[var(--color-card-bg,#ffffff)] border-l border-[var(--color-border-primary,#e5e7eb)]
        shadow-xl transform ${slide ? 'transition-transform duration-300 ease-out' : 'transition-none'}
        ${isOpen ? 'translate-x-0' : 'translate-x-full'}
        ${className}
      `}
    >
      {/* Header */}
      <ChatPanelHeader headingId={headingId} context={context} onClose={onClose} />

      {chatExt.Banner && <chatExt.Banner host={host} />}

      {/* Messages */}
      <div className="flex-1 overflow-y-auto p-4 space-y-3">
        {messages.length === 0 && <ChatEmptyState />}
        {messages.map((msg, i) =>
          msg.source && msg.source === chatExt.source && ExtensionBubble ? (
            <ExtensionBubble key={i} message={msg} />
          ) : (
            <MessageBubble key={i} message={msg} onLinkClick={handleLinkClick} />
          ),
        )}
        {extensionBusy && ExtensionTyping ? <ExtensionTyping /> : anyLoading && <TypingIndicator />}
        <div ref={messagesEndRef} />
      </div>

      {/* Suggested Questions + Input */}
      <div ref={footerRef} className="border-t border-[var(--color-border-primary,#e5e7eb)] p-3 space-y-2">
        <SuggestedQuestions
          context={context}
          onSelect={handleSuggestionClick}
          hasMessages={messages.length > 0}
        />
        <div className="relative">
          <textarea
            ref={inputRef}
            value={input}
            onChange={(e) => setInput(e.target.value)}
            onKeyDown={handleKeyDown}
            placeholder="Ask a question..."
            aria-label="Ask a question"
            rows={2}
            className="w-full resize-none text-sm border border-[var(--color-border-primary,#e5e7eb)] rounded-lg px-3 py-2 pr-10 bg-[var(--color-bg-primary,#ffffff)] text-[var(--color-text-primary,#111827)] focus:border-primary-500 focus:ring-1 focus:ring-primary-500 outline-none transition-colors"
          />
          <button
            onClick={handleSend}
            disabled={!input.trim() || anyLoading}
            className="absolute right-2 bottom-2.5 p-1 text-primary-600 hover:text-primary-800 disabled:opacity-30 disabled:cursor-not-allowed transition-colors"
            aria-label="Send message"
          >
            <Send className="w-4 h-4" />
          </button>
        </div>
      </div>
    </aside>
  )
}

/**
 * Whether the last input was a key rather than a pointer, as the panel closes: read on the way in (the capture phase on
 * the document), before anything acts on it. Any key counts, Ctrl+Shift+C too, though browsers leave a key pressed with
 * Ctrl, Alt or Cmd out of their own rule for :focus-visible.
 */
function useLastInputWasKey(): { readonly current: boolean } {
  const key = useRef(false)
  useEffect(() => {
    const onKey = () => (key.current = true)
    const onPointer = () => (key.current = false)
    document.addEventListener('keydown', onKey, true)
    document.addEventListener('pointerdown', onPointer, true)
    return () => {
      document.removeEventListener('keydown', onKey, true)
      document.removeEventListener('pointerdown', onPointer, true)
    }
  }, [])
  return key
}

/**
 * The room the open panel keeps clear of the app's toasts (useToastRoom). From md up they sit beside it, as far from
 * the window's right edge as it is wide: at their widest, sonner's 356 px, they fit there beside its 384 px. Narrower,
 * it covers most of the window, and they sit above its suggestions and question box (`footer`) instead, as they sit
 * above the drill sheet's footer. Measured again as that changes height (the suggestions go once a conversation starts)
 * or the window changes size; the panel is in the page closed too, so the room is known as it opens.
 */
function useRoomForToasts(panel: RefObject<HTMLElement>, footer: RefObject<HTMLElement>): { right: number; bottom: number } {
  const beside = useMediaQuery(MD_UP)
  const [room, setRoom] = useState({ right: 0, bottom: 0 })
  useLayoutEffect(() => {
    const panelEl = panel.current
    const footerEl = footer.current
    if (!panelEl || !footerEl) return
    const measure = () => {
      const right = beside ? Math.round(panelEl.getBoundingClientRect().width) : 0
      const bottom = beside ? 0 : Math.max(0, Math.round(window.innerHeight - footerEl.getBoundingClientRect().top))
      setRoom(was => (was.right === right && was.bottom === bottom ? was : { right, bottom }))
    }
    measure()
    const watch = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure)
    watch?.observe(footerEl)
    window.addEventListener('resize', measure)
    return () => {
      watch?.disconnect()
      window.removeEventListener('resize', measure)
    }
  }, [panel, footer, beside])
  return room
}

// --- Sub-components (private to this file) ---

function ChatPanelHeader({
  headingId,
  context,
  onClose,
}: {
  /** The heading's id: it names the panel. */
  headingId: string
  context?: ChatPanelContext
  onClose: () => void
}) {
  return (
    <div className="h-12 border-b border-[var(--color-border-primary,#e5e7eb)] px-4 flex items-center justify-between shrink-0">
      <div className="flex items-center gap-2 min-w-0">
        <span id={headingId} className="text-sm font-semibold text-[var(--color-text-primary,#111827)]">
          Agent Chat
        </span>
        <span className="text-xs bg-surface-100 text-surface-600 px-2 py-0.5 rounded-full truncate max-w-[160px]">
          {getContextLabel(context)}
        </span>
      </div>
      <button
        onClick={onClose}
        className="p-1 text-surface-500 hover:text-surface-700 transition-colors rounded-md hover:bg-surface-100"
        aria-label="Close chat panel"
      >
        <X className="w-4 h-4" />
      </button>
    </div>
  )
}

function MessageBubble({
  message,
  onLinkClick,
}: {
  message: ChatMessage
  onLinkClick: (href: string) => void
}) {
  const isUser = message.role === 'user'
  const hasLinks = !isUser && message.links && message.links.length > 0

  return (
    <div className={`flex gap-2 ${isUser ? 'justify-end' : 'justify-start'}`}>
      {!isUser && (
        <div className="w-6 h-6 rounded-full flex items-center justify-center shrink-0 mt-0.5 bg-primary-100 dark:bg-primary-900/30">
          <Bot className="w-3.5 h-3.5 text-primary-600 dark:text-primary-400" />
        </div>
      )}
      <div
        className={`max-w-[85%] rounded-lg px-3 py-2 ${
          isUser
            ? 'bg-primary-600 text-white'
            : 'bg-surface-50 text-surface-800 border border-surface-100'
        }`}
      >
        {isUser ? (
          <p className="text-sm whitespace-pre-wrap">{message.content}</p>
        ) : (
          <AgentMarkdown className="text-sm">{message.content}</AgentMarkdown>
        )}
        {hasLinks && (
          <div className="flex flex-wrap gap-1.5 mt-2 pt-2 border-t border-surface-200">
            {message.links!.map((link, idx) => (
              <button
                key={idx}
                onClick={() => onLinkClick(link.href)}
                className="inline-flex items-center gap-1 text-xs font-medium text-primary-600 dark:text-primary-400 bg-primary-50 dark:bg-primary-900/30 hover:bg-primary-100 dark:hover:bg-primary-900/50 px-2 py-1 rounded-md transition-colors"
              >
                {link.label}
                <ArrowRight className="w-3 h-3" />
              </button>
            ))}
          </div>
        )}
        <p className={`text-[10px] mt-1 ${isUser ? 'text-primary-200' : 'text-surface-400'}`}>
          {formatRelativeTime(message.timestamp)}
        </p>
      </div>
      {isUser && (
        <div className="w-6 h-6 rounded-full bg-surface-200 flex items-center justify-center shrink-0 mt-0.5">
          <User className="w-3.5 h-3.5 text-surface-600" />
        </div>
      )}
    </div>
  )
}

function TypingIndicator() {
  return (
    <div className="flex items-center gap-2">
      <div className="w-6 h-6 rounded-full flex items-center justify-center bg-primary-100 dark:bg-primary-900/30">
        <Bot className="w-3.5 h-3.5 text-primary-600 dark:text-primary-400" />
      </div>
      <div className="bg-surface-50 border border-surface-100 rounded-lg px-3 py-2">
        <Loader2 className="w-4 h-4 text-surface-400 animate-spin" />
      </div>
    </div>
  )
}

function ChatEmptyState() {
  return (
    <div className="flex flex-col items-center justify-center h-full text-center px-6">
      <Bot className="w-10 h-10 text-surface-300 mb-3" />
      <p className="text-sm font-medium text-surface-700 mb-1">Ask the agents anything</p>
      <p className="text-xs text-surface-500">
        Questions are answered using context from your agents, services and SLOs.
      </p>
    </div>
  )
}

// --- Suggested Questions ---

const FALLBACK_QUESTIONS: string[] = [
  'What should I focus on?',
  'Which SLOs are burning?',
  'Any pending approvals?',
]

const SUGGESTED_QUESTIONS: Record<string, string[]> = {
  dashboard: [
    "What's the current reliability status?",
    'Which agents need attention?',
  ],
  slos: [
    'Which SLOs are burning?',
    'Recommend new SLO targets',
    "What's our error budget status?",
  ],
  services: [
    'Which services are degraded?',
    'Show dependency issues',
    'Compare P99 latency trends',
  ],
  general: FALLBACK_QUESTIONS,
}

function getPageKey(context?: ChatPanelContext): string {
  if (!context) return 'general'
  const page = context.page.toLowerCase()
  if (page.includes('dashboard') || page === '/' || page === '') return 'dashboard'
  if (page.includes('slo')) return 'slos'
  if (page.includes('service')) return 'services'
  return 'general'
}

function SuggestedQuestions({
  context,
  onSelect,
  hasMessages,
}: {
  context?: ChatPanelContext
  onSelect: (question: string) => void
  hasMessages: boolean
}) {
  const questions = useMemo((): string[] => {
    // An extension's own pages first (extensions.chatSuggestions), then core's
    const page = context?.page.toLowerCase() ?? ''
    const own = context ? extensions.chatSuggestions.find(s => s.matches(page)) : undefined
    if (own) return own.questions
    const key = getPageKey(context)
    return SUGGESTED_QUESTIONS[key] ?? FALLBACK_QUESTIONS
  }, [context])

  // Hide suggestions once a conversation is ongoing
  if (hasMessages) return null

  return (
    <div className="flex flex-wrap gap-1.5">
      {questions.map((question: string) => (
        <button
          key={question}
          onClick={() => onSelect(question)}
          className="text-xs text-[var(--color-text-secondary,#6b7280)] bg-[var(--color-bg-tertiary,#f3f4f6)] hover:bg-surface-200 hover:text-[var(--color-text-primary,#111827)] px-2.5 py-1 rounded-full border border-surface-200 transition-colors cursor-pointer"
        >
          {question}
        </button>
      ))}
    </div>
  )
}
