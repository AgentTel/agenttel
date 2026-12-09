import { useRef, useState, type ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { toast } from 'sonner'
import { toastDone } from '@/ui/toast'
import { Toasts } from '@/ui/Toasts'

// A registry with suggestions for its own pages, as an extension declares them
vi.mock('@extensions', () => ({
  extensions: {
    chat: {},
    chatSuggestions: [{ matches: (page: string) => page.includes('runbook'), questions: ['Which runbook ran last?'] }],
  },
}))
vi.mock('../../hooks/useChat', () => ({
  useChat: () => ({ messages: [], isLoading: false, sendMessage: vi.fn(), addMessage: vi.fn() }),
}))

import { ChatPanel, type ChatPanelContext } from '../ChatPanel'
import { ChatPanelWrapper } from '../ChatPanelWrapper'
import { ChatPanelProvider, useChatPanel, useRightPanel } from '../../contexts/ChatPanelContext'
import { SidebarProvider, useSidebar } from '../layout/SidebarContext'
import { Tooltip, TooltipProvider } from '../Tooltip'
import { DrillPanel } from '../drill/DrillPanel'

// React warns about an attribute once, at the first render that earns it, so this listens from the start
const consoleError = vi.spyOn(console, 'error')

function open(context?: ChatPanelContext) {
  Element.prototype.scrollIntoView = () => {}
  render(
    <MemoryRouter>
      <ChatPanel isOpen onClose={() => {}} context={context} />
    </MemoryRouter>,
  )
}

describe('ChatPanel', () => {
  it('says what answers draw on: agents, services and SLOs', () => {
    open()
    expect(screen.getByText('Questions are answered using context from your agents, services and SLOs.')).toBeInTheDocument()
  })

  it("suggests Home's two questions on Home", () => {
    open({ page: '/' })
    expect(screen.getAllByRole('button').map(b => b.textContent).filter(t => t?.endsWith('?'))).toEqual([
      "What's the current reliability status?",
      'Which agents need attention?',
    ])
  })

  it("suggests an extension's questions on its own pages", () => {
    open({ page: 'runbook-detail' })
    expect(screen.getByRole('button', { name: /Which runbook ran last\?/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /What should I focus on\?/ })).not.toBeInTheDocument()
  })

  it("keeps core's suggestions on core's pages", () => {
    open({ page: 'slos' })
    expect(screen.getByRole('button', { name: /Which SLOs are burning\?/ })).toBeInTheDocument()
  })

  it('names the context the way the caller labels it, after a service', () => {
    open({ page: 'runbook-detail', label: 'Runbook #42' })
    expect(screen.getByText('Context: Runbook #42')).toBeInTheDocument()
  })

  it('names the service first, when the caller gives both', () => {
    open({ page: 'runbook-detail', service: 'checkout', label: 'Runbook #42' })
    expect(screen.getByText('Context: checkout')).toBeInTheDocument()
  })

  it('slides in and out at the window’s edge, and with its slide off opens and closes at once', () => {
    Element.prototype.scrollIntoView = () => {}
    const panel = (slide?: boolean) => (
      <MemoryRouter>
        <ChatPanel isOpen={false} slide={slide} onClose={() => {}} />
      </MemoryRouter>
    )
    const { rerender } = render(panel())
    const root = () => screen.getByRole('textbox', { name: 'Ask a question', hidden: true }).closest('.fixed')
    expect(root()).toHaveClass('translate-x-full', 'transition-transform')
    rerender(panel(false))
    expect(root()).toHaveClass('translate-x-full', 'transition-none')
    expect(root()).not.toHaveClass('transition-transform')
  })
})

describe('ChatPanel focus', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  const panel = (isOpen: boolean, focusRequest?: number) => (
    <MemoryRouter>
      <ChatPanel isOpen={isOpen} focusRequest={focusRequest} onClose={() => {}} />
    </MemoryRouter>
  )

  it.each([
    ['opened', false],
    ['opened again while open', true],
  ])('%s by its context (focusRequest), puts focus in its question box at once, and only once', (_, openAlready) => {
    vi.useFakeTimers()
    Element.prototype.scrollIntoView = () => {}
    const { rerender } = render(panel(openAlready, openAlready ? 1 : 0))
    act(() => vi.advanceTimersByTime(250))
    act(() => (document.activeElement as HTMLElement | null)?.blur())
    const moves: Element[] = []
    const onFocusIn = (e: FocusEvent) => moves.push(e.target as Element)
    document.addEventListener('focusin', onFocusIn)
    rerender(panel(true, openAlready ? 2 : 1))
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    expect(box).toHaveFocus()
    act(() => vi.advanceTimersByTime(250))
    expect(moves).toEqual([box])
    document.removeEventListener('focusin', onFocusIn)
  })

  // Open at load, restored as it was left, it's drawn, not opened: focus is the page's, or the person's
  it.each([
    ['left where the page puts it', false],
    ['moved by the person before 200 ms', true],
  ])('open at load, with nothing asking for it, takes no focus: it stays %s', (_, moved) => {
    vi.useFakeTimers()
    Element.prototype.scrollIntoView = () => {}
    render(
      <>
        <button>On the page</button>
        {panel(true)}
      </>,
    )
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    const onPage = screen.getByRole('button', { name: 'On the page' })
    // As it's drawn too, before the person moves focus
    expect(box).not.toHaveFocus()
    if (moved) {
      act(() => vi.advanceTimersByTime(100))
      act(() => onPage.focus())
    }
    act(() => vi.advanceTimersByTime(1000))
    expect(box).not.toHaveFocus()
    expect(document.activeElement).toBe(moved ? onPage : document.body)
  })

  // The box takes focus while the panel is still sliding in: scrolling it into view then would move the page, or a
  // scrolling box under the panel, in the middle of the slide. In view once the slide ends, it needs no scroll
  it('puts focus in its question box without scrolling, opened by its context (focusRequest)', () => {
    vi.useFakeTimers()
    Element.prototype.scrollIntoView = () => {}
    const { rerender } = render(panel(false))
    const focus = vi.spyOn(screen.getByRole('textbox', { name: 'Ask a question' }), 'focus')
    rerender(panel(true, 1))
    expect(focus.mock.calls).toEqual([[{ preventScroll: true }]])
  })

  it('puts focus back in its question box without scrolling as a suggestion fills it', () => {
    Element.prototype.scrollIntoView = () => {}
    render(panel(true))
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    const focus = vi.spyOn(box, 'focus')
    act(() => screen.getByRole('button', { name: /Which SLOs are burning\?/ }).click())
    expect(box).toHaveValue('Which SLOs are burning?')
    expect(focus.mock.calls).toEqual([[{ preventScroll: true }]])
  })
})

/**
 * A page with the panel: a control that opens it, asking for its question box as its context does (focusRequest), and
 * one elsewhere that closes it, as the shortcut can.
 */
function Page() {
  const [isOpen, setIsOpen] = useState(false)
  const [focusRequest, setFocusRequest] = useState(0)
  const open = () => {
    setIsOpen(true)
    setFocusRequest(n => n + 1)
  }
  return (
    <MemoryRouter>
      <button onClick={open}>Opener</button>
      <button onClick={() => setIsOpen(false)}>Elsewhere</button>
      <ChatPanel isOpen={isOpen} focusRequest={focusRequest} onClose={() => setIsOpen(false)} />
    </MemoryRouter>
  )
}

