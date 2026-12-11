import { afterEach, describe, it, expect, vi } from 'vitest'
import { useLayoutEffect, useState } from 'react'
import { act, cleanup, render, screen } from '@testing-library/react'
import { ChatPanelProvider, useChatPanel, useGivesWayToChat, useLinkedRightPanel, useRightPanel, type ChatPanelContextValue } from '../ChatPanelContext'

// One panel on the right at a time: the chat, or another panel that opens at the same edge (a chart's drill-down).
// Opening either closes the other, and closing never opens anything.

/**
 * A panel on the right, open while `shown`; `close` is what its own X does, and here it doesn't make it go;
 * `returnTarget` is where its X sends focus back to.
 */
function RightPanel({ close, returnTarget }: { close: () => boolean | void; returnTarget?: () => HTMLElement | null }) {
  useRightPanel(close, true, returnTarget)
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

  it('a panel kept in the URL holds the edge while its page says it’s open, drawn or not: the chat closes as it opens and closes it, which it’s told until it opens again', () => {
    const close = vi.fn()
    const seen = {} as { chat: ChatPanelContextValue; open: (open: boolean) => void; handedOff: { readonly current: boolean } }
    function Page() {
      const [open, setOpen] = useState(false)
      seen.chat = useChatPanel()
      seen.open = setOpen
      // Nothing drawn: the page holds the panel back (its chart's figures on their way)
      seen.handedOff = useRightPanel(close, open)
      return null
    }
    render(
      <ChatPanelProvider>
        <Page />
      </ChatPanelProvider>,
    )
    // Not open: the chat opens and closes as it always has
    act(() => seen.chat.open())
    expect(close).not.toHaveBeenCalled()
    act(() => seen.open(true))
    expect(seen.chat.isOpen).toBe(false)
    expect(localStorage.getItem('agenttel_chat_open')).toBe('false')
    expect(seen.handedOff.current).toBe(false)
    act(() => seen.chat.open())
    expect(close).toHaveBeenCalledTimes(1)
    expect(seen.chat.isOpen).toBe(true)
    expect(seen.handedOff.current).toBe(true)
    // Closed, then open again: the chat closes, and the panel hasn't been closed by it yet
    act(() => seen.open(false))
    act(() => seen.open(true))
    expect(seen.chat.isOpen).toBe(false)
    expect(seen.handedOff.current).toBe(false)
    act(() => seen.open(false))
    act(() => seen.chat.open())
    expect(close).toHaveBeenCalledTimes(1)
  })

  it('a panel on the right with no chat (a test of the panel alone) renders, and closes nothing', () => {
    const close = vi.fn()
    render(<RightPanel close={close} />)
    expect(screen.getByRole('complementary', { name: 'The other panel' })).toBeInTheDocument()
    expect(close).not.toHaveBeenCalled()
  })
})

/** A panel beside the chat that gives way to it while `shown`, as the phone's drawer does; `close` is how it closes. */
function GivesWay({ shown, close }: { shown: boolean; close: () => void }) {
  useGivesWayToChat(shown, close)
  return null
}

function setupGivesWay(shown: boolean) {
  const close = vi.fn()
  const seen = {} as { chat: ChatPanelContextValue; show: (shown: boolean) => void }
  function Page() {
    const [open, show] = useState(shown)
    seen.chat = useChatPanel()
    seen.show = show
    return <GivesWay shown={open} close={close} />
  }
  render(
    <ChatPanelProvider>
      <Page />
    </ChatPanelProvider>,
  )
  return { seen, close }
}

