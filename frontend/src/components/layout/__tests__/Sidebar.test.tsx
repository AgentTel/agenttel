import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import { SidebarProvider, useSidebar } from '../SidebarContext'
import { Sidebar, type SidebarProps } from '../Sidebar'
import { TooltipProvider } from '../../Tooltip'
import { modelFocusVisible } from '../../../test/focusVisible'

type User = ReturnType<typeof userEvent.setup>

// The same count as the Decisions page: proposals and agent requests waiting (3, unless a test sets it)
const decisionCount = vi.hoisted(() => ({ value: 3 }))
vi.mock('../../decisions/useDecisionQueue', () => ({ useDecisionCount: () => decisionCount.value }))
vi.mock('../../../auth/useAuth', () => ({ useAuth: () => ({ logout: vi.fn() }) }))
// The chat panel's context, with the ref its chat button registers through
const registerChatButton = vi.hoisted(() => vi.fn())
vi.mock('../../../contexts/ChatPanelContext', () => ({
  useChatPanel: () => ({ open: vi.fn(), registerChatButton }),
  useGivesWayToChat: () => {},
}))
vi.mock('../SidebarAgentList', () => ({ SidebarAgentList: () => null }))
// The core build's places; an installed extension adds its own after SLOs
vi.mock('@extensions', () => ({ extensions: { navItems: [] } }))

function renderSidebar(props: SidebarProps = { showLogout: false }, path = '/settings/llm') {
  render(
    <MemoryRouter initialEntries={[path]}>
      <SidebarProvider>
        <TooltipProvider>
          <Sidebar {...props} />
        </TooltipProvider>
      </SidebarProvider>
    </MemoryRouter>,
  )
  return screen.getByRole('complementary', { name: 'Main navigation' })
}