function renderPage() {
  Element.prototype.scrollIntoView = () => {}
  const { container } = render(<Page />)
  return container.lastElementChild as HTMLElement
}

const CONTROLS = 'a[href], button, input, select, textarea, [tabindex]'

// jsdom has no inert of its own, so these read the HTML rule: an element is inert when it or an ancestor has
// the attribute, and an inert element takes no focus and isn't read. The browser check runs Chromium's.
const isInert = (el: Element) => el.closest('[inert]') != null

// Opened, the panel puts focus in its question box at once. The tests that read focus move a fake clock on 200 ms
// first all the same, so any focus that would come late, on a busy machine or not, has come. The clock also follows
// real time, as Testing Library's own waits need.
function onFakeClock() {
  beforeEach(() => vi.useFakeTimers({ shouldAdvanceTime: true }))
  afterEach(() => vi.useRealTimers())
}
const setupUser = () => userEvent.setup({ advanceTimers: vi.advanceTimersByTime })

async function questionBoxHasFocus() {
  await act(() => vi.advanceTimersByTimeAsync(200))
  const textarea = screen.getByRole('textbox', { name: 'Ask a question' })
  expect(textarea).toHaveFocus()
  return textarea
}

/**
 * Open at load, the panel takes no focus: as it's drawn, focus is on the page's body, not in its question box; focus
 * put on another control on the page then stays there, 200 ms on too, and the person then puts it in the question box,
 * with a click. Called straight after the app is rendered, before anything else moves focus.
 */
async function clickIntoBox(user: ReturnType<typeof setupUser>) {
  const textarea = screen.getByRole('textbox', { name: 'Ask a question' })
  // As it's drawn, and not only 200 ms on: a box that took focus at once would have it here
  expect(textarea).not.toHaveFocus()
  expect(document.activeElement).toBe(document.body)
  const elsewhere = screen.getByRole('button', { name: 'Elsewhere' })
  act(() => elsewhere.focus())
  await act(() => vi.advanceTimersByTimeAsync(200))
  expect(textarea).not.toHaveFocus()
  expect(elsewhere).toHaveFocus()
  await user.click(textarea)
  expect(textarea).toHaveFocus()
  return textarea
}

describe('ChatPanel, closed', () => {
  onFakeClock()

  it('is inert, so none of its controls takes focus or is read', () => {
    const panel = renderPage()
    expect(panel).toHaveAttribute('inert', '')
    const controls = [...panel.querySelectorAll(CONTROLS)]
    expect(controls.map(c => c.getAttribute('aria-label') ?? c.textContent)).toEqual(expect.arrayContaining([
      'Close chat panel', 'Ask a question', 'Send message', 'What should I focus on?',
    ]))
    expect(controls.filter(c => !isInert(c))).toEqual([])
    // The page around it stays as it was
    expect(isInert(screen.getByRole('button', { name: 'Opener' }))).toBe(false)
  })

  it('opens without inert, Tab reaches its controls, and closing makes it inert again', async () => {
    const user = setupUser()
    const panel = renderPage()
    await user.click(screen.getByRole('button', { name: 'Opener' }))
    expect(panel).not.toHaveAttribute('inert')
    expect(panel.querySelector('[inert]')).toBeNull()
    // Opening puts focus in the question box, as before; Shift+Tab goes on through the panel
    await questionBoxHasFocus()
    await user.tab({ shift: true })
    expect(screen.getByRole('button', { name: 'Any pending approvals?' })).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Elsewhere' }))
    expect(panel).toHaveAttribute('inert', '')
  })

  it('sends focus that was in it back to the control that opened it', async () => {
    const user = setupUser()
    renderPage()
    const opener = screen.getByRole('button', { name: 'Opener' })
    await user.click(opener)
    await questionBoxHasFocus()
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(opener).toHaveFocus()
  })

  it('leaves focus that was elsewhere on the page where it is', async () => {
    const user = setupUser()
    renderPage()
    await user.click(screen.getByRole('button', { name: 'Opener' }))
    await questionBoxHasFocus()
    const elsewhere = screen.getByRole('button', { name: 'Elsewhere' })
    await user.click(elsewhere)
    expect(elsewhere).toHaveFocus()
  })

  it('gets no warning from React for its inert attribute, open or closed', async () => {
    const user = setupUser()
    renderPage()
    await user.click(screen.getByRole('button', { name: 'Opener' }))
    await user.click(screen.getByRole('button', { name: 'Elsewhere' }))
    expect(consoleError.mock.calls.filter(args => args.join(' ').includes('inert'))).toEqual([])
  })
})

interface SidebarProps { inert?: boolean; hidden?: boolean; collapsed?: boolean }

/**
 * The sidebar's chat button, registered with the panel as the sidebar does, and naming itself the chat's opener as it
 * opens it; collapsed, it's a tooltip's trigger.
 */
function SidebarButton({ inert, hidden, collapsed }: SidebarProps) {
  const { open, registerChatButton } = useChatPanel()
  const askAgent = (e: React.MouseEvent<HTMLButtonElement>) => open(undefined, { opener: e.currentTarget })
  return (
    <div inert={inert ? '' : undefined} hidden={hidden}>
      {collapsed ? (
        <Tooltip content="Ask Agent" side="right">
          <button ref={registerChatButton} onClick={askAgent} aria-label="Ask Agent" />
        </Tooltip>
      ) : (
        <button ref={registerChatButton} onClick={askAgent}>Ask Agent</button>
      )}
    </div>
  )
}

const SHORTCUT = '{Control>}{Shift>}C{/Shift}{/Control}'

describe('ChatPanel, closed with the shortcut', () => {
  onFakeClock()

  it('sends focus from its question box back to the control that opened it', async () => {
    Element.prototype.scrollIntoView = () => {}
    const user = setupUser()
    render(
      <MemoryRouter>
        <ChatPanelProvider>
          <SidebarProvider>
            <SidebarButton />
            <ChatPanelWrapper />
          </SidebarProvider>
        </ChatPanelProvider>
      </MemoryRouter>,
    )
    const opener = screen.getByRole('button', { name: 'Ask Agent' })
    await user.click(opener)
    const textarea = await questionBoxHasFocus()
    await user.keyboard(SHORTCUT)
    expect(textarea.closest('[inert]')).not.toBeNull()
    expect(opener).toHaveFocus()
  })
})

// The shortcuts dialog opens from wherever focus is when ? is pressed: that is where focus goes back to
describe('Keyboard shortcuts, opened with ?', () => {
  it('puts focus back where it was when it closes with Escape', async () => {
    Element.prototype.scrollIntoView = () => {}
    const user = userEvent.setup()
    render(
      <ChatPanelProvider>
        <SidebarProvider>
          <MemoryRouter>
            <SidebarButton />
            <ChatPanelWrapper />
            <button>On the page</button>
          </MemoryRouter>
        </SidebarProvider>
      </ChatPanelProvider>,
    )
    const opener = screen.getByRole('button', { name: 'On the page' })
    opener.focus()
    await user.keyboard('?')
    expect(screen.getByRole('dialog', { name: 'Keyboard Shortcuts' })).toBeInTheDocument()
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await waitFor(() => expect(opener).toHaveFocus())
  })
})

/** The command palette's Open Chat: it opens the panel and goes with the palette, as the real one does. */
function PaletteItem() {
  const { open } = useChatPanel()
  const [shown, setShown] = useState(true)
  if (!shown) return null
  return <button onClick={() => { open({ page: 'command-palette' }); setShown(false) }}>Open Chat</button>
}

