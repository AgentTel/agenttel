import { afterEach, describe, it, expect, vi } from 'vitest'
import { useLayoutEffect, useState } from 'react'
import { act, cleanup, render, screen } from '@testing-library/react'
import { ChatPanelProvider, useChatPanel, useRightPanel, type ChatPanelContextValue } from '../ChatPanelContext'

// One panel on the right at a time: the chat, or another panel that opens at the same edge (a chart's drill-down).
// Opening either closes the other, and closing never opens anything.

/** A panel on the right, open while `shown`; `close` is what its own X does, and here it doesn't make it go. */
function RightPanel({ close }: { close: () => void }) {
  useRightPanel(close)
  return <aside aria-label="The other panel" />
}

function setup({ shown = false, close = vi.fn() }: { shown?: boolean; close?: () => void } = {}) {
  const seen = {} as { chat: ChatPanelContextValue; show: (shown: boolean) => void }
  function Page() {
    const [open, show] = useState(shown)
    seen.chat = useChatPanel()
    seen.show = show
    return open ? <RightPanel close={close} /> : null
  }
  render(
    <ChatPanelProvider>
      <Page />
    </ChatPanelProvider>,
  )
  return { seen, close }
}

describe('ChatPanelProvider, one panel on the right at a time', () => {
  it('a panel opening on the right closes the chat, and the chat is stored closed', () => {
    const { seen, close } = setup()
    act(() => seen.chat.open())
    expect(seen.chat.isOpen).toBe(true)
    act(() => seen.show(true))
    expect(seen.chat.isOpen).toBe(false)
    expect(localStorage.getItem('agenttel_chat_open')).toBe('false')
    // Closing the chat closes nothing else
    expect(close).not.toHaveBeenCalled()
  })

  it('the chat goes before the window draws the panel, at once rather than sliding off over it', () => {
    localStorage.setItem('agenttel_chat_open', 'true')
    const seen = {} as { chat: ChatPanelContextValue; show: (shown: boolean) => void }
    let stored: string | null = null
    function Page() {
      const [open, show] = useState(false)
      seen.chat = useChatPanel()
      seen.show = show
      // Runs once the panel's own layout effects have, before the window draws them
      useLayoutEffect(() => {
        if (open) stored = localStorage.getItem('agenttel_chat_open')
      }, [open])
      return open ? <RightPanel close={vi.fn()} /> : null
    }
    render(
      <ChatPanelProvider>
        <Page />
      </ChatPanelProvider>,
    )
    expect(seen.chat.isOpen).toBe(true)
    expect(seen.chat.slide).toBe(true)
    act(() => seen.show(true))
    expect(stored).toBe('false')
    expect(seen.chat.isOpen).toBe(false)
    expect(seen.chat.slide).toBe(false)
    // Opened again, it slides in as it always has
    act(() => seen.chat.open())
    expect(seen.chat.slide).toBe(true)
  })

  it('with the chat stored open, a panel open as the page loads closes it', () => {
    localStorage.setItem('agenttel_chat_open', 'true')
    const { seen, close } = setup({ shown: true })
    expect(seen.chat.isOpen).toBe(false)
    expect(close).not.toHaveBeenCalled()
  })

  it('opening the chat closes the panel as its X does, once, before the chat opens', () => {
    const order: string[] = []
    const { seen, close } = setup({ shown: true, close: vi.fn(() => order.push(`panel closed, chat open: ${seen.chat.isOpen}`)) })
    act(() => seen.chat.open({ page: 'slos' }))
    expect(close).toHaveBeenCalledTimes(1)
    expect(order).toEqual(['panel closed, chat open: false'])
    expect(seen.chat.isOpen).toBe(true)
    expect(seen.chat.context).toEqual({ page: 'slos' })
  })

  it('the chat opening in place of the panel says so, for its focus; opened with nothing to close, it does not', () => {
    const { seen } = setup({ shown: true })
    expect(seen.chat.handoff).toBe(false)
    act(() => seen.chat.open())
    expect(seen.chat.handoff).toBe(true)
    // Opened again while open: still the opening it was
    act(() => seen.chat.open())
    expect(seen.chat.handoff).toBe(true)
    act(() => seen.chat.close())
    expect(seen.chat.handoff).toBe(false)
    act(() => seen.show(false))
    act(() => seen.chat.open())
    expect(seen.chat.isOpen).toBe(true)
    expect(seen.chat.handoff).toBe(false)
  })

  it('the chat opened again before the panel has gone closes it no second time', () => {
    // In a browser the panel goes a moment later, as Back does: a second close would go back a second entry
    const { seen, close } = setup({ shown: true })
    act(() => seen.chat.open())
    act(() => seen.chat.close())
    act(() => seen.chat.open())
    expect(close).toHaveBeenCalledTimes(1)
  })

  it('the chat opening closes the panel with the close it has now', () => {
    const first = vi.fn()
    const latest = vi.fn()
    function Page() {
      const [which, setWhich] = useState<'first' | 'latest'>('first')
      const chat = useChatPanel()
      return (
        <>
          <RightPanel close={which === 'first' ? first : latest} />
          <button onClick={() => setWhich('latest')}>move</button>
          <button onClick={() => chat.open()}>chat</button>
        </>
      )
    }
    render(
      <ChatPanelProvider>
        <Page />
      </ChatPanelProvider>,
    )
    act(() => screen.getByRole('button', { name: 'move' }).click())
    act(() => screen.getByRole('button', { name: 'chat' }).click())
    expect(first).not.toHaveBeenCalled()
    expect(latest).toHaveBeenCalledTimes(1)
  })

  it('the chat opening once a render is in the page, before its effects run, closes the panel with that render’s close', () => {
    const first = vi.fn()
    const latest = vi.fn()
    /** Opens the chat as the render is put in the page, after the panel's: as a key pressed before the effects run would. */
    function OpenChatThen({ now }: { now: boolean }) {
      const { open } = useChatPanel()
      useLayoutEffect(() => {
        if (now) open()
      }, [now, open])
      return null
    }
    function Page() {
      const [moved, move] = useState(false)
      return (
        <>
          <RightPanel close={moved ? latest : first} />
          <OpenChatThen now={moved} />
          <button onClick={() => move(true)}>move</button>
        </>
      )
    }
    render(
      <ChatPanelProvider>
        <Page />
      </ChatPanelProvider>,
    )
    act(() => screen.getByRole('button', { name: 'move' }).click())
    expect(first).not.toHaveBeenCalled()
    expect(latest).toHaveBeenCalledTimes(1)
  })

  it('once the panel has gone, the chat opens and closes as it always has', () => {
    const { seen, close } = setup({ shown: true })
    act(() => seen.show(false))
    act(() => seen.chat.open())
    expect(seen.chat.isOpen).toBe(true)
    act(() => seen.chat.close())
    expect(seen.chat.isOpen).toBe(false)
    expect(close).not.toHaveBeenCalled()
  })

  it('a panel on the right with no chat (a test of the panel alone) renders, and closes nothing', () => {
    const close = vi.fn()
    render(<RightPanel close={close} />)
    expect(screen.getByRole('complementary', { name: 'The other panel' })).toBeInTheDocument()
    expect(close).not.toHaveBeenCalled()
  })
})

