import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from 'react'

export interface CommandPaletteContextValue {
  isOpen: boolean
  /**
   * Opens it. `opener` is the control that opened it, when that control says so (the top bar's Search), as the chat's
   * is (ChatPanelContext's `open`): closed without an action, it gives focus back there, wherever focus was as it
   * opened. A click doesn't focus a button in Safari, or in Firefox on macOS, so as it opens focus can be on the page's
   * body, or still where it was.
   */
  open: (how?: { opener?: HTMLElement }) => void
  /** The control that opened it this time, when it said so (open's `opener`); otherwise null. */
  opener: HTMLElement | null
  close: () => void
  /** Ctrl+K (Cmd+K): opens it, with no control naming itself its opener, or closes it. */
  toggle: () => void
}

const CommandPaletteContext = createContext<CommandPaletteContextValue | null>(null)

const CLOSED = { isOpen: false, opener: null }

export function CommandPaletteProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<{ isOpen: boolean; opener: HTMLElement | null }>(CLOSED)

  const open = useCallback((how?: { opener?: HTMLElement }) => {
    setState({ isOpen: true, opener: how?.opener ?? null })
  }, [])

  const close = useCallback(() => setState(CLOSED), [])

  const toggle = useCallback(() => {
    setState(was => (was.isOpen ? CLOSED : { isOpen: true, opener: null }))
  }, [])

  const value = useMemo<CommandPaletteContextValue>(
    () => ({ isOpen: state.isOpen, opener: state.opener, open, close, toggle }),
    [state, open, close, toggle],
  )

  return <CommandPaletteContext.Provider value={value}>{children}</CommandPaletteContext.Provider>
}

export function useCommandPalette(): CommandPaletteContextValue {
  const ctx = useContext(CommandPaletteContext)
  if (!ctx) throw new Error('useCommandPalette must be used within CommandPaletteProvider')
  return ctx
}