/** A page's own button that opens the panel; `inert` is the page part it's in going inert since, as a drawer does. */
function PageButton({ inert }: { inert?: boolean }) {
  const { open } = useChatPanel()
  return (
    <div inert={inert ? '' : undefined}>
      <button onClick={() => open()}>Ask about this page</button>
    </div>
  )
}

/**
 * The top bar's menu button, which opens the phone's drawer, wired to the sidebar's context as TopBar's is; `hidden`
 * is how it is from md up, not rendered.
 */
function MenuButton({ hidden }: { hidden?: boolean }) {
  const { menuButtonRef } = useSidebar()
  return <button ref={menuButtonRef} hidden={hidden} aria-label="Main navigation" />
}

/** Opens the other panel on the right again from its page, as a bar click or Forward opens a drill-down. */
let reopenOther = () => {}

/**
 * A page with another panel on the right, as a chart's drill-down is, open at first: it closes as the chat opens in its
 * place (useRightPanel), and its own X sends focus back to the page's chart, its return target. `chart` is how the
 * chart is when the chat closes: shown, or gone from the page.
 */
function PageWithPanel({ chart }: { chart: 'shown' | 'gone' }) {
  const [open, setOpen] = useState(true)
  const chartRef = useRef<HTMLButtonElement>(null)
  reopenOther = () => setOpen(true)
  useRightPanel(() => setOpen(false), open, () => chartRef.current)
  return (
    <>
      {chart === 'shown' && <button ref={chartRef}>The chart</button>}
      {open && (
        <aside aria-label="The other panel">
          <button onClick={() => setOpen(false)}>Close the other panel</button>
        </aside>
      )}
    </>
  )
}

interface AppProps {
  sidebar?: SidebarProps
  menu?: 'shown' | 'hidden'
  palette?: boolean
  page?: 'shown' | 'inert' | 'gone'
  other?: 'shown' | 'gone'
  children?: ReactNode
}

/** The app around the panel, in App's order: the top bar's menu button, the sidebar and the page, then the panel. */
function App({ sidebar, menu, palette, page, other, children }: AppProps) {
  return (
    <MemoryRouter>
      <ChatPanelProvider>
        <SidebarProvider>
          <TooltipProvider>
            {palette && <PaletteItem />}
            {menu && <MenuButton hidden={menu === 'hidden'} />}
            <SidebarButton {...sidebar} />
            {page && page !== 'gone' && <PageButton inert={page === 'inert'} />}
            {other && <PageWithPanel chart={other} />}
            <button>Elsewhere</button>
            {children}
            <ChatPanelWrapper />
          </TooltipProvider>
        </SidebarProvider>
      </ChatPanelProvider>
    </MemoryRouter>
  )
}

function renderApp(props: AppProps = {}) {
  Element.prototype.scrollIntoView = () => {}
  const { rerender } = render(<App {...props} />)
  const panel = screen.getByRole('button', { name: 'Close chat panel' }).closest<HTMLElement>('.fixed')!
  return { panel, rerender: (next: AppProps) => rerender(<App {...next} />) }
}

const openAtLoad = () => localStorage.setItem('agenttel_chat_open', 'true')

/**
 * A chart and its drill panel, docked, as a page has them: the panel's Close takes it away, and focus goes back to the
 * chart from it; the chat opening closes it (useRightPanel, as the page's drill state does), and takes the chart for
 * its way back. `chart` false is the chart gone since, as on another page.
 */
function DrillPage({ chart = true }: { chart?: boolean }) {
  const [shown, show] = useState(true)
  const theChart = () => document.querySelector<HTMLElement>('[role="application"]')
  const handedOff = useRightPanel(() => show(false), shown, theChart)
  const heldBack = useRef<boolean | null>(null)
  return (
    <>
      {chart && <div role="application" tabIndex={0} aria-label="Errors of POST /payments availability" />}
      {shown && (
        <DrillPanel
          chart="Errors"
          subject="POST /payments availability"
          when="12 Nov 14:30 – 14:45"
          docked
          returnFocus={theChart}
          onClose={() => show(false)}
          onZoom={() => {}}
          onCopyLink={() => {}}
          handedOff={handedOff}
          heldBack={heldBack}
        />
      )}
    </>
  )
}

// jsdom focuses what a browser won't: an element in an inert subtree, or one that isn't rendered (here, under
// the hidden attribute). These tests give its focus() the browser's rule, so they read what really took focus.
const realFocus = HTMLElement.prototype.focus
function focusAsBrowsersDo() {
  vi.spyOn(HTMLElement.prototype, 'focus').mockImplementation(function (this: HTMLElement, options?: FocusOptions) {
    if (!this.closest('[inert], [hidden]')) realFocus.call(this, options)
  })
}

describe('ChatPanel, opened again while open', () => {
  onFakeClock()
  beforeEach(() => {
    focusAsBrowsersDo()
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  })
  afterEach(() => {
    vi.mocked(HTMLElement.prototype.focus).mockRestore()
    vi.unstubAllGlobals()
  })

  it.each([
    ["the sidebar's Ask Agent", 'Ask Agent', 'Ask Agent'],
    ["the command palette's Open Chat, which goes with the palette", 'Open Chat', 'Ask Agent'],
    ["a page's own button", 'Ask about this page', 'Ask about this page'],
  ])('puts focus in its question box from %s, and the way back is that opener', async (_, opener, back) => {
    openAtLoad()
    const user = setupUser()
    renderApp({ palette: true, page: 'shown' })
    await clickIntoBox(user)
    await user.click(screen.getByRole('button', { name: 'Elsewhere' }))
    await user.click(screen.getByRole('button', { name: opener }))
    await questionBoxHasFocus()
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(screen.getByRole('button', { name: back })).toHaveFocus()
  })
})

describe('ChatPanel, every way of opening it: focus straight in its question box', () => {
  // No clock moves on in these: whatever the panel does, it does as it opens
  beforeEach(() => {
    vi.useFakeTimers()
    focusAsBrowsersDo()
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.mocked(HTMLElement.prototype.focus).mockRestore()
    vi.unstubAllGlobals()
  })

  const openers = [
    ["the sidebar's Ask Agent", 'Ask Agent'],
    ["the command palette's Open Chat, which goes with the palette", 'Open Chat'],
    ["a page's own button", 'Ask about this page'],
  ] as const

  it.each(openers.flatMap(([opener, name]) => [[opener, 'closed', false, name], [opener, 'open already', true, name]] as const))(
    'from %s, with the chat %s, puts focus there at once: no stop on the page body or the opener on the way',
    (_, __, already, name) => {
      if (already) openAtLoad()
      renderApp({ palette: true, page: 'shown' })
      const box = screen.getByRole('textbox', { name: 'Ask a question' })
      // Open at load, it takes no focus: the person had put it in the box
      if (already) act(() => box.focus())
      // A click: focus on the control, then its click
      const control = screen.getByRole('button', { name })
      act(() => control.focus())
      const moves: Element[] = []
      const onFocusIn = (e: FocusEvent) => moves.push(e.target as Element)
      document.addEventListener('focusin', onFocusIn)
      fireEvent.click(control)
      expect(box).toHaveFocus()
      act(() => vi.advanceTimersByTime(250))
      document.removeEventListener('focusin', onFocusIn)
      expect(moves).toEqual([box])
    },
  )

  it('from Ctrl+Shift+C with focus on the page body, puts focus there at once', () => {
    renderApp()
    expect(document.activeElement).toBe(document.body)
    fireEvent.keyDown(document.body, { key: 'C', code: 'KeyC', ctrlKey: true, shiftKey: true })
    expect(screen.getByRole('textbox', { name: 'Ask a question' })).toHaveFocus()
  })
})