describe('Sidebar', () => {
  beforeEach(() => {
    // Radix places a tooltip with floating-ui, which measures with ResizeObserver; jsdom has none
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  })
  afterEach(() => {
    vi.unstubAllGlobals()
    decisionCount.value = 3
  })

  // The test window is jsdom's 1024 px (src/test/setup.ts), md and up: the sidebar these tests read is shown
  it("is shown, not inert, at the test window's width", () => {
    expect(renderSidebar()).not.toHaveAttribute('inert')
  })

  it('lists the places in the design order, each linking to its route', () => {
    const nav = renderSidebar()
    const links = within(nav).getAllByRole('link')
    expect(links.map(l => [l.textContent?.replace(/\d+$/, ''), l.getAttribute('href')])).toEqual([
      ['Home', '/'],
      ['Decisions', '/decisions'],
      ['SLOs', '/slos'],
      ['Services', '/services'],
      ['Traces', '/traces'],
      ['Report', '/report'],
      ['Settings', '/settings'],
    ])
  })

  it('counts waiting decisions in blue, not red', () => {
    const nav = renderSidebar()
    const count = within(within(nav).getByRole('link', { name: /Decisions/ })).getByText('3')
    expect(count).toHaveClass('bg-accent-soft', 'text-accent-text')
  })

  it('has one Settings item, active on every Settings section', () => {
    const nav = renderSidebar()
    expect(within(nav).queryByRole('link', { name: /Topology|Approvals|Data Sources|LLM Usage/ })).not.toBeInTheDocument()
    expect(within(nav).getByRole('link', { name: 'Settings' })).toHaveAttribute('aria-current', 'page')
  })

  // Focus goes to it when the chat panel closes and its opener isn't known or can't take focus. Collapsed, it's
  // named as its tooltip and the expanded button read (WCAG 2.5.3, label in name).
  it.each([
    ['expanded', 'false'],
    ['collapsed', 'true'],
  ])('registers its chat button, Ask Agent, with the chat panel, %s', (_, collapsed) => {
    localStorage.setItem('agenttel_sidebar_collapsed', collapsed)
    const nav = renderSidebar()
    expect(registerChatButton).toHaveBeenLastCalledWith(within(nav).getByRole('button', { name: 'Ask Agent' }))
  })

  // Collapsed, its tooltip's text is its name: open, the tooltip adds no description, so Ask Agent is said once
  it('says Ask Agent once with its tooltip open, collapsed', async () => {
    localStorage.setItem('agenttel_sidebar_collapsed', 'true')
    const nav = renderSidebar()
    const chat = within(nav).getByRole('button', { name: 'Ask Agent' })
    act(() => chat.focus())
    expect(await screen.findByRole('tooltip')).toHaveTextContent('Ask Agent')
    expect(chat).toHaveAccessibleName('Ask Agent')
    expect(chat).toHaveAccessibleDescription('')
  })

  const PLACES = ['Home', 'Decisions', 'SLOs', 'Services', 'Traces', 'Report', 'Settings']

  // Collapsed, each place draws only its icon: it's named as expanded (WCAG 4.1.2), by its label, and Decisions
  // with its count. Its tooltip, the label, is already in that name, so it adds no description: each is said once.
  it('names each place collapsed as expanded, Decisions with its count, said once with its tooltip open', async () => {
    localStorage.setItem('agenttel_sidebar_collapsed', 'true')
    const nav = renderSidebar()
    const links = within(nav).getAllByRole('link')
    expect(links).toHaveLength(PLACES.length)
    for (const [i, link] of links.entries()) {
      const place = PLACES[i]!
      expect(link).toHaveAccessibleName(place === 'Decisions' ? 'Decisions 3' : place)
      act(() => link.focus())
      await waitFor(() => expect(screen.getByRole('tooltip')).toHaveTextContent(place))
      expect(link).toHaveAccessibleDescription('')
    }
  })

  // Expanded, each is named by its own text, as before: the Decisions name has its count
  it('names each place by its own text expanded, the count in the Decisions name', () => {
    const nav = renderSidebar()
    const links = within(nav).getAllByRole('link')
    expect(links.filter(link => link.hasAttribute('aria-label'))).toEqual([])
    expect(links.map(link => link.textContent)).toEqual(PLACES.map(place => (place === 'Decisions' ? 'Decisions3' : place)))
  })

  // With nothing waiting, no count is drawn expanded, so the collapsed name has none either
  it('names Decisions by its label alone collapsed when nothing waits', () => {
    decisionCount.value = 0
    localStorage.setItem('agenttel_sidebar_collapsed', 'true')
    const nav = renderSidebar()
    expect(within(nav).getByRole('link', { name: 'Decisions' })).toHaveAttribute('href', '/decisions')
  })

  // The current page's look and every other place's, as SidebarItem draws them
  const CURRENT = ['bg-primary-50', 'dark:bg-primary-900/30', 'text-primary-700', 'dark:text-primary-300', 'font-medium']
  const OTHER = ['text-surface-600', 'hover:text-surface-900', 'hover:bg-surface-100']
  const lookOf = (link: HTMLElement) => {
    const has = (names: string[]) => names.every(name => link.classList.contains(name))
    const hasAny = (names: string[]) => names.some(name => link.classList.contains(name))
    if (has(CURRENT) && !hasAny(OTHER)) return 'current'
    if (has(OTHER) && !hasAny(CURRENT)) return 'other'
    return link.className
  }

  // Only the current page is drawn as current, collapsed as expanded, and it's the link aria-current names: Home
  // on its own path only (end), every other place on its path and under it. Collapsed, the link is the tooltip's
  // trigger, which joins class names as strings, so the look has to be one.
  it.each([
    ['expanded', '/', 'false', '/'],
    ['collapsed', '/', 'true', '/'],
    ['expanded', '/decisions', 'false', '/decisions'],
    ['collapsed', '/decisions', 'true', '/decisions'],
    ['expanded', '/settings/llm', 'false', '/settings'],
    ['collapsed', '/settings/llm', 'true', '/settings'],
  ])('draws only the current page as current, %s, on %s', (_, path, collapsed, current) => {
    localStorage.setItem('agenttel_sidebar_collapsed', collapsed)
    const nav = renderSidebar({ showLogout: false }, path)
    const links = within(nav).getAllByRole('link')
    expect(links.map(link => [link.getAttribute('href'), link.getAttribute('aria-current'), lookOf(link)])).toEqual(
      links.map(link => {
        const href = link.getAttribute('href')
        return href === current ? [href, 'page', 'current'] : [href, null, 'other']
      }),
    )
  })

  // Its rows are its children: the places, Settings, Ask Agent, then the footer when it has something in it
  const emptyRows = (nav: HTMLElement) => [...nav.children].filter(row => !row.textContent && !row.querySelector('a, button'))

  // With sign-in off (App's showLogout false) the footer would hold nothing: no name, Change password or Sign out
  it.each([
    ['expanded', 'false'],
    ['collapsed', 'true'],
  ])('draws no footer with sign-in off, so Ask Agent is its last row, %s', (_, collapsed) => {
    localStorage.setItem('agenttel_sidebar_collapsed', collapsed)
    const nav = renderSidebar({ showLogout: false })
    expect(nav.lastElementChild).toContainElement(within(nav).getByRole('button', { name: 'Ask Agent' }))
    expect(emptyRows(nav)).toEqual([])
  })

  it('draws the footer with sign-in on: the name, Change password and Sign out', () => {
    const nav = renderSidebar({ showLogout: true, username: 'admin' })
    const footer = nav.lastElementChild as HTMLElement
    expect(footer).toHaveTextContent('admin')
    expect(within(footer).getAllByRole('button').map(b => b.getAttribute('aria-label'))).toEqual(['Change password', 'Sign out'])
    expect(emptyRows(nav)).toEqual([])
  })

  it('puts focus back on Change password when its dialog closes with Escape', async () => {
    const user = userEvent.setup()
    const nav = renderSidebar({ showLogout: true, username: 'admin' })
    const opener = within(nav).getByRole('button', { name: 'Change password' })
    await user.click(opener)
    expect(screen.getByRole('dialog', { name: 'Change password' })).toBeInTheDocument()
    await user.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await waitFor(() => expect(opener).toHaveFocus())
  })

  // The focus given back shows the ring after a key's close and none after a pointer's, however the dialog was opened
  // (Modal tells focus() which; the rest is a browser's rule, modelFocusVisible), and the button's tooltip shows only
  // with the ring. Opened by keyboard, Close has the ring before it's clicked, and a browser would carry it back.
  const opens: [string, (user: User, opener: HTMLElement) => Promise<void>][] = [
    ['a click', (user, opener) => user.click(opener)],
    ['Enter', async (user, opener) => {
      act(() => opener.focus())
      await user.keyboard('{Enter}')
    }],
  ]
  const closes: [string, (user: User, dialog: HTMLElement) => Promise<void>, boolean][] = [
    ['a click on Cancel', (user, dialog) => user.click(within(dialog).getByRole('button', { name: 'Cancel' })), false],
    ['a click on Close', (user, dialog) => user.click(within(dialog).getByRole('button', { name: 'Close' })), false],
    ['Escape', user => user.keyboard('{Escape}'), true],
    ['Enter on Close', async (user, dialog) => {
      act(() => within(dialog).getByRole('button', { name: 'Close' }).focus())
      await user.keyboard('{Enter}')
    }, true],
  ]
  const cases = opens.flatMap(([how, open]) => closes.map(([by, close, ring]) => [how, by, open, close, ring] as const))
  it.each(cases)('opened by %s, puts focus back on Change password after %s, its tooltip only with the ring', async (_how, _by, open, close, ring) => {
    const user = userEvent.setup()
    modelFocusVisible()
    const nav = renderSidebar({ showLogout: true, username: 'admin' })
    const opener = within(nav).getByRole('button', { name: 'Change password' })
    await open(user, opener)
    await close(user, screen.getByRole('dialog', { name: 'Change password' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await waitFor(() => expect(opener).toHaveFocus())
    expect(opener.matches(':focus-visible')).toBe(ring)
    if (ring) {
      expect(await screen.findByRole('tooltip')).toHaveTextContent('Change password')
    } else {
      // Past the tooltip's 300 ms hover delay too
      await act(() => new Promise(resolve => setTimeout(resolve, 400)))
      expect(screen.queryByRole('tooltip')).not.toBeInTheDocument()
    }
  })
})

// jsdom has no layout, so the window's width is this fake's: wide is Tailwind's md and up (768px), where the
// sidebar is always shown, and a resize across it is the query's change event.
const width = { wide: false, listeners: new Set<() => void>() }

function fakeMatchMedia(query: string): MediaQueryList {
  return {
    get matches() { return query === '(min-width: 768px)' && width.wide },
    media: query,
    onchange: null,
    addEventListener: (_: string, listener: () => void) => { width.listeners.add(listener) },
    removeEventListener: (_: string, listener: () => void) => { width.listeners.delete(listener) },
    addListener: () => {},
    removeListener: () => {},
    dispatchEvent: () => false,
  } as unknown as MediaQueryList
}

function resize(wide: boolean) {
  act(() => {
    width.wide = wide
    width.listeners.forEach(listener => listener())
  })
}

/** The top bar's menu button, wired as TopBar wires it: it opens and closes the drawer, and focus comes back to it. */
function MenuButton() {
  const { mobileOpen, setMobileOpen, menuButtonRef } = useSidebar()
  return <button ref={menuButtonRef} onClick={() => setMobileOpen(!mobileOpen)} aria-label="Main navigation" aria-expanded={mobileOpen} />
}

/** The app around the sidebar: the menu button before it, as the top bar is, and a page control after. */
function renderApp() {
  const { container } = render(
    <MemoryRouter initialEntries={['/settings/llm']}>
      <SidebarProvider>
        <TooltipProvider>
          <MenuButton />
          <Sidebar showLogout username="admin" />
          <button>On the page</button>
        </TooltipProvider>
      </SidebarProvider>
    </MemoryRouter>,
  )
  return {
    aside: screen.getByRole('complementary', { name: 'Main navigation' }),
    menu: screen.getByRole('button', { name: 'Main navigation' }),
    overlay: () => container.querySelector<HTMLElement>('div.fixed.inset-0'),
  }
}

const CONTROLS = 'a[href], button, input, select, textarea, [tabindex]'

// jsdom has no inert of its own, so these read the HTML rule: an element is inert when it or an ancestor has
// the attribute, and an inert element takes no focus and isn't read. The browser check runs Chromium's.
const isInert = (el: Element) => el.closest('[inert]') != null

describe('Sidebar, below md (the phone drawer)', () => {
  beforeEach(() => {
    width.wide = false
    vi.spyOn(window, 'matchMedia').mockImplementation(fakeMatchMedia)
  })
  afterEach(() => {
    vi.mocked(window.matchMedia).mockRestore()
    width.listeners.clear()
  })

  it('is inert closed, so none of its links or buttons takes focus or is read', () => {
    const { aside, menu } = renderApp()
    expect(aside).toHaveAttribute('inert', '')
    const controls = [...aside.querySelectorAll(CONTROLS)]
    expect(controls.map(c => c.getAttribute('aria-label') ?? c.textContent)).toEqual(expect.arrayContaining([
      'Home', 'Settings', 'Ask Agent', 'Change password', 'Sign out',
    ]))
    expect(controls.filter(c => !isInert(c))).toEqual([])
    // The page around it stays as it was
    expect(isInert(menu)).toBe(false)
    expect(isInert(screen.getByRole('button', { name: 'On the page' }))).toBe(false)
  })

  it('opens from the menu button without inert, and a link in it closes it inert again', async () => {
    const user = userEvent.setup()
    const { aside, menu } = renderApp()
    await user.click(menu)
    expect(aside).not.toHaveAttribute('inert')
    expect(aside.querySelector('[inert]')).toBeNull()
    await user.click(within(aside).getByRole('link', { name: 'SLOs' }))
    expect(aside).toHaveAttribute('inert', '')
  })

  it('sends focus from a link in it back to the menu button as the link closes it', async () => {
    const user = userEvent.setup()
    const { aside, menu } = renderApp()
    await user.click(menu)
    await user.tab()
    const home = within(aside).getByRole('link', { name: 'Home' })
    expect(home).toHaveFocus()
    await user.keyboard('{Enter}')
    expect(aside).toHaveAttribute('inert', '')
    expect(menu).toHaveFocus()
  })

  it('leaves focus where a click on the overlay put it', async () => {
    const user = userEvent.setup()
    const { aside, menu, overlay } = renderApp()
    await user.click(menu)
    await user.click(overlay()!)
    expect(overlay()).toBeNull()
    expect(aside).toHaveAttribute('inert', '')
    expect(menu).not.toHaveFocus()
    expect(document.activeElement).toBe(document.body)
  })
})

describe('Sidebar, md and up', () => {
  beforeEach(() => {
    width.wide = true
    vi.spyOn(window, 'matchMedia').mockImplementation(fakeMatchMedia)
  })
  afterEach(() => {
    vi.mocked(window.matchMedia).mockRestore()
    width.listeners.clear()
  })

  it('is never inert, before or after the drawer state changes', async () => {
    const user = userEvent.setup()
    const { aside, menu } = renderApp()
    expect(aside).not.toHaveAttribute('inert')
    await user.click(menu)
    await user.click(within(aside).getByRole('link', { name: 'SLOs' }))
    expect(aside).not.toHaveAttribute('inert')
    expect(aside.querySelector('[inert]')).toBeNull()
  })

  it('follows a resize across md either way, closed or open', async () => {
    const user = userEvent.setup()
    const { aside, menu, overlay } = renderApp()
    resize(false)
    expect(aside).toHaveAttribute('inert', '')
    resize(true)
    expect(aside).not.toHaveAttribute('inert')
    // Opened below md, it closes as the window widens past md, where it's shown all the same, and is closed back below
    resize(false)
    await user.click(menu)
    expect(menu).toHaveAttribute('aria-expanded', 'true')
    resize(true)
    expect(aside).not.toHaveAttribute('inert')
    expect(menu).toHaveAttribute('aria-expanded', 'false')
    expect(overlay()).toBeNull()
    resize(false)
    expect(aside).toHaveAttribute('inert', '')
    expect(menu).toHaveAttribute('aria-expanded', 'false')
  })

  it('sends focus in it to the menu button when the window narrows below md', () => {
    const { aside, menu } = renderApp()
    const home = within(aside).getByRole('link', { name: 'Home' })
    act(() => home.focus())
    resize(false)
    expect(aside).toHaveAttribute('inert', '')
    expect(menu).toHaveFocus()
  })

  it('leaves focus on the page where it is when the window narrows below md', () => {
    renderApp()
    const onPage = screen.getByRole('button', { name: 'On the page' })
    act(() => onPage.focus())
    resize(false)
    expect(onPage).toHaveFocus()
  })
})