describe('ChatPanelProvider, a panel that gives way to the chat (the phone drawer)', () => {
  it('opening the chat closes it first, once, and the chat opens in its place, focus and all', () => {
    const { seen, close } = setupGivesWay(true)
    const before = seen.chat.focusRequest
    act(() => seen.chat.open())
    expect(close).toHaveBeenCalledTimes(1)
    expect(seen.chat.isOpen).toBe(true)
    expect(seen.chat.focusRequest).toBe(before + 1)
    // Opened again before it has gone: it closes no second time
    act(() => seen.chat.open())
    expect(close).toHaveBeenCalledTimes(1)
  })

  it('open already under it, the chat is opened again in its place, focus and all', () => {
    localStorage.setItem('agenttel_chat_open', 'true')
    const { seen, close } = setupGivesWay(false)
    expect(seen.chat.isOpen).toBe(true)
    // Its opening leaves the chat as it is
    act(() => seen.show(true))
    expect(seen.chat.isOpen).toBe(true)
    expect(seen.chat.slide).toBe(true)
    const before = seen.chat.focusRequest
    act(() => seen.chat.open())
    expect(close).toHaveBeenCalledTimes(1)
    expect(seen.chat.focusRequest).toBe(before + 1)
  })

  // The chat's shortcut (Ctrl+Shift+C) toggles it: over the chat open under it, it closes this first and opens the
  // chat again, focus and all, as the drawer's Ask Agent does, rather than closing the chat under it
  it("the shortcut's toggle, open over the chat open under it, closes it first and opens the chat again in its place", () => {
    localStorage.setItem('agenttel_chat_open', 'true')
    const { seen, close } = setupGivesWay(true)
    expect(seen.chat.isOpen).toBe(true)
    const before = seen.chat.focusRequest
    act(() => seen.chat.toggle())
    expect(close).toHaveBeenCalledTimes(1)
    expect(seen.chat.isOpen).toBe(true)
    expect(seen.chat.focusRequest).toBe(before + 1)
    expect(localStorage.getItem('agenttel_chat_open')).toBe('true')
    // With nothing over it since, the next one closes the chat, as it always has
    act(() => seen.chat.toggle())
    expect(seen.chat.isOpen).toBe(false)
    expect(close).toHaveBeenCalledTimes(1)
  })

  it("the shortcut's toggle, open over the chat closed, closes it first and opens the chat", () => {
    const { seen, close } = setupGivesWay(true)
    const before = seen.chat.focusRequest
    act(() => seen.chat.toggle())
    expect(close).toHaveBeenCalledTimes(1)
    expect(seen.chat.isOpen).toBe(true)
    expect(seen.chat.focusRequest).toBe(before + 1)
  })

  it("closed, the shortcut's toggle opens and closes the chat as it always has", () => {
    const { seen, close } = setupGivesWay(false)
    act(() => seen.chat.toggle())
    expect(seen.chat.isOpen).toBe(true)
    act(() => seen.chat.toggle())
    expect(seen.chat.isOpen).toBe(false)
    expect(localStorage.getItem('agenttel_chat_open')).toBe('false')
    expect(close).not.toHaveBeenCalled()
  })

  it('closed, it is closed no more: the chat opens as it always has', () => {
    const { seen, close } = setupGivesWay(true)
    act(() => seen.show(false))
    act(() => seen.chat.open())
    expect(close).not.toHaveBeenCalled()
    expect(seen.chat.isOpen).toBe(true)
  })

  it('the chat closes it and a panel on the right in the one opening', () => {
    const drawer = vi.fn()
    const right = vi.fn()
    let chat = {} as ChatPanelContextValue
    function Page() {
      chat = useChatPanel()
      return (
        <>
          <GivesWay shown close={drawer} />
          <RightPanel close={right} />
        </>
      )
    }
    render(
      <ChatPanelProvider>
        <Page />
      </ChatPanelProvider>,
    )
    act(() => chat.open())
    expect(drawer).toHaveBeenCalledTimes(1)
    expect(right).toHaveBeenCalledTimes(1)
    expect(chat.isOpen).toBe(true)
  })
})