/** The app with its layout, the chat in it, gone while signed out: the chat's context stays, above it. */
function SignsOutAndIn() {
  const [signedIn, setSignedIn] = useState(true)
  return (
    <MemoryRouter>
      <ChatPanelProvider>
        <button onClick={() => setSignedIn(was => !was)}>Sign out or in</button>
        {signedIn && (
          <SidebarProvider>
            <TooltipProvider>
              <ChatPanelWrapper />
              <PageButton />
            </TooltipProvider>
          </SidebarProvider>
        )}
      </ChatPanelProvider>
    </MemoryRouter>
  )
}

describe('ChatPanel, stored open and so open at load', () => {
  onFakeClock()
  beforeEach(() => {
    focusAsBrowsersDo()
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  })
  afterEach(() => {
    vi.mocked(HTMLElement.prototype.focus).mockRestore()
    vi.unstubAllGlobals()
  })

  // A redraw, not an open: only an opener's open moves focus
  it.each([
    ["left where the page puts it, on the page's body", false],
    ['moved by the person before 200 ms', true],
  ])('takes no focus: it stays %s, and an opener then puts it in the question box', async (_, moved) => {
    openAtLoad()
    const user = setupUser()
    renderApp({ page: 'shown' })
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    expect(box.closest('[inert]')).toBeNull()
    // As it's drawn too, before the person moves focus
    expect(box).not.toHaveFocus()
    const elsewhere = screen.getByRole('button', { name: 'Elsewhere' })
    if (moved) {
      await act(() => vi.advanceTimersByTimeAsync(100))
      await user.click(elsewhere)
    }
    await act(() => vi.advanceTimersByTimeAsync(1000))
    expect(box).not.toHaveFocus()
    expect(document.activeElement).toBe(moved ? elsewhere : document.body)
    await user.click(screen.getByRole('button', { name: 'Ask about this page' }))
    expect(box).toHaveFocus()
  })

  // The chat's context is above the sign-in routes, as App has it, and the layout the chat is in below them: signing
  // out and in again draws the chat again, still open, its context keeping the request of its last open
  it('takes no focus drawn again still open, as its layout comes back after signing out and in; an opener then puts it in the question box', async () => {
    const user = setupUser()
    Element.prototype.scrollIntoView = () => {}
    render(<SignsOutAndIn />)
    await user.click(screen.getByRole('button', { name: 'Ask about this page' }))
    await questionBoxHasFocus()
    await user.click(screen.getByRole('button', { name: 'Sign out or in' }))
    expect(screen.queryByRole('textbox', { name: 'Ask a question' })).toBeNull()
    await user.click(screen.getByRole('button', { name: 'Sign out or in' }))
    await act(() => vi.advanceTimersByTimeAsync(1000))
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    expect(box.closest('[inert]')).toBeNull()
    expect(box).not.toHaveFocus()
    expect(screen.getByRole('button', { name: 'Sign out or in' })).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Ask about this page' }))
    expect(box).toHaveFocus()
  })
})

describe('ChatPanel, closed with focus in it and no opener to go back to', () => {
  onFakeClock()
  beforeEach(() => {
    focusAsBrowsersDo()
    // The collapsed button's tooltip opens on focus; Radix measures it with ResizeObserver, which jsdom hasn't
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  })
  afterEach(() => {
    vi.mocked(HTMLElement.prototype.focus).mockRestore()
    vi.unstubAllGlobals()
  })

  it('sends focus to the sidebar button when it was opened from the command palette', async () => {
    const user = setupUser()
    renderApp({ palette: true })
    await user.click(screen.getByRole('button', { name: 'Open Chat' }))
    expect(screen.queryByRole('button', { name: 'Open Chat' })).not.toBeInTheDocument()
    await questionBoxHasFocus()
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(screen.getByRole('button', { name: 'Ask Agent' })).toHaveFocus()
  })

  it('sends focus to the sidebar button when it was open at load', async () => {
    openAtLoad()
    const user = setupUser()
    renderApp()
    await clickIntoBox(user)
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(screen.getByRole('button', { name: 'Ask Agent' })).toHaveFocus()
  })

  it("sends focus to the collapsed sidebar's Ask Agent, a tooltip's trigger, when it was open at load", async () => {
    openAtLoad()
    const user = setupUser()
    renderApp({ sidebar: { collapsed: true } })
    await clickIntoBox(user)
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(screen.getByRole('button', { name: 'Ask Agent' })).toHaveFocus()
  })

  it('sends focus to the sidebar button when the shortcut opened it from the page body', async () => {
    const user = setupUser()
    renderApp()
    expect(document.activeElement).toBe(document.body)
    await user.keyboard(SHORTCUT)
    await questionBoxHasFocus()
    await user.keyboard(SHORTCUT)
    expect(screen.getByRole('button', { name: 'Ask Agent' })).toHaveFocus()
  })

  it('sends focus to the sidebar button when the control that opened it is gone', async () => {
    const user = setupUser()
    const { rerender } = renderApp({ page: 'shown' })
    await user.click(screen.getByRole('button', { name: 'Ask about this page' }))
    await questionBoxHasFocus()
    rerender({ page: 'gone' })
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(screen.getByRole('button', { name: 'Ask Agent' })).toHaveFocus()
  })

  it("sends focus to the sidebar button when the control that opened it can't take focus now", async () => {
    const user = setupUser()
    const { rerender } = renderApp({ page: 'shown' })
    const opener = screen.getByRole('button', { name: 'Ask about this page' })
    await user.click(opener)
    const textarea = await questionBoxHasFocus()
    rerender({ page: 'inert' })
    await user.keyboard(SHORTCUT)
    expect(textarea.closest('[inert]')).not.toBeNull()
    expect(opener).not.toHaveFocus()
    expect(screen.getByRole('button', { name: 'Ask Agent' })).toHaveFocus()
  })

  it.each([
    ['inert', { inert: true }],
    ['not rendered', { hidden: true }],
  ])("skips the sidebar button when it's %s, and focus goes from the panel to the page body", async (_, sidebar) => {
    openAtLoad()
    const user = setupUser()
    renderApp({ sidebar })
    await clickIntoBox(user)
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(screen.getByRole('button', { name: 'Ask Agent', hidden: true })).not.toHaveFocus()
    expect(document.activeElement).toBe(document.body)
  })

  // Below md the sidebar's chat button is in the phone's drawer, inert once that's closed: focus goes on to the
  // menu button that opens it
  it('sends focus on to the menu button when it was open at load and the sidebar button is in the closed drawer', async () => {
    openAtLoad()
    const user = setupUser()
    renderApp({ sidebar: { inert: true }, menu: 'shown' })
    await clickIntoBox(user)
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(screen.getByRole('button', { name: 'Main navigation' })).toHaveFocus()
  })

  it("sends focus on to the menu button when the drawer's Ask Agent opened it and the drawer has closed since", async () => {
    const user = setupUser()
    const { rerender } = renderApp({ menu: 'shown' })
    const opener = screen.getByRole('button', { name: 'Ask Agent' })
    await user.click(opener)
    const textarea = await questionBoxHasFocus()
    rerender({ sidebar: { inert: true }, menu: 'shown' })
    await user.keyboard(SHORTCUT)
    expect(textarea.closest('[inert]')).not.toBeNull()
    expect(opener).not.toHaveFocus()
    expect(screen.getByRole('button', { name: 'Main navigation' })).toHaveFocus()
  })

  it("skips the menu button when it can't take focus (from md up it isn't rendered), and focus goes to the page body", async () => {
    openAtLoad()
    const user = setupUser()
    renderApp({ sidebar: { inert: true }, menu: 'hidden' })
    await clickIntoBox(user)
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(document.activeElement).toBe(document.body)
  })

  // A browser moves focus off the inert question box only at its next paint, and WebKit keeps its caret even
  // then, so typing would still land in the closed panel
  it('lets go of focus in its question box when the shortcut closes it and nothing else takes focus', async () => {
    openAtLoad()
    const user = setupUser()
    renderApp({ sidebar: { inert: true } })
    const textarea = await clickIntoBox(user)
    await user.keyboard(SHORTCUT)
    await user.keyboard('zq')
    expect(textarea).toHaveValue('')
    expect(document.activeElement).toBe(document.body)
  })

  it('still sends focus back to the control that opened it, not to the sidebar button', async () => {
    const user = setupUser()
    renderApp({ page: 'shown' })
    const opener = screen.getByRole('button', { name: 'Ask about this page' })
    await user.click(opener)
    await questionBoxHasFocus()
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(opener).toHaveFocus()
  })

  it('leaves focus that was elsewhere on the page where it is', async () => {
    openAtLoad()
    const user = setupUser()
    renderApp()
    await clickIntoBox(user)
    const elsewhere = screen.getByRole('button', { name: 'Elsewhere' })
    await user.click(elsewhere)
    await user.keyboard(SHORTCUT)
    expect(screen.getByRole('textbox', { name: 'Ask a question' }).closest('[inert]')).not.toBeNull()
    expect(elsewhere).toHaveFocus()
  })
})