describe('ChatPanelProvider, a link to another panel on the right', () => {
  // The URL the app loads on, as BrowserRouter has it: the window's
  const loadOn = (url: string) => window.history.replaceState(null, '', url)
  afterEach(() => loadOn('/'))

  /** Whether the chat is open on each render of its context, from the first. */
  function renders() {
    const seen = { open: [] as boolean[] } as { open: boolean[]; chat: ChatPanelContextValue }
    function Page() {
      seen.chat = useChatPanel()
      seen.open.push(seen.chat.isOpen)
      return null
    }
    render(
      <ChatPanelProvider>
        <Page />
      </ChatPanelProvider>,
    )
    return seen
  }

  it.each([
    ['a chart’s drill-down', '/slos/slo-1?from=now-24h&drill=errors&dfrom=2026-11-12T14:15:00Z&dto=2026-11-12T15:00:00Z'],
    // Whether or not the page can open it
    ['a drill the page can’t read', '/slos/slo-1?drill=errors'],
  ])('with %s in the URL, the chat stored open starts closed, from the first render, and is stored closed', (_, url) => {
    loadOn(url)
    localStorage.setItem('agenttel_chat_open', 'true')
    const seen = renders()
    expect(seen.open[0]).toBe(false)
    expect(seen.open).not.toContain(true)
    expect(localStorage.getItem('agenttel_chat_open')).toBe('false')
    // It opens as it always has
    act(() => seen.chat.open())
    expect(seen.chat.isOpen).toBe(true)
    expect(localStorage.getItem('agenttel_chat_open')).toBe('true')
  })

  it('with none, the chat stored open opens, and stored closed stays closed', () => {
    loadOn('/slos/slo-1?from=now-24h')
    localStorage.setItem('agenttel_chat_open', 'true')
    expect(renders().open[0]).toBe(true)
    expect(localStorage.getItem('agenttel_chat_open')).toBe('true')
    cleanup()
    localStorage.setItem('agenttel_chat_open', 'false')
    expect(renders().open[0]).toBe(false)
  })
})
