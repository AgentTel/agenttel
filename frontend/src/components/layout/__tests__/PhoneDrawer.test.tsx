import { useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation, useNavigate, type NavigateFunction } from 'react-router-dom'
import { ThemeProvider } from '@/contexts/ThemeContext'
import { ChatPanelProvider, useChatPanel, useRightPanel } from '@/contexts/ChatPanelContext'
import { CommandPaletteProvider } from '@/contexts/CommandPaletteContext'
import { ChatPanelWrapper } from '../../ChatPanelWrapper'
import { CommandPalette } from '../../CommandPalette'
import { TooltipProvider } from '../../Tooltip'
import { SidebarProvider } from '../SidebarContext'
import { PageTitleProvider } from '../PageTitleContext'
import { Sidebar } from '../Sidebar'
import { TopBar } from '../TopBar'
import { UnderDrawer } from '../UnderDrawer'

vi.mock('../../decisions/useDecisionQueue', () => ({ useDecisionCount: () => 0 }))
vi.mock('../../../auth/useAuth', () => ({ useAuth: () => ({ logout: vi.fn() }) }))
vi.mock('../SidebarAgentList', () => ({ SidebarAgentList: () => null }))
// The core build's places, and a chat with no extension's parts
vi.mock('@extensions', () => ({ extensions: { navItems: [], agentMeta: [], chat: {}, chatSuggestions: [], searchGroups: [] } }))
vi.mock('../../../hooks/useChat', () => ({
  useChat: () => ({ messages: [], isLoading: false, sendMessage: vi.fn(), addMessage: vi.fn() }),
}))
vi.mock('../../../contexts/LLMStatusContext', () => ({ useLLMStatus: () => ({ mode: null }) }))
vi.mock('../../../hooks/useWebSocket', () => ({ useWebSocket: () => ({ connected: false, lastEvent: null }) }))
vi.mock('../../../api/client', () => ({
  api: {
    getNotificationInbox: async () => [], markNotificationRead: vi.fn(), markAllNotificationsRead: vi.fn(),
    listServices: async () => [], listSlos: async () => [],
  },
}))

// jsdom has no layout, so the window's width is this fake's: wide is Tailwind's md and up (768px), and every other
// query (the theme's, reduced motion) matches nothing. A resize across md is each query's change event.
const width = { wide: false, listeners: new Map<(e: MediaQueryListEvent) => void, string>() }
const matching = (query: string) => query === '(min-width: 768px)' && width.wide

function fakeMatchMedia(query: string): MediaQueryList {
  return {
    get matches() { return matching(query) },
    media: query,
    onchange: null,
    addEventListener: (_: string, listener: (e: MediaQueryListEvent) => void) => { width.listeners.set(listener, query) },
    removeEventListener: (_: string, listener: (e: MediaQueryListEvent) => void) => { width.listeners.delete(listener) },
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  } as unknown as MediaQueryList
}

function resize(wide: boolean) {
  act(() => {
    width.wide = wide
    width.listeners.forEach((query, listener) => listener({ matches: matching(query), media: query } as MediaQueryListEvent))
  })
}

// jsdom focuses what a browser won't: an element in an inert subtree. These tests give its focus() the browser's
// rule, so they read what really took focus.
const realFocus = HTMLElement.prototype.focus
function focusAsBrowsersDo() {
  vi.spyOn(HTMLElement.prototype, 'focus').mockImplementation(function (this: HTMLElement, options?: FocusOptions) {
    if (!this.closest('[inert], [hidden]')) realFocus.call(this, options)
  })
}

const isInert = (el: Element) => el.closest('[inert]') != null

function Where() {
  return <output data-testid="where">{useLocation().pathname}</output>
}

/** The router's navigate, for a move to another page from outside the app's controls: Back, or a notification. */
let navigateTo: NavigateFunction
function Navigator() {
  navigateTo = useNavigate()
  return null
}

/** A page's own button that opens the chat. */
function PageChatButton() {
  const { open } = useChatPanel()
  return <button onClick={() => open()}>Ask about this page</button>
}

/**
 * A panel on the window's right edge, as a chart's drill-down is, open from the start: the chat closes it as it opens,
 * and its way back is the page's own first button, as the drill-down's is its chart.
 */
function PanelOnTheRight() {
  const [shown, show] = useState(true)
  return shown ? <RightPanel close={() => show(false)} /> : null
}
function RightPanel({ close }: { close: () => void }) {
  useRightPanel(close, true, () => screen.getByRole('button', { name: 'On the page' }))
  return (
    <aside aria-label="Beside the page">
      <button>In the panel</button>
    </aside>
  )
}

/**
 * The app's layout, in App's order: the command palette, the top bar, the sidebar, the page's layer, then the chat
 * panel's layer; `panel`, a panel open on the right beside the page.
 */