// Opened in place of another panel on the right (a chart's drill-down), with its opener in that panel or not known,
// it sends focus where that panel's own X does (its chart), so the person is back where they were; an opener it knows
// keeps it, Ask Agent included (UX, Run M answers 3, and the span panel's return target, 16 Nov)
describe('ChatPanel, closed after it opened in place of another panel on the right', () => {
  onFakeClock()
  beforeEach(() => {
    focusAsBrowsersDo()
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  })
  afterEach(() => {
    vi.mocked(HTMLElement.prototype.focus).mockRestore()
    vi.unstubAllGlobals()
  })

  const chart = () => screen.getByRole('button', { name: 'The chart' })
  const otherPanel = () => screen.queryByRole('complementary', { name: 'The other panel' })
  const question = () => screen.getByRole('textbox', { name: 'Ask a question' })

  it('sends focus to that panel’s return target when the shortcut opened it from a control in that panel', async () => {
    const user = setupUser()
    renderApp({ other: 'shown' })
    act(() => screen.getByRole('button', { name: 'Close the other panel' }).focus())
    await user.keyboard(SHORTCUT)
    expect(otherPanel()).toBeNull()
    expect(question()).toHaveFocus()
    await user.keyboard(SHORTCUT)
    expect(question().closest('[inert]')).not.toBeNull()
    expect(chart()).toHaveFocus()
  })

  it('sends focus to that panel’s return target when it was opened from the command palette', async () => {
    const user = setupUser()
    renderApp({ other: 'shown', palette: true })
    await user.click(screen.getByRole('button', { name: 'Open Chat' }))
    expect(otherPanel()).toBeNull()
    expect(question()).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(chart()).toHaveFocus()
  })

  it('sends focus to that panel’s return target when the shortcut opened it from the page body', async () => {
    const user = setupUser()
    renderApp({ other: 'shown' })
    expect(document.activeElement).toBe(document.body)
    await user.keyboard(SHORTCUT)
    expect(question()).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(chart()).toHaveFocus()
  })

  it('still sends focus back to Ask Agent when Ask Agent opened it: an opener it knows is its own', async () => {
    const user = setupUser()
    renderApp({ other: 'shown' })
    const askAgent = screen.getByRole('button', { name: 'Ask Agent' })
    await user.click(askAgent)
    expect(otherPanel()).toBeNull()
    expect(question()).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(askAgent).toHaveFocus()
    expect(chart()).not.toHaveFocus()
  })

  it('sends focus to that panel’s return target when the page control that opened it has gone since', async () => {
    const user = setupUser()
    const { rerender } = renderApp({ other: 'shown', page: 'shown' })
    await user.click(screen.getByRole('button', { name: 'Ask about this page' }))
    expect(otherPanel()).toBeNull()
    expect(question()).toHaveFocus()
    rerender({ other: 'shown', page: 'gone' })
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(chart()).toHaveFocus()
  })

  it('sends focus to the sidebar button, not there, when the page control that opened it is there but can’t take focus', async () => {
    const user = setupUser()
    const { rerender } = renderApp({ other: 'shown', page: 'shown' })
    const opener = screen.getByRole('button', { name: 'Ask about this page' })
    await user.click(opener)
    expect(question()).toHaveFocus()
    rerender({ other: 'shown', page: 'inert' })
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(opener).not.toHaveFocus()
    expect(chart()).not.toHaveFocus()
    expect(screen.getByRole('button', { name: 'Ask Agent' })).toHaveFocus()
  })

  it('sends focus on to the sidebar button when that panel’s return target has gone from the page', async () => {
    const user = setupUser()
    const { rerender } = renderApp({ other: 'shown' })
    await user.keyboard(SHORTCUT)
    expect(question()).toHaveFocus()
    rerender({ other: 'gone' })
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(screen.getByRole('button', { name: 'Ask Agent' })).toHaveFocus()
  })

  it('sends none there when that panel opens again and closes it: focus is that panel’s then', async () => {
    const user = setupUser()
    renderApp({ other: 'shown' })
    await user.keyboard(SHORTCUT)
    expect(question()).toHaveFocus()
    const moves: Element[] = []
    const onFocusIn = (e: FocusEvent) => moves.push(e.target as Element)
    document.addEventListener('focusin', onFocusIn)
    act(() => reopenOther())
    document.removeEventListener('focusin', onFocusIn)
    expect(otherPanel()).not.toBeNull()
    expect(question().closest('[inert]')).not.toBeNull()
    expect(moves).not.toContain(chart())
    expect(chart()).not.toHaveFocus()
  })

  it('has none once it has closed and opens again with no panel to close', async () => {
    const user = setupUser()
    renderApp({ other: 'shown' })
    await user.keyboard(SHORTCUT)
    expect(question()).toHaveFocus()
    await user.keyboard(SHORTCUT)
    expect(chart()).toHaveFocus()
    // Opened again from the page body, nothing on the right to close: as any chat whose opener isn't known
    act(() => chart().blur())
    await user.keyboard(SHORTCUT)
    await questionBoxHasFocus()
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(screen.getByRole('button', { name: 'Ask Agent' })).toHaveFocus()
    expect(chart()).not.toHaveFocus()
  })
})