describe('ChatPanelProvider, where the panel the chat opens in place of sends focus', () => {
  // The chat that opens in place of another panel on the right keeps where that panel's own X sends focus (a
  // drill-down's chart), for its focus as it closes (ChatPanel). The panel's page stays: only the panel closes
  function setup() {
    const target = document.createElement('button')
    const seen = {} as { chat: ChatPanelContextValue; open: (open: boolean) => void }
    function Page() {
      const [open, setOpen] = useState(true)
      seen.chat = useChatPanel()
      seen.open = setOpen
      useRightPanel(() => setOpen(false), open, () => target)
      return null
    }
    render(
      <ChatPanelProvider>
        <Page />
      </ChatPanelProvider>,
    )
    return { seen, target }
  }

  it('keeps it while the chat is open, opened again included, and as it closes', () => {
    const { seen, target } = setup()
    expect(seen.chat.handoffReturn.current).toBeNull()
    act(() => seen.chat.open())
    expect(seen.chat.handoffReturn.current?.()).toBe(target)
    act(() => seen.chat.open())
    expect(seen.chat.handoffReturn.current?.()).toBe(target)
    act(() => seen.chat.close())
    expect(seen.chat.handoffReturn.current?.()).toBe(target)
  })

  it('has none once that panel opens again and closes the chat: focus is that panel’s then', () => {
    const { seen } = setup()
    act(() => seen.chat.open())
    act(() => seen.open(true))
    expect(seen.chat.isOpen).toBe(false)
    expect(seen.chat.handoffReturn.current).toBeNull()
  })

  it('has none when the chat opens with no panel to close, after one it had', () => {
    const { seen } = setup()
    act(() => seen.chat.open())
    act(() => seen.chat.close())
    act(() => seen.chat.open())
    expect(seen.chat.handoffReturn.current).toBeNull()
  })

  it('has none for a panel the URL names, never drawn', () => {
    function Linked() {
      useLinkedRightPanel(() => true)
      return null
    }
    const seen = {} as { chat: ChatPanelContextValue }
    function Chat() {
      seen.chat = useChatPanel()
      return null
    }
    render(
      <ChatPanelProvider>
        <Linked />
        <Chat />
      </ChatPanelProvider>,
    )
    act(() => seen.chat.open())
    expect(seen.chat.handoffReturn.current).toBeNull()
  })
})