function renderApp(entries = ['/decisions'], { panel = false } = {}) {
  Element.prototype.scrollIntoView = () => {}
  const { container } = render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider>
        <MemoryRouter initialEntries={entries} initialIndex={entries.length - 1}>
          <Navigator />
          <ChatPanelProvider>
            <TooltipProvider>
              <SidebarProvider>
                <PageTitleProvider>
                  <CommandPaletteProvider>
                    <CommandPalette />
                    <TopBar />
                    <Sidebar showLogout={false} />
                    <UnderDrawer data-testid="page">
                      <main>
                        <button>On the page</button>
                        <PageChatButton />
                        <textarea aria-label="Notes" />
                        <Where />
                        {panel && <PanelOnTheRight />}
                      </main>
                    </UnderDrawer>
                    <UnderDrawer data-testid="chat-layer"><ChatPanelWrapper /></UnderDrawer>
                  </CommandPaletteProvider>
                </PageTitleProvider>
              </SidebarProvider>
            </TooltipProvider>
          </ChatPanelProvider>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  )
  return {
    menu: screen.getByRole('button', { name: 'Main navigation' }),
    aside: screen.getByRole('complementary', { name: 'Main navigation' }),
    header: screen.getByRole('banner'),
    page: screen.getByTestId('page'),
    chatLayer: screen.getByTestId('chat-layer'),
    overlay: () => container.querySelector<HTMLElement>('div.fixed.inset-0'),
  }
}

// The tests move a fake clock on themselves, so any focus that would come late has come
const setupUser = () => userEvent.setup({ advanceTimers: vi.advanceTimersByTime })
const later = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms))

const SHORTCUT = '{Control>}{Shift>}C{/Shift}{/Control}'

/** Each element focus moves to from now on, in order. */
function focusMoves() {
  const moves: Element[] = []
  const onFocusIn = (e: FocusEvent) => moves.push(e.target as Element)
  document.addEventListener('focusin', onFocusIn)
  return { moves, stop: () => document.removeEventListener('focusin', onFocusIn) }
}

function onWidth(wide: boolean) {
  beforeEach(() => {
    width.wide = wide
    vi.spyOn(window, 'matchMedia').mockImplementation(fakeMatchMedia)
    vi.useFakeTimers({ shouldAdvanceTime: true })
    // user-event wraps focus() the first time it's set up: set it up before the spy, so the spy wraps it
    userEvent.setup()
    focusAsBrowsersDo()
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.mocked(HTMLElement.prototype.focus).mockRestore()
    vi.mocked(window.matchMedia).mockRestore()
    width.listeners.clear()
  })
}