describe('ChatPanel, Escape', () => {
  onFakeClock()
  // Whether each Escape that reaches the window, past the page's own listeners, was marked taken
  let taken: boolean[] = []
  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key === 'Escape') taken.push(e.defaultPrevented)
  }
  beforeEach(() => {
    focusAsBrowsersDo()
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
    taken = []
    window.addEventListener('keydown', onKeyDown)
  })
  afterEach(() => {
    window.removeEventListener('keydown', onKeyDown)
    vi.mocked(HTMLElement.prototype.focus).mockRestore()
    vi.unstubAllGlobals()
  })

  const box = () => screen.getByRole('textbox', { name: 'Ask a question', hidden: true })
  const isClosed = () => box().closest('[inert]') != null

  it.each([
    ['its question box', box],
    ['its X', () => screen.getByRole('button', { name: 'Close chat panel' })],
    ['a suggested question', () => screen.getByRole('button', { name: 'What should I focus on?' })],
  ])('with focus in %s closes it, focus back on the control that opened it, the key marked taken; the question stays', async (_, inPanel) => {
    const user = setupUser()
    renderApp({ page: 'shown' })
    const opener = screen.getByRole('button', { name: 'Ask about this page' })
    await user.click(opener)
    await questionBoxHasFocus()
    await user.type(box(), 'is checkout ok?')
    act(() => inPanel().focus())
    await user.keyboard('{Escape}')
    expect(isClosed()).toBe(true)
    expect(opener).toHaveFocus()
    expect(taken).toEqual([true])
    // Opened again, its question is where it was
    await user.click(opener)
    await questionBoxHasFocus()
    expect(box()).toHaveValue('is checkout ok?')
  })

  it.each([
    ["the sidebar's Ask Agent", {}, () => screen.getByRole('button', { name: 'Ask Agent' })],
    ['the menu button, below md, the sidebar button being in the closed drawer', { sidebar: { inert: true }, menu: 'shown' as const }, () => screen.getByRole('button', { name: 'Main navigation' })],
    ['the page body, when nothing else takes focus', { sidebar: { inert: true }, menu: 'hidden' as const }, () => document.body],
  ])('open at load, with no opener to go back to, sends focus on to %s', async (_, props, back) => {
    openAtLoad()
    const user = setupUser()
    renderApp(props)
    await clickIntoBox(user)
    await user.keyboard('{Escape}')
    expect(isClosed()).toBe(true)
    expect(document.activeElement).toBe(back())
    expect(taken).toEqual([true])
  })

  it.each([
    ['composing', { isComposing: true }],
    ["sending the IME's key code", { keyCode: 229 }],
  ])("leaves the key to an IME that's %s: it stays open, focus and question in its box", async (_, init) => {
    openAtLoad()
    const user = setupUser()
    renderApp()
    await clickIntoBox(user)
    await user.type(box(), 'is checkout ok?')
    fireEvent.keyDown(box(), { key: 'Escape', code: 'Escape', ...init })
    expect(isClosed()).toBe(false)
    expect(box()).toHaveFocus()
    expect(box()).toHaveValue('is checkout ok?')
    expect(taken).toEqual([false])
  })

  // What holds Escape and closes first marks it taken, as Radix's menus and popovers do in the capture phase
  const holdsEscape = (e: KeyboardEvent) => {
    if (e.key === 'Escape') e.preventDefault()
  }
  it.each([
    ['nearer its target, as a list of suggestions would', () => box().addEventListener('keydown', holdsEscape)],
    ['in the capture phase, as a Radix menu or popover does', () => document.addEventListener('keydown', holdsEscape, true)],
  ])('leaves an Escape something in it took first, %s: it stays open', async (_, hold) => {
    openAtLoad()
    const user = setupUser()
    renderApp()
    await clickIntoBox(user)
    hold()
    await user.keyboard('{Escape}')
    document.removeEventListener('keydown', holdsEscape, true)
    box().removeEventListener('keydown', holdsEscape)
    expect(isClosed()).toBe(false)
    expect(box()).toHaveFocus()
    // The next one is its own
    await user.keyboard('{Escape}')
    expect(isClosed()).toBe(true)
  })

  it('leaves an Escape with focus elsewhere on the page to the page: it stays open', async () => {
    openAtLoad()
    const user = setupUser()
    renderApp()
    await clickIntoBox(user)
    const elsewhere = screen.getByRole('button', { name: 'Elsewhere' })
    await user.click(elsewhere)
    await user.keyboard('{Escape}')
    expect(isClosed()).toBe(false)
    expect(elsewhere).toHaveFocus()
    expect(taken).toEqual([false])
  })

  it('leaves Escape with focus in the toasts to them, as their own rule says; the next one, back in its box, closes it', async () => {
    openAtLoad()
    const user = setupUser()
    render(<Toasts />)
    renderApp({ page: 'shown' })
    await clickIntoBox(user)
    act(() => {
      toastDone('Link copied')
    })
    const list = await waitFor(() => {
      const found = document.querySelector<HTMLElement>('[data-sonner-toaster]')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
    // sonner's Alt+T puts focus on the toasts
    await user.keyboard('{Alt>}t{/Alt}')
    expect(list).toHaveFocus()
    await user.keyboard('{Escape}')
    expect(isClosed()).toBe(false)
    expect(box()).toHaveFocus()
    await user.keyboard('{Escape}')
    expect(isClosed()).toBe(true)
    act(() => {
      toast.dismiss()
    })
  })
})