describe('ChatPanelProvider, a panel the URL holds the edge for, before its page has it open', () => {
  /** The panel the URL names, held above the pages as the app holds it: `close` says whether there was one. */
  function Linked({ close }: { close: () => boolean }) {
    useLinkedRightPanel(close)
    return null
  }

  function setup({ named = true, shown = false, left = false }: { named?: boolean; shown?: boolean; left?: boolean } = {}) {
    const closeNamed = vi.fn(() => named)
    // `left`: the open panel's page is on its way out, the browser gone on to another page's entry
    const closeOpen = vi.fn(() => (left ? false : undefined))
    const seen = {} as { chat: ChatPanelContextValue; show: (shown: boolean) => void; hold: (held: boolean) => void }
    function Page() {
      const [open, show] = useState(shown)
      const [held, hold] = useState(true)
      seen.chat = useChatPanel()
      seen.show = show
      seen.hold = hold
      return (
        <>
          {held && <Linked close={closeNamed} />}
          {open && <RightPanel close={closeOpen} />}
        </>
      )
    }
    render(
      <ChatPanelProvider>
        <Page />
      </ChatPanelProvider>,
    )
    return { seen, closeNamed, closeOpen }
  }

  it('with no panel open, the chat opening closes the one the URL names', () => {
    const { seen, closeNamed } = setup()
    act(() => seen.chat.open({ page: 'slos' }))
    expect(closeNamed).toHaveBeenCalledTimes(1)
    expect(seen.chat.isOpen).toBe(true)
    expect(seen.chat.context).toEqual({ page: 'slos' })
    expect(localStorage.getItem('agenttel_chat_open')).toBe('true')
  })

  it('with none named there, the chat opens as it always has', () => {
    const { seen, closeNamed } = setup({ named: false })
    act(() => seen.chat.open())
    expect(closeNamed).toHaveBeenCalledTimes(1)
    expect(seen.chat.isOpen).toBe(true)
  })

  it('with a panel open on the right, the chat closes that one, and only that one', () => {
    const { seen, closeNamed, closeOpen } = setup({ shown: true })
    act(() => seen.chat.open())
    expect(closeOpen).toHaveBeenCalledTimes(1)
    expect(closeNamed).not.toHaveBeenCalled()
  })

  it('with a panel open whose page the browser has left, the chat closes that one, then the one the URL names there', () => {
    const { seen, closeNamed, closeOpen } = setup({ shown: true, left: true })
    act(() => seen.chat.open())
    expect(closeOpen).toHaveBeenCalledTimes(1)
    expect(closeNamed).toHaveBeenCalledTimes(1)
    expect(closeOpen.mock.invocationCallOrder[0]).toBeLessThan(closeNamed.mock.invocationCallOrder[0]!)
  })

  it('held from the first commit, before the window draws it: the chat opened as that render is put in the page closes it', () => {
    const closeNamed = vi.fn(() => true)
    function OpenChatNow() {
      const { open } = useChatPanel()
      useLayoutEffect(() => open(), [open])
      return null
    }
    render(
      <ChatPanelProvider>
        <Linked close={closeNamed} />
        <OpenChatNow />
      </ChatPanelProvider>,
    )
    expect(closeNamed).toHaveBeenCalledTimes(1)
  })

  it('once nothing holds it, the chat closes nothing', () => {
    const { seen, closeNamed } = setup()
    act(() => seen.hold(false))
    act(() => seen.chat.open())
    expect(closeNamed).not.toHaveBeenCalled()
    expect(seen.chat.isOpen).toBe(true)
  })

  it('the chat opening closes it with the close it has now', () => {
    const first = vi.fn(() => true)
    const latest = vi.fn(() => true)
    const seen = {} as { chat: ChatPanelContextValue; move: () => void }
    function Page() {
      const [moved, setMoved] = useState(false)
      seen.chat = useChatPanel()
      seen.move = () => setMoved(true)
      return <Linked close={moved ? latest : first} />
    }
    render(
      <ChatPanelProvider>
        <Page />
      </ChatPanelProvider>,
    )
    act(() => seen.move())
    act(() => seen.chat.open())
    expect(first).not.toHaveBeenCalled()
    expect(latest).toHaveBeenCalledTimes(1)
  })
})

describe('ChatPanelProvider, opened while open', () => {
  it('asks for its question box again, whatever opened it, with nothing to close', () => {
    localStorage.setItem('agenttel_chat_open', 'true')
    const { seen } = setup()
    expect(seen.chat.isOpen).toBe(true)
    const before = seen.chat.focusRequest
    act(() => seen.chat.open())
    act(() => seen.chat.open({ page: 'command-palette' }))
    expect(seen.chat.isOpen).toBe(true)
    expect(seen.chat.focusRequest).toBe(before + 2)
  })
})