describe('The phone drawer, below md: a disclosure the menu button opens and closes', () => {
  onWidth(false)
  beforeEach(() => {
    // The command palette's list measures itself with ResizeObserver, which jsdom hasn't
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it("toggles from the menu button, which is named as the drawer is, names the drawer's id, and says whether it's open", async () => {
    const user = setupUser()
    const { menu, aside } = renderApp()
    expect(menu).toHaveAttribute('aria-expanded', 'false')
    expect(document.getElementById(menu.getAttribute('aria-controls')!)).toBe(aside)
    await user.click(menu)
    expect(menu).toHaveAttribute('aria-expanded', 'true')
    expect(aside).not.toHaveAttribute('inert')
    // Opening leaves focus on the button
    expect(menu).toHaveFocus()
    await user.click(menu)
    expect(menu).toHaveAttribute('aria-expanded', 'false')
    expect(aside).toHaveAttribute('inert', '')
    expect(menu).toHaveFocus()
  })

  it('makes the page and the chat panel under its overlay inert while it is open, and neither once it closes', async () => {
    const user = setupUser()
    const { menu, aside, header, page, chatLayer, overlay } = renderApp()
    expect([page, chatLayer].map(isInert)).toEqual([false, false])
    await user.click(menu)
    expect(page).toHaveAttribute('inert', '')
    expect(chatLayer).toHaveAttribute('inert', '')
    // No Tab trap and no aria-modal: the top bar and the drawer stay reachable
    expect([header, aside].map(isInert)).toEqual([false, false])
    expect(screen.queryByRole('dialog')).toBeNull()
    await user.click(menu)
    expect([page, chatLayer].map(isInert)).toEqual([false, false])
    // Closed with the overlay, the same
    await user.click(menu)
    await user.click(overlay()!)
    expect([page, chatLayer].map(isInert)).toEqual([false, false])
  })

  it.each([
    ['the page', 'Notes'],
    ['the chat panel', 'Ask a question'],
  ])('sends focus left in %s to the menu button as it opens over it, after a click that leaves focus where it was', async (_, box) => {
    if (box === 'Ask a question') localStorage.setItem('agenttel_chat_open', 'true')
    const { menu, page, chatLayer } = renderApp()
    const field = screen.getByRole('textbox', { name: box })
    act(() => field.focus())
    expect(field).toHaveFocus()
    // Safari's click doesn't move focus to the button
    fireEvent.click(menu)
    expect([page, chatLayer].map(isInert)).toEqual([true, true])
    expect(menu).toHaveFocus()
  })

  it('closes on Escape from the top bar, and focus stays where it is there', async () => {
    const user = setupUser()
    const { menu, aside } = renderApp()
    await user.click(menu)
    await user.keyboard('{Escape}')
    expect(aside).toHaveAttribute('inert', '')
    expect(menu).toHaveAttribute('aria-expanded', 'false')
    expect(menu).toHaveFocus()
    await user.click(menu)
    const bell = screen.getByRole('button', { name: 'Notifications' })
    act(() => bell.focus())
    await user.keyboard('{Escape}')
    expect(aside).toHaveAttribute('inert', '')
    expect(bell).toHaveFocus()
  })

  it('closes on Escape from a link in it, and focus goes to the menu button', async () => {
    const user = setupUser()
    const { menu, aside } = renderApp()
    await user.click(menu)
    const slos = within(aside).getByRole('link', { name: 'SLOs' })
    act(() => slos.focus())
    await user.keyboard('{Escape}')
    expect(aside).toHaveAttribute('inert', '')
    expect(menu).toHaveFocus()
    expect(screen.getByTestId('where')).toHaveTextContent('/decisions')
  })

  it('stays open on an Escape something nearer took first (defaultPrevented)', async () => {
    const user = setupUser()
    const { menu, aside } = renderApp()
    await user.click(menu)
    const slos = within(aside).getByRole('link', { name: 'SLOs' })
    act(() => slos.focus())
    const take = (e: KeyboardEvent) => { if (e.key === 'Escape') e.preventDefault() }
    document.addEventListener('keydown', take, true)
    try {
      await user.keyboard('{Escape}')
    } finally {
      document.removeEventListener('keydown', take, true)
    }
    expect(aside).not.toHaveAttribute('inert')
    expect(slos).toHaveFocus()
    await user.keyboard('{Escape}')
    expect(aside).toHaveAttribute('inert', '')
  })

  it('marks the Escape it closes on taken, for any listener after it', async () => {
    const user = setupUser()
    const { menu, aside } = renderApp()
    await user.click(menu)
    const seen: boolean[] = []
    const note = (e: KeyboardEvent) => { if (e.key === 'Escape') seen.push(e.defaultPrevented) }
    window.addEventListener('keydown', note)
    try {
      await user.keyboard('{Escape}')
    } finally {
      window.removeEventListener('keydown', note)
    }
    expect(aside).toHaveAttribute('inert', '')
    expect(seen).toEqual([true])
  })

  it('leaves Escape alone while it is closed: a listener after it sees the key not taken', async () => {
    const user = setupUser()
    const { menu } = renderApp()
    const seen: boolean[] = []
    const note = (e: KeyboardEvent) => { if (e.key === 'Escape') seen.push(e.defaultPrevented) }
    // Each time listening after anything the drawer listens with: at load, and once it has opened and closed
    const pressEscape = async () => {
      window.addEventListener('keydown', note)
      try {
        await user.keyboard('{Escape}')
      } finally {
        window.removeEventListener('keydown', note)
      }
    }
    await pressEscape()
    await user.click(menu)
    await user.click(menu)
    await pressEscape()
    expect(seen).toEqual([false, false])
    expect(menu).toHaveAttribute('aria-expanded', 'false')
  })

  it("closes from its Ask Agent, as from its links, and the chat's question box takes focus and keeps it", async () => {
    const user = setupUser()
    const { menu, aside, overlay } = renderApp()
    await user.click(menu)
    await user.click(within(aside).getByRole('button', { name: 'Ask Agent' }))
    expect(aside).toHaveAttribute('inert', '')
    expect(menu).toHaveAttribute('aria-expanded', 'false')
    expect(overlay()).toBeNull()
    await later(200)
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    expect(isInert(box)).toBe(false)
    expect(box).toHaveFocus()
    // The drawer's close step doesn't take focus back from the question box later
    await later(2000)
    expect(box).toHaveFocus()
    // Closed from inside, the chat sends focus to its opener, the drawer's Ask Agent, which is in the closed drawer
    // now: so on to the menu button
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(menu).toHaveFocus()
  })

  it('asks the chat, open already under its overlay, for its question box again from its Ask Agent', async () => {
    localStorage.setItem('agenttel_chat_open', 'true')
    const user = setupUser()
    const { menu, aside } = renderApp()
    // Open at load, it takes no focus: none as it's drawn (focus is on the page's body), and focus put on the page then
    // stays there; the person then puts it in its question box
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    expect(box).not.toHaveFocus()
    expect(document.activeElement).toBe(document.body)
    const onPage = screen.getByRole('button', { name: 'On the page' })
    act(() => onPage.focus())
    await later(200)
    expect(onPage).toHaveFocus()
    await user.click(box)
    expect(box).toHaveFocus()
    await user.click(menu)
    expect(menu).toHaveFocus()
    await user.click(within(aside).getByRole('button', { name: 'Ask Agent' }))
    expect(aside).toHaveAttribute('inert', '')
    await later(200)
    expect(isInert(box)).toBe(false)
    expect(box).toHaveFocus()
    // The drawer's close step doesn't take focus back from the question box later
    await later(2000)
    expect(box).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(menu).toHaveFocus()
  })

  it("makes its Ask Agent the open chat's way back when it asks for it again", async () => {
    const user = setupUser()
    const { menu, aside } = renderApp()
    // Opened from the page first: the page's button is its way back
    await user.click(screen.getByRole('button', { name: 'Ask about this page' }))
    await later(200)
    await user.click(menu)
    await user.click(within(aside).getByRole('button', { name: 'Ask Agent' }))
    await later(200)
    expect(screen.getByRole('textbox', { name: 'Ask a question' })).toHaveFocus()
    // Now it's the drawer's Ask Agent, in the closed drawer again: so on to the menu button
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(menu).toHaveFocus()
  })

  it.each([
    ['closed', false],
    ['open already, under its overlay', true],
  ])('puts focus from its Ask Agent straight in the question box of the chat %s: no stop on the menu button', async (_, openAtLoad) => {
    if (openAtLoad) localStorage.setItem('agenttel_chat_open', 'true')
    const user = setupUser()
    const { menu, aside } = renderApp()
    await later(200)
    await user.click(menu)
    const ask = within(aside).getByRole('button', { name: 'Ask Agent' })
    act(() => ask.focus())
    const { moves, stop } = focusMoves()
    await user.keyboard('{Enter}')
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    // At once, as the drawer goes: the drawer leaves focus to the chat, and the chat doesn't wait its 200 ms
    expect(box).toHaveFocus()
    await later(2000)
    stop()
    expect(moves).toEqual([box])
    expect(menu).toHaveAttribute('aria-expanded', 'false')
  })

  it('closes first when the chat opens by its shortcut, with focus in it, and the question box takes focus at once', async () => {
    const user = setupUser()
    const { menu, aside, chatLayer, overlay } = renderApp()
    await user.click(menu)
    act(() => within(aside).getByRole('link', { name: 'SLOs' }).focus())
    const { moves, stop } = focusMoves()
    await user.keyboard(SHORTCUT)
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    expect(aside).toHaveAttribute('inert', '')
    expect(overlay()).toBeNull()
    expect(isInert(chatLayer)).toBe(false)
    expect(box).toHaveFocus()
    await later(2000)
    stop()
    expect(moves).toEqual([box])
  })

  it('closes first when the shortcut is pressed over the chat open under it, and the question box takes focus at once: the chat stays open', async () => {
    const user = setupUser()
    const { menu, aside, chatLayer, overlay } = renderApp()
    await user.click(screen.getByRole('button', { name: 'Ask about this page' }))
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    expect(box).toHaveFocus()
    // The drawer opens over the chat, which stays open under its overlay
    await user.click(menu)
    expect(menu).toHaveAttribute('aria-expanded', 'true')
    expect(isInert(chatLayer)).toBe(true)
    act(() => within(aside).getByRole('link', { name: 'SLOs' }).focus())
    const { moves, stop } = focusMoves()
    await user.keyboard(SHORTCUT)
    expect(aside).toHaveAttribute('inert', '')
    expect(menu).toHaveAttribute('aria-expanded', 'false')
    expect(overlay()).toBeNull()
    expect(isInert(chatLayer)).toBe(false)
    expect(isInert(box)).toBe(false)
    expect(box).toHaveFocus()
    await later(2000)
    stop()
    expect(moves).toEqual([box])
    // With nothing over it now, the next one closes the chat, as it always has
    await user.keyboard(SHORTCUT)
    expect(isInert(box)).toBe(true)
    expect(menu).toHaveFocus()
  })

  it("closes first when the chat opens from the command palette's Open Chat, and the question box takes focus", async () => {
    const user = setupUser()
    const { menu, aside, chatLayer, overlay } = renderApp()
    await user.click(menu)
    act(() => within(aside).getByRole('link', { name: 'SLOs' }).focus())
    await user.keyboard('{Control>}k{/Control}')
    const { moves, stop } = focusMoves()
    await user.click(await screen.findByRole('option', { name: 'Open Chat' }))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(aside).toHaveAttribute('inert', '')
    expect(overlay()).toBeNull()
    expect(isInert(chatLayer)).toBe(false)
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    expect(box).toHaveFocus()
    await later(2000)
    stop()
    expect(box).toHaveFocus()
    expect(moves).not.toContain(menu)
  })

  it('closes its own ways as before once it has given way to the chat: focus in it goes to the menu button', async () => {
    const user = setupUser()
    const { menu, aside } = renderApp()
    await user.click(menu)
    await user.click(within(aside).getByRole('button', { name: 'Ask Agent' }))
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(menu).toHaveFocus()
    await user.click(menu)
    act(() => within(aside).getByRole('link', { name: 'SLOs' }).focus())
    await user.keyboard('{Escape}')
    expect(aside).toHaveAttribute('inert', '')
    expect(menu).toHaveFocus()
  })

  it('closes as the command palette moves to another page, and focus is that page\'s to place', async () => {
    const user = setupUser()
    const { menu, aside, page, overlay } = renderApp()
    await user.click(menu)
    act(() => within(aside).getByRole('link', { name: 'SLOs' }).focus())
    await user.keyboard('{Control>}k{/Control}')
    await user.click(await screen.findByRole('option', { name: 'Traces' }))
    expect(screen.getByTestId('where')).toHaveTextContent('/traces')
    expect(aside).toHaveAttribute('inert', '')
    expect(menu).toHaveAttribute('aria-expanded', 'false')
    expect(overlay()).toBeNull()
    expect(isInert(page)).toBe(false)
    // Focus wasn't in the drawer as it closed, but in the palette: it doesn't go to the menu button
    expect(menu).not.toHaveFocus()
  })

  it.each([
    ['in it', 'goes to the menu button'],
    ['on the top bar', 'stays there'],
  ])('closes on Back, and focus %s %s', async where => {
    const user = setupUser()
    const { menu, aside, page } = renderApp(['/slos', '/decisions'])
    await user.click(menu)
    const bell = screen.getByRole('button', { name: 'Notifications' })
    const from = where === 'in it' ? within(aside).getByRole('link', { name: 'Traces' }) : bell
    act(() => from.focus())
    act(() => navigateTo(-1))
    expect(screen.getByTestId('where')).toHaveTextContent('/slos')
    expect(aside).toHaveAttribute('inert', '')
    expect(isInert(page)).toBe(false)
    expect(where === 'in it' ? menu : bell).toHaveFocus()
    // Back on the page it was opened on, it stays closed
    act(() => navigateTo(1))
    expect(screen.getByTestId('where')).toHaveTextContent('/decisions')
    expect(menu).toHaveAttribute('aria-expanded', 'false')
  })

  it('closes as the window widens past md, where nothing is inert, and is closed when it narrows again', async () => {
    const user = setupUser()
    const { menu, aside, page, chatLayer, overlay } = renderApp()
    await user.click(menu)
    const slos = within(aside).getByRole('link', { name: 'SLOs' })
    act(() => slos.focus())
    expect(page).toHaveAttribute('inert', '')
    resize(true)
    // From md up the sidebar is shown, and no drawer is left open: no overlay, and the page takes focus again
    expect([aside, page, chatLayer].map(isInert)).toEqual([false, false, false])
    expect(overlay()).toBeNull()
    expect(menu).toHaveAttribute('aria-expanded', 'false')
    // Focus in the sidebar stays where it is, shown as it is
    expect(slos).toHaveFocus()
    const onPage = screen.getByRole('button', { name: 'On the page' })
    act(() => onPage.focus())
    expect(onPage).toHaveFocus()
    act(() => slos.focus())
    resize(false)
    // Narrowed again, it's the closed drawer: inert, with no overlay, and focus in it goes to the menu button
    expect(aside).toHaveAttribute('inert', '')
    expect(menu).toHaveAttribute('aria-expanded', 'false')
    expect(overlay()).toBeNull()
    expect([page, chatLayer].map(isInert)).toEqual([false, false])
    expect(menu).toHaveFocus()
  })

  it("stays open as the page changes only its URL's query (its range): the same page", async () => {
    const user = setupUser()
    const { menu, aside } = renderApp()
    await user.click(menu)
    act(() => navigateTo('/decisions?from=now-1h'))
    expect(aside).not.toHaveAttribute('inert')
    expect(menu).toHaveAttribute('aria-expanded', 'true')
  })

  it('sends focus from the chat, open at load and closed from inside, to the menu button', async () => {
    localStorage.setItem('agenttel_chat_open', 'true')
    const user = setupUser()
    const { menu } = renderApp()
    // It takes no focus as it's drawn: none in its question box then (focus is on the page's body), and focus put on
    // the page then stays there; the person then puts it in its question box
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    expect(box).not.toHaveFocus()
    expect(document.activeElement).toBe(document.body)
    const onPage = screen.getByRole('button', { name: 'On the page' })
    act(() => onPage.focus())
    await later(200)
    expect(box).not.toHaveFocus()
    expect(onPage).toHaveFocus()
    await user.click(box)
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(menu).toHaveFocus()
  })

  it("leaves the open chat the way back of the panel it took over from, when the chat opens again in the drawer's place", async () => {
    const user = setupUser()
    const { menu } = renderApp(['/decisions'], { panel: true })
    // The chat takes over from the panel on the right, opened from inside it: its way back is the panel's
    act(() => screen.getByRole('button', { name: 'In the panel' }).focus())
    await user.keyboard(SHORTCUT)
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    expect(screen.queryByRole('complementary', { name: 'Beside the page' })).toBeNull()
    expect(box).toHaveFocus()
    // The drawer opens over the chat, and the command palette's Open Chat opens the chat again: only the drawer closes
    await user.click(menu)
    expect(menu).toHaveAttribute('aria-expanded', 'true')
    await user.keyboard('{Control>}k{/Control}')
    await user.click(await screen.findByRole('option', { name: 'Open Chat' }))
    expect(menu).toHaveAttribute('aria-expanded', 'false')
    expect(box).toHaveFocus()
    // Closed, it goes back where the panel's own way back goes, not to the menu button
    await user.keyboard('{Escape}')
    expect(screen.getByRole('button', { name: 'On the page' })).toHaveFocus()
  })
})

describe('The sidebar, md and up', () => {
  onWidth(true)
  beforeEach(() => {
    // The command palette's list measures itself with ResizeObserver, which jsdom hasn't
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  it('makes no layer inert and leaves Escape alone: there is no drawer to open', async () => {
    const user = setupUser()
    const { menu, aside, page, chatLayer, overlay } = renderApp()
    // The menu button isn't rendered from md up (md:hidden); jsdom draws no CSS, so it can still be clicked here
    await user.click(menu)
    expect(menu).toHaveAttribute('aria-expanded', 'false')
    expect(overlay()).toBeNull()
    expect([aside, page, chatLayer].map(isInert)).toEqual([false, false, false])
    const seen: boolean[] = []
    const note = (e: KeyboardEvent) => { if (e.key === 'Escape') seen.push(e.defaultPrevented) }
    window.addEventListener('keydown', note)
    try {
      await user.keyboard('{Escape}')
    } finally {
      window.removeEventListener('keydown', note)
    }
    expect(seen).toEqual([false])
    expect([aside, page, chatLayer].map(isInert)).toEqual([false, false, false])
  })

  it("puts focus from Ask Agent in an open chat's question box, and becomes the chat's way back", async () => {
    localStorage.setItem('agenttel_chat_open', 'true')
    const user = setupUser()
    const { aside } = renderApp()
    await later(200)
    const ask = within(aside).getByRole('button', { name: 'Ask Agent' })
    await user.click(ask)
    await later(200)
    expect(screen.getByRole('textbox', { name: 'Ask a question' })).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(ask).toHaveFocus()
  })

  it.each([
    ['closed', false],
    ['open already', true],
  ])("puts focus from the command palette's Open Chat straight in the question box of the chat %s: no stop on the page body", async (_, openAtLoad) => {
    if (openAtLoad) localStorage.setItem('agenttel_chat_open', 'true')
    const user = setupUser()
    renderApp()
    await later(200)
    const onPage = screen.getByRole('button', { name: 'On the page' })
    act(() => onPage.focus())
    await user.keyboard('{Control>}k{/Control}')
    await user.keyboard('Open Chat')
    expect(await screen.findByRole('option', { name: 'Open Chat' })).toHaveAttribute('aria-selected', 'true')
    const { moves, stop } = focusMoves()
    await user.keyboard('{Enter}')
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    expect(screen.queryByRole('dialog')).toBeNull()
    // As the palette goes, not 200 ms on, after focus has dropped to the page's body
    expect(box).toHaveFocus()
    await later(2000)
    stop()
    expect(box).toHaveFocus()
    expect(moves).toEqual([box])
  })
})

describe('The command palette, closed without running an action', () => {
  onWidth(true)
  beforeEach(() => {
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    document.removeEventListener('mousedown', clickFocusesNoButton, true)
  })

  const PALETTE = '{Control>}k{/Control}'
  const palette = () => screen.queryByRole('dialog')
  // A click as Safari's, and Firefox's on macOS: it focuses no button, so focus stays where it was (a click moves focus
  // as its mousedown's default)
  function clickFocusesNoButton(e: MouseEvent) {
    if ((e.target as Element).closest('button')) e.preventDefault()
  }
  /** The top bar's Search, clicked where a click focuses no button: it opens the palette, and focus stays where it was. */
  async function clickSearchFocusingNothing(user: ReturnType<typeof setupUser>) {
    document.addEventListener('mousedown', clickFocusesNoButton, true)
    const search = screen.getByRole('button', { name: 'Search (⌘K)' })
    const { moves, stop } = focusMoves()
    await user.click(search)
    stop()
    expect(palette()).not.toBeNull()
    expect(moves).not.toContain(search)
    return search
  }
  // Radix gives focus back a moment after the palette goes
  const gone = async () => {
    await later(50)
    expect(palette()).toBeNull()
  }
  // The ways it closes without an action: Escape, a click outside it (on its overlay), and Ctrl+K again
  const closers: [string, (user: ReturnType<typeof setupUser>) => Promise<void>][] = [
    ['Escape', user => user.keyboard('{Escape}')],
    ['a click outside it', user => user.click(document.querySelector<HTMLElement>('.z-\\[400\\]')!)],
    ['Ctrl+K again', user => user.keyboard(PALETTE)],
  ]

  it.each(closers)("by %s, gives focus back to the chat's question box it was opened from; Escape then closes the chat", async (_, close) => {
    const user = setupUser()
    renderApp()
    const opener = screen.getByRole('button', { name: 'Ask about this page' })
    await user.click(opener)
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    await user.type(box, 'is checkout ok?')
    await user.keyboard(PALETTE)
    expect(palette()).not.toBeNull()
    expect(box).not.toHaveFocus()
    // Every way focus goes into the box scrolls nothing: this one too. focusAsBrowsersDo's spy sees every element's
    // focus(), so read the box's calls from here on
    const focus = vi.mocked(HTMLElement.prototype.focus)
    focus.mockClear()
    await close(user)
    await gone()
    expect(box).toHaveFocus()
    const intoBox = focus.mock.calls.filter((_, i) => focus.mock.contexts[i] === box)
    expect(intoBox).not.toEqual([])
    expect(intoBox).toEqual(intoBox.map(() => [expect.objectContaining({ preventScroll: true })]))
    expect(box).toHaveValue('is checkout ok?')
    // Back in its box, the next Escape is the chat's own: it closes, focus back on its opener
    await user.keyboard('{Escape}')
    expect(isInert(box)).toBe(true)
    expect(opener).toHaveFocus()
  })

  it.each(closers)('by %s, gives focus back to the control on the page it was opened from', async (_, close) => {
    const user = setupUser()
    renderApp()
    const onPage = screen.getByRole('button', { name: 'On the page' })
    act(() => onPage.focus())
    await user.keyboard(PALETTE)
    expect(onPage).not.toHaveFocus()
    await close(user)
    await gone()
    expect(onPage).toHaveFocus()
  })

  // Search names itself its opener: back there whether a click focuses it or not (user-event's does, as a click does
  // everywhere but in Safari and in Firefox on macOS; see below for where it doesn't)
  it("gives focus back to the top bar's Search when that opened it", async () => {
    const user = setupUser()
    renderApp()
    const search = screen.getByRole('button', { name: 'Search (⌘K)' })
    await user.click(search)
    expect(palette()).not.toBeNull()
    await user.keyboard('{Escape}')
    await gone()
    expect(search).toHaveFocus()
  })

  it("names the top bar's Search its opener for that opening alone: opened next by Ctrl+K from a control on the page, it gives focus back there", async () => {
    const user = setupUser()
    renderApp()
    const search = await clickSearchFocusingNothing(user)
    await user.keyboard('{Escape}')
    await gone()
    expect(search).toHaveFocus()
    const onPage = screen.getByRole('button', { name: 'On the page' })
    act(() => onPage.focus())
    await user.keyboard(PALETTE)
    await user.keyboard('{Escape}')
    await gone()
    expect(onPage).toHaveFocus()
  })

  // The way back is the opener Search named, which can't take focus now: focus stays where it falls, not on what had it
  it.each([
    ['gone from the page', (search: HTMLElement) => search.remove()],
    ['inert', (search: HTMLElement) => search.setAttribute('inert', '')],
  ])("leaves focus on the page body when the top bar's Search that opened it is %s as it closes, not on the control on the page focus stayed on", async (_, lose) => {
    const user = setupUser()
    renderApp()
    const onPage = screen.getByRole('button', { name: 'On the page' })
    act(() => onPage.focus())
    const search = await clickSearchFocusingNothing(user)
    lose(search)
    await user.keyboard('{Escape}')
    await gone()
    expect(search).not.toHaveFocus()
    expect(onPage).not.toHaveFocus()
    expect(document.activeElement).toBe(document.body)
  })

  it.each([
    ['Open Chat: its question box', 'Open Chat'],
    ['a page picked: the new page’s to place', 'SLOs'],
  ])("opened from the top bar's Search, leaves focus to the action it runs, %s", async (_, pick) => {
    const user = setupUser()
    renderApp()
    const search = await clickSearchFocusingNothing(user)
    await user.keyboard(pick)
    await user.click(await screen.findByRole('option', { name: new RegExp(`^${pick}`) }))
    await gone()
    await later(200)
    expect(search).not.toHaveFocus()
    if (pick === 'SLOs') expect(screen.getByTestId('where')).toHaveTextContent('/slos')
    else expect(screen.getByRole('textbox', { name: 'Ask a question' })).toHaveFocus()
  })

  it('leaves focus on the page body when what had it went inert while it was open: the chat closed by its shortcut', async () => {
    const user = setupUser()
    renderApp()
    await user.click(screen.getByRole('button', { name: 'Ask about this page' }))
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    await user.keyboard(PALETTE)
    await user.keyboard(SHORTCUT)
    expect(isInert(box)).toBe(true)
    await user.keyboard('{Escape}')
    await gone()
    expect(box).not.toHaveFocus()
    expect(document.activeElement).toBe(document.body)
  })

  it('leaves focus to the action it runs: a page picked is the new page’s to place, not the control it was opened from', async () => {
    const user = setupUser()
    renderApp()
    const onPage = screen.getByRole('button', { name: 'On the page' })
    act(() => onPage.focus())
    await user.keyboard(PALETTE)
    await user.keyboard('SLOs')
    await user.click(await screen.findByRole('option', { name: /^SLOs/ }))
    await gone()
    expect(screen.getByTestId('where')).toHaveTextContent('/slos')
    expect(onPage).not.toHaveFocus()
  })

  it('after an action run, opened again and closed without one, gives focus back: the action was the last opening’s', async () => {
    const user = setupUser()
    renderApp()
    await user.keyboard(PALETTE)
    await user.keyboard('SLOs')
    await user.click(await screen.findByRole('option', { name: /^SLOs/ }))
    await gone()
    expect(screen.getByTestId('where')).toHaveTextContent('/slos')
    const onPage = screen.getByRole('button', { name: 'On the page' })
    act(() => onPage.focus())
    await user.keyboard(PALETTE)
    expect(onPage).not.toHaveFocus()
    await user.keyboard('{Escape}')
    await gone()
    expect(onPage).toHaveFocus()
  })

  describe('the focus ring where it gives focus back', () => {
    // What each element's focus() was last asked for its ring, as a browser that knows focusVisible reads it; and, as
    // focusAsBrowsersDo does, no focus for what a browser won't focus
    let asked: Map<Element, boolean | undefined>
    beforeEach(() => {
      asked = new Map()
      vi.mocked(HTMLElement.prototype.focus).mockImplementation(function (this: HTMLElement, options?: FocusOptions) {
        if (this.closest('[inert], [hidden]')) return
        asked.set(this, (options as { focusVisible?: boolean } | undefined)?.focusVisible)
        realFocus.call(this, options)
      })
    })

    type User = ReturnType<typeof setupUser>
    const outside = () => document.querySelector<HTMLElement>('.z-\\[400\\]')!
    // Each way it closes without an action, and whether that's from a key
    const kinds: [string, boolean, (user: User) => Promise<void>][] = [
      ['Escape', true, user => user.keyboard('{Escape}')],
      ['Ctrl+K again', true, user => user.keyboard(PALETTE)],
      ['a click outside it', false, user => user.click(outside())],
      ['a tap outside it', false, user => user.pointer([{ keys: '[TouchA]', target: outside() }])],
    ]
    // Each place it gives focus back to, and how it's opened from there
    const openers: [string, (user: User) => Promise<HTMLElement>][] = [
      ['a control on the page with focus', async user => {
        const onPage = screen.getByRole('button', { name: 'On the page' })
        act(() => onPage.focus())
        await user.keyboard(PALETTE)
        return onPage
      }],
      ["the top bar's Search, clicked", async user => {
        const search = screen.getByRole('button', { name: 'Search (⌘K)' })
        await user.click(search)
        return search
      }],
      // Safari's click, and Firefox's on macOS: focus on the page's body, or on a control on the page, as it opens
      ["the top bar's Search, clicked where a click focuses no button", clickSearchFocusingNothing],
      ["the top bar's Search, clicked where a click focuses no button, focus left on a control on the page", async user => {
        act(() => screen.getByRole('button', { name: 'On the page' }).focus())
        return clickSearchFocusingNothing(user)
      }],
    ]

    it.each(openers.flatMap(([opener, open]) => kinds.map(([kind, key, close]) => [kind, opener, key, open, close] as const)))(
      'by %s, gives focus back to %s with its ring shown only after a key',
      async (_, __, key, open, close) => {
        const user = setupUser()
        renderApp()
        const back = await open(user)
        expect(palette()).not.toBeNull()
        asked.clear()
        await close(user)
        await gone()
        expect(back).toHaveFocus()
        expect(asked.has(back)).toBe(true)
        expect(asked.get(back)).toBe(key)
      },
    )

    // A field a person types into shows its ring however focus comes to it, as browsers always draw it there
    it.each(kinds)("by %s, gives focus back to the chat's question box with its ring: asked for after a key, the browser's own after a pointer", async (_, key, close) => {
      const user = setupUser()
      renderApp()
      await user.click(screen.getByRole('button', { name: 'Ask about this page' }))
      const box = screen.getByRole('textbox', { name: 'Ask a question' })
      await user.type(box, 'is checkout ok?')
      await user.keyboard(PALETTE)
      asked.clear()
      await close(user)
      await gone()
      expect(box).toHaveFocus()
      expect(asked.has(box)).toBe(true)
      expect(asked.get(box)).toBe(key ? true : undefined)
    })
  })
})