describe('ChatPanel and the toasts', () => {
  onFakeClock()
  beforeEach(() => {
    focusAsBrowsersDo()
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
    // The panel is 384 px wide (w-96), and its suggestions and question box take its last 120 px of the window
    const realRect = Element.prototype.getBoundingClientRect
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(function (this: Element) {
      const holdsBox = this.querySelector('textarea[aria-label="Ask a question"]') != null
      if (holdsBox && this.matches('.fixed')) return DOMRect.fromRect({ x: window.innerWidth - 384, y: 40, width: 384, height: window.innerHeight - 40 })
      if (holdsBox && this.parentElement?.matches('.fixed')) return DOMRect.fromRect({ x: window.innerWidth - 384, y: window.innerHeight - 120, width: 384, height: 120 })
      return realRect.call(this)
    })
  })
  afterEach(() => {
    act(() => {
      toast.dismiss()
    })
    vi.mocked(HTMLElement.prototype.focus).mockRestore()
    vi.mocked(Element.prototype.getBoundingClientRect).mockRestore()
    vi.unstubAllGlobals()
  })

  const toaster = async () => {
    act(() => {
      toastDone('Link copied')
    })
    return waitFor(() => {
      const found = document.querySelector<HTMLElement>('[data-sonner-toaster]')
      expect(found).not.toBeNull()
      return found as HTMLElement
    })
  }
  const offset = (el: HTMLElement, side: string) => el.style.getPropertyValue(`--offset-${side}`)
  const phoneOffset = (el: HTMLElement, side: string) => el.style.getPropertyValue(`--mobile-offset-${side}`)

  it('sit beside it while it is open, from md up, and go back to their corner once it closes', async () => {
    const user = setupUser()
    render(<Toasts />)
    renderApp()
    const el = await toaster()
    expect([offset(el, 'right'), offset(el, 'bottom')]).toEqual(['24px', '24px'])
    await user.click(screen.getByRole('button', { name: 'Ask Agent' }))
    // Its 384 px and the toasts' own 24 px
    expect([offset(el, 'right'), offset(el, 'bottom')]).toEqual(['408px', '24px'])
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect([offset(el, 'right'), offset(el, 'bottom')]).toEqual(['24px', '24px'])
  })

  it('below md, where it covers most of the window, sit above its suggestions and question box', async () => {
    vi.stubGlobal('innerWidth', 390)
    const user = setupUser()
    render(<Toasts />)
    renderApp({ page: 'shown' })
    const el = await toaster()
    await user.click(screen.getByRole('button', { name: 'Ask about this page' }))
    // Its last 120 px, and the toasts' own 24 px, or 16 px where sonner lays them out for a phone
    expect([offset(el, 'right'), offset(el, 'bottom'), phoneOffset(el, 'bottom')]).toEqual(['24px', '144px', '136px'])
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect([offset(el, 'bottom'), phoneOffset(el, 'bottom')]).toEqual(['24px', '16px'])
  })

  it.each([
    ["the sidebar's Ask Agent", (user: ReturnType<typeof setupUser>) => user.click(screen.getByRole('button', { name: 'Ask Agent' }))],
    ['Ctrl+Shift+C', (user: ReturnType<typeof setupUser>) => user.keyboard(SHORTCUT)],
  ])('a toast up beside the drill panel moves beside the chat that %s opens over it, never to the corner the chat covers', async (_, openChat) => {
    const user = setupUser()
    render(<Toasts />)
    renderApp({ children: <DrillPage /> })
    const el = await toaster()
    // "Link copied" beside the drill panel: its 420 px and the toasts' 24 px
    expect(offset(el, 'right')).toBe('444px')
    // Every place it has on the way, each one sonner is drawn with
    const seen: string[] = []
    const rightIn = (style: string | null) => /--offset-right:\s*([^;]+)/.exec(style ?? '')?.[1]?.trim() ?? ''
    const watch = new MutationObserver(records => seen.push(...records.map(r => rightIn(r.oldValue))))
    watch.observe(el, { attributes: true, attributeFilter: ['style'], attributeOldValue: true })
    await openChat(user)
    seen.push(...watch.takeRecords().map(r => rightIn(r.oldValue)), offset(el, 'right'))
    watch.disconnect()
    expect(screen.queryByRole('complementary', { name: /^Errors, / })).toBeNull()
    expect(offset(el, 'right')).toBe('408px')
    expect(seen[0]).toBe('444px')
    expect(seen).not.toContain('24px')
  })
})

describe('ChatPanel, opened in place of the drill panel', () => {
  onFakeClock()
  beforeEach(() => {
    focusAsBrowsersDo()
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  })
  afterEach(() => {
    vi.mocked(HTMLElement.prototype.focus).mockRestore()
    vi.unstubAllGlobals()
  })

  type User = ReturnType<typeof setupUser>
  const chart = () => screen.getByRole('application', { name: 'Errors of POST /payments availability' })
  const drill = () => screen.queryByRole('complementary', { name: /^Errors, / })
  const box = () => screen.getByRole('textbox', { name: 'Ask a question', hidden: true })

  // The ways a chat that took over from the panel closes: its X, Escape (focus in it), and the shortcut
  const closers: [string, (user: User) => Promise<void>][] = [
    ['its X', user => user.click(screen.getByRole('button', { name: 'Close chat panel' }))],
    ['Escape', user => user.keyboard('{Escape}')],
    ['Ctrl+Shift+C', user => user.keyboard(SHORTCUT)],
  ]
  // The ways it opens with no opener of its own to go back to: from inside the panel, which goes, or not known
  const openers: [string, (user: User) => Promise<void>][] = [
    ['Ctrl+Shift+C pressed in the panel', async user => {
      act(() => within(drill() as HTMLElement).getByRole('heading', { level: 2 }).focus())
      await user.keyboard(SHORTCUT)
    }],
    ["the command palette's Open Chat, which goes with the palette", user => user.click(screen.getByRole('button', { name: 'Open Chat' }))],
    ['Ctrl+Shift+C from the page body', async user => {
      act(() => (document.activeElement as HTMLElement | null)?.blur())
      await user.keyboard(SHORTCUT)
    }],
  ]

  it.each(openers.flatMap(([opener, open]) => closers.map(([closer, close]) => [opener, closer, open, close] as const)))(
    'opened by %s, then closed by %s, sends focus back to the chart, as the panel’s own Close would have',
    async (_, __, open, close) => {
      const user = setupUser()
      renderApp({ palette: true, children: <DrillPage /> })
      await open(user)
      expect(drill()).toBeNull()
      expect(box()).toHaveFocus()
      await close(user)
      expect(box().closest('[inert]')).not.toBeNull()
      expect(chart()).toHaveFocus()
    },
  )

  it.each(closers)("opened by the sidebar's Ask Agent, its own opener, then closed by %s, sends focus back to Ask Agent", async (_, close) => {
    const user = setupUser()
    renderApp({ children: <DrillPage /> })
    const askAgent = screen.getByRole('button', { name: 'Ask Agent' })
    await user.click(askAgent)
    expect(drill()).toBeNull()
    expect(box()).toHaveFocus()
    await close(user)
    expect(askAgent).toHaveFocus()
  })

  // Safari's click, and Firefox's on macOS, doesn't focus the button: focus is still in the panel as the panel goes
  it.each(closers)("opened by the sidebar's Ask Agent with a click that leaves focus in the panel, then closed by %s, sends focus back to Ask Agent", async (_, close) => {
    const user = setupUser()
    renderApp({ children: <DrillPage /> })
    act(() => within(drill() as HTMLElement).getByRole('heading', { level: 2 }).focus())
    const askAgent = screen.getByRole('button', { name: 'Ask Agent' })
    fireEvent.click(askAgent)
    expect(drill()).toBeNull()
    expect(box()).toHaveFocus()
    await close(user)
    expect(askAgent).toHaveFocus()
  })

  it("with Ask Agent its opener and in the closed drawer since, keeps that one's way back, the menu button", async () => {
    const user = setupUser()
    const { rerender } = renderApp({ menu: 'shown', children: <DrillPage /> })
    await user.click(screen.getByRole('button', { name: 'Ask Agent' }))
    expect(box()).toHaveFocus()
    rerender({ sidebar: { inert: true }, menu: 'shown', children: <DrillPage /> })
    await user.keyboard('{Escape}')
    expect(screen.getByRole('button', { name: 'Main navigation' })).toHaveFocus()
  })

  it("with the chart gone since, as on another page, sends focus on to the sidebar's Ask Agent", async () => {
    const user = setupUser()
    const { rerender } = renderApp({ children: <DrillPage /> })
    act(() => within(drill() as HTMLElement).getByRole('heading', { level: 2 }).focus())
    await user.keyboard(SHORTCUT)
    rerender({ children: <DrillPage chart={false} /> })
    await user.keyboard('{Escape}')
    expect(screen.getByRole('button', { name: 'Ask Agent' })).toHaveFocus()
  })

  it('opened later in no panel’s place, goes back as it always has, to the sidebar button', async () => {
    const user = setupUser()
    renderApp({ children: <DrillPage /> })
    act(() => within(drill() as HTMLElement).getByRole('heading', { level: 2 }).focus())
    await user.keyboard(SHORTCUT)
    await user.keyboard('{Escape}')
    expect(chart()).toHaveFocus()
    // The panel has gone: from the page body, the shortcut opens the chat in no panel's place
    act(() => chart().blur())
    await user.keyboard(SHORTCUT)
    await questionBoxHasFocus()
    await user.keyboard('{Escape}')
    expect(screen.getByRole('button', { name: 'Ask Agent' })).toHaveFocus()
  })
})