describe('ChatPanelProvider, the way back of a panel the chat opens in place of', () => {
  it('is the panel’s own as it has it now, not as it had it when it opened; opened again in between, it keeps it', () => {
    const chart = document.createElement('div')
    const first = document.createElement('div')
    let back: () => HTMLElement | null = () => first
    const seen = {} as { chat: ChatPanelContextValue }
    function Page() {
      seen.chat = useChatPanel()
      return <RightPanel close={vi.fn()} returnTarget={back} />
    }
    const { rerender } = render(
      <ChatPanelProvider>
        <Page />
      </ChatPanelProvider>,
    )
    // The way back it has now, not the one it had as it opened
    back = () => chart
    rerender(
      <ChatPanelProvider>
        <Page />
      </ChatPanelProvider>,
    )
    expect(seen.chat.handoffReturn.current).toBeNull()
    act(() => seen.chat.open())
    expect(seen.chat.handoffReturn.current?.()).toBe(chart)
    act(() => seen.chat.open({ page: 'command-palette' }))
    expect(seen.chat.handoffReturn.current?.()).toBe(chart)
  })

  it('is none for the phone’s drawer, which has none of its own', () => {
    const { seen } = setupGivesWay(true)
    act(() => seen.chat.open())
    expect(seen.chat.handoffReturn.current).toBeNull()
  })

  it('opened again in the drawer’s place alone, is the one it had', () => {
    const chart = document.createElement('div')
    const seen = {} as { chat: ChatPanelContextValue; showDrawer: (shown: boolean) => void }
    function Page() {
      const [right, showRight] = useState(true)
      const [drawer, showDrawer] = useState(false)
      seen.chat = useChatPanel()
      seen.showDrawer = showDrawer
      return (
        <>
          {right && <RightPanel close={() => showRight(false)} returnTarget={() => chart} />}
          <GivesWay shown={drawer} close={() => showDrawer(false)} />
        </>
      )
    }
    render(
      <ChatPanelProvider>
        <Page />
      </ChatPanelProvider>,
    )
    act(() => seen.chat.open())
    expect(seen.chat.handoffReturn.current?.()).toBe(chart)
    // The drawer opens over the open chat, and the chat is opened again (the command palette): the drawer closes for
    // it, and nothing else does
    act(() => seen.showDrawer(true))
    act(() => seen.chat.open({ page: 'command-palette' }))
    expect(seen.chat.isOpen).toBe(true)
    expect(seen.chat.handoffReturn.current?.()).toBe(chart)
  })
})

describe('ChatPanelProvider, its opener', () => {
  it('is the control an opening names, for that opening; an opening that names none has none', () => {
    const { seen } = setup()
    const askAgent = document.createElement('button')
    expect(seen.chat.opener).toBeNull()
    act(() => seen.chat.open(undefined, { opener: askAgent }))
    expect(seen.chat.opener).toBe(askAgent)
    // Opened again, by the command palette
    act(() => seen.chat.open({ page: 'command-palette' }))
    expect(seen.chat.opener).toBeNull()
  })
})

describe('ChatPanelProvider, a link to another panel on the right', () => {
  // The URL the app loads on, as BrowserRouter has it: the window's
  const loadOn = (url: string) => window.history.replaceState(null, '', url)
  afterEach(() => loadOn('/'))

  /** The pages that keep a drill-down, as the route table has them: an SLO's. */
  const PAGES = ['/slos/:sloId']
  /** Whether the chat is open on each render of its context, from the first, told of `pages` as App tells it (null: none told). */
  function renders(pages: readonly string[] | null = PAGES) {
    const seen = { open: [] as boolean[] } as { open: boolean[]; chat: ChatPanelContextValue }
    function Page() {
      seen.chat = useChatPanel()
      seen.open.push(seen.chat.isOpen)
      return null
    }
    render(
      <ChatPanelProvider rightEdgePages={pages ?? undefined}>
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

  // On any other page drill= means nothing, and the chat opens as it was stored
  it.each([
    ['a page that keeps none', '/slos?drill=errors&dfrom=2026-11-12T14:15:00Z&dto=2026-11-12T15:00:00Z', PAGES],
    ['another', '/services?drill=errors&dfrom=2026-11-12T14:15:00Z&dto=2026-11-12T15:00:00Z', PAGES],
    ['an SLO’s, with no pages told', '/slos/slo-1?drill=errors&dfrom=2026-11-12T14:15:00Z&dto=2026-11-12T15:00:00Z', null],
  ])('with drill= on %s, the chat stored open opens from the first render, and stays stored open; stored closed stays closed', (_, url, pages) => {
    loadOn(url)
    localStorage.setItem('agenttel_chat_open', 'true')
    const seen = renders(pages)
    expect(seen.open[0]).toBe(true)
    expect(seen.open).not.toContain(false)
    expect(localStorage.getItem('agenttel_chat_open')).toBe('true')
    cleanup()
    localStorage.setItem('agenttel_chat_open', 'false')
    expect(renders(pages).open[0]).toBe(false)
    expect(localStorage.getItem('agenttel_chat_open')).toBe('false')
  })
})