describe('ChatPanel, closed: the focus ring where focus goes back', () => {
  onFakeClock()
  // What each element's focus() was last asked for its ring, as a browser that knows focusVisible reads it; and, as
  // focusAsBrowsersDo does, no focus for what a browser won't focus
  let asked: Map<Element, boolean | undefined>
  beforeEach(() => {
    asked = new Map()
    vi.spyOn(HTMLElement.prototype, 'focus').mockImplementation(function (this: HTMLElement, options?: FocusOptions) {
      if (this.closest('[inert], [hidden]')) return
      asked.set(this, (options as { focusVisible?: boolean } | undefined)?.focusVisible)
      realFocus.call(this, options)
    })
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  })
  afterEach(() => {
    vi.mocked(HTMLElement.prototype.focus).mockRestore()
    vi.unstubAllGlobals()
  })

  type User = ReturnType<typeof setupUser>
  const box = () => screen.getByRole('textbox', { name: 'Ask a question', hidden: true })
  const x = () => screen.getByRole('button', { name: 'Close chat panel' })

  // Each way back the chat has, and how it's opened to get there
  const targets: [string, AppProps, (user: User) => Promise<void>, () => HTMLElement][] = [
    ['its opener', { page: 'shown' }, user => user.click(screen.getByRole('button', { name: 'Ask about this page' })),
      () => screen.getByRole('button', { name: 'Ask about this page' })],
    ["the drill panel's way back, the chart", { children: <DrillPage /> }, async user => {
      act(() => within(screen.getByRole('complementary', { name: /^Errors, / })).getByRole('heading', { level: 2 }).focus())
      await user.keyboard(SHORTCUT)
    }, () => screen.getByRole('application', { name: 'Errors of POST /payments availability' })],
    ["the sidebar's chat button", { palette: true }, user => user.click(screen.getByRole('button', { name: 'Open Chat' })),
      () => screen.getByRole('button', { name: 'Ask Agent' })],
    ['the menu button', { palette: true, sidebar: { inert: true }, menu: 'shown' }, user => user.click(screen.getByRole('button', { name: 'Open Chat' })),
      () => screen.getByRole('button', { name: 'Main navigation' })],
  ]
  // Each way it closes, and whether that's from a key
  const closers: [string, boolean, (user: User) => Promise<void>][] = [
    ['Escape', true, user => user.keyboard('{Escape}')],
    ['Ctrl+Shift+C', true, user => user.keyboard(SHORTCUT)],
    ['Enter on its X', true, async user => {
      act(() => x().focus())
      await user.keyboard('{Enter}')
    }],
    ['Space on its X', true, async user => {
      act(() => x().focus())
      await user.keyboard(' ')
    }],
    ['Escape after a click in its box, as Firefox can leave the ring out of', true, async user => {
      await user.click(box())
      await user.keyboard('{Escape}')
    }],
    ['a click on its X', false, user => user.click(x())],
    ['a tap on its X', false, user => user.pointer([{ keys: '[TouchA]', target: x() }])],
  ]

  it.each(targets.flatMap(([target, props, open, back]) => closers.map(([closer, key, close]) => [closer, target, key, props, open, back, close] as const)))(
    'by %s, focus goes back to %s with its ring shown only after a key',
    async (_, __, key, props, open, back, close) => {
      const user = setupUser()
      renderApp(props)
      await open(user)
      expect(box()).toHaveFocus()
      await close(user)
      expect(box().closest('[inert]')).not.toBeNull()
      expect(back()).toHaveFocus()
      expect(asked.get(back())).toBe(key)
    },
  )

  // A field a person types into shows its ring however focus comes to it, as browsers always draw it there
  it.each(closers)("by %s, focus goes back to a search field that opened it with its ring: asked for after a key, the browser's own after a pointer", async (_, key, close) => {
    const user = setupUser()
    renderApp({ children: <input type="search" aria-label="Search traces" /> })
    const field = screen.getByRole('searchbox', { name: 'Search traces' })
    await user.click(field)
    await user.keyboard(SHORTCUT)
    expect(box()).toHaveFocus()
    asked.clear()
    await close(user)
    expect(field).toHaveFocus()
    expect(asked.has(field)).toBe(true)
    expect(asked.get(field)).toBe(key ? true : undefined)
  })

  it("where the browser doesn't know focusVisible, draws the ring by the attribute its own ring rule matches, after a key only", async () => {
    vi.mocked(HTMLElement.prototype.focus).mockRestore()
    focusAsBrowsersDo()
    const user = setupUser()
    renderApp({ page: 'shown' })
    const opener = screen.getByRole('button', { name: 'Ask about this page' })
    await user.click(opener)
    await user.keyboard(SHORTCUT)
    expect(opener).toHaveFocus()
    expect(opener).toHaveAttribute('data-focus-visible', '')
    // Gone at the next pointer down, as the input is a pointer's then
    await user.click(opener)
    expect(opener).not.toHaveAttribute('data-focus-visible')
    expect(box()).toHaveFocus()
    await user.click(x())
    expect(opener).toHaveFocus()
    expect(opener).not.toHaveAttribute('data-focus-visible')
  })
})

describe('ChatPanel, a landmark', () => {
  onFakeClock()
  beforeEach(() => {
    focusAsBrowsersDo()
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  })
  afterEach(() => {
    vi.mocked(HTMLElement.prototype.focus).mockRestore()
    vi.unstubAllGlobals()
  })

  // The complementary landmarks a reader can reach: an inert one isn't read (jsdom has no inert of its own)
  const landmarks = () => screen.queryAllByRole('complementary').filter(el => !isInert(el))

  it('open, is a complementary landmark, an aside, named by its visible heading "Agent Chat"', async () => {
    const user = setupUser()
    renderApp({ page: 'shown' })
    await user.click(screen.getByRole('button', { name: 'Ask about this page' }))
    const chat = screen.getByRole('complementary', { name: 'Agent Chat' })
    expect(chat.tagName).toBe('ASIDE')
    expect(chat).not.toHaveAttribute('aria-label')
    const heading = document.getElementById(chat.getAttribute('aria-labelledby') ?? '')
    expect(heading).toHaveTextContent(/^Agent Chat$/)
    expect(heading).toBeVisible()
    expect(chat).toContainElement(heading)
    expect(landmarks()).toEqual([chat])
  })

  it('closed, is inert, landmark and all: no reader reaches it', () => {
    renderApp()
    const chat = screen.getByRole('complementary', { name: 'Agent Chat' })
    expect(chat).toHaveAttribute('inert', '')
    expect(landmarks()).toEqual([])
  })

  it('and the drill panel are each one complementary landmark, each named, one at a time', async () => {
    const user = setupUser()
    renderApp({ children: <DrillPage /> })
    const drill = screen.getByRole('complementary', { name: 'Errors, 12 Nov 14:30 – 14:45' })
    expect(landmarks()).toEqual([drill])
    expect(within(drill).queryAllByRole('complementary')).toEqual([])
    act(() => within(drill).getByRole('heading', { level: 2 }).focus())
    await user.keyboard(SHORTCUT)
    const chat = screen.getByRole('complementary', { name: 'Agent Chat' })
    expect(landmarks()).toEqual([chat])
    expect(within(chat).queryAllByRole('complementary')).toEqual([])
  })
})
