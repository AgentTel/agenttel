import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'

// The app as it is with sign-in off: its own top bar, sidebar, command palette and chat panel around Home, which is
// stubbed, with what they read answered empty
vi.mock('../auth/AuthContext', () => ({
  AuthProvider: ({ children }: { children: ReactNode }) => children,
}))
vi.mock('../auth/useAuth', () => ({
  useAuth: () => ({
    isAuthenticated: false,
    authEnabled: false,
    readOnlyDemo: false,
    quickstartUrl: null,
    user: null,
    logout: vi.fn(),
  }),
}))
vi.mock('@extensions', () => ({
  extensions: {
    routes: [], landing: null, navItems: [], agentMeta: [], agentDetailTabs: [], liveQueries: [], chat: {},
    chatSuggestions: [], searchGroups: [],
  },
}))
vi.mock('../components/decisions/useDecisionQueue', () => ({ useDecisionCount: () => 0 }))
vi.mock('../components/layout/SidebarAgentList', () => ({ SidebarAgentList: () => null }))
vi.mock('../hooks/useChat', () => ({
  useChat: () => ({ messages: [], isLoading: false, sendMessage: vi.fn(), addMessage: vi.fn() }),
}))
vi.mock('../hooks/useWebSocket', () => ({ useWebSocket: () => ({ connected: false, lastEvent: null }) }))
vi.mock('../contexts/LLMStatusContext', () => ({
  LLMStatusProvider: ({ children }: { children: ReactNode }) => children,
  useLLMStatus: () => ({ mode: null }),
}))
vi.mock('../contexts/FeedContext', () => ({
  FeedProvider: ({ children }: { children: ReactNode }) => children,
}))
vi.mock('../api/client', () => ({
  api: {
    getNotificationInbox: async () => [], markNotificationRead: vi.fn(), markAllNotificationsRead: vi.fn(),
    listServices: async () => [], listSlos: async () => [],
  },
}))
vi.mock('../pages/AgentHome', () => ({ AgentHome: () => <button type="button">On the page</button> }))

import { App } from '../App'

/** The chat as it was left, open: restored so at the next page load. */
const restoreOpen = () => localStorage.setItem('agenttel_chat_open', 'true')

async function renderApp() {
  Element.prototype.scrollIntoView = () => {}
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={['/']}>
        <App />
      </MemoryRouter>
    </QueryClientProvider>,
  )
  await screen.findByRole('button', { name: 'On the page' })
}

const chat = () => screen.getByRole('complementary', { name: 'Agent Chat' })
const questionBox = () => screen.getByRole('textbox', { name: 'Ask a question' })
const askAgent = () => screen.getByRole('button', { name: 'Ask Agent' })
const SHORTCUT = '{Control>}{Shift>}C{/Shift}{/Control}'

/** The first control in the top bar, in the page's order: its first Tab stop. */
function topBarsFirstControl() {
  return screen.getByRole('banner').querySelector<HTMLElement>('a[href], button:not([disabled]), input, select, textarea, [tabindex]:not([tabindex="-1"])')
}

beforeEach(() => {
  // The command palette's list measures itself with ResizeObserver, which jsdom hasn't; and jsdom doesn't scroll
  vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
})
afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('the chat panel open but not asked for comes after the page, for Tab and for a screen reader', () => {
  it('restored open, it follows the top bar, the sidebar and the page, in the order a screen reader reads them', async () => {
    restoreOpen()
    await renderApp()
    expect(chat()).not.toHaveAttribute('inert')
    const order = [
      screen.getByRole('banner'),
      screen.getByRole('complementary', { name: 'Main navigation' }),
      screen.getByRole('main'),
      chat(),
    ]
    for (let i = 1; i < order.length; i++) {
      expect(order[i - 1]!.compareDocumentPosition(order[i]!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    }
  })

  it("restored open, the first Tab from the page's start doesn't land in it, but on the page's first stop", async () => {
    restoreOpen()
    const user = userEvent.setup()
    await renderApp()
    // Restored open, it took no focus as the page loaded
    expect(document.activeElement).toBe(document.body)
    await user.tab()
    const landed = document.activeElement as HTMLElement
    expect(chat()).not.toContainElement(landed)
    // The top bar's first control, or a link that skips to the page's content where the page starts with one
    expect(landed).toBe(screen.queryByRole('link', { name: /skip to/i }) ?? topBarsFirstControl())
  })

  it('restored open, Ask Agent puts focus in its question box at once', async () => {
    restoreOpen()
    const user = userEvent.setup()
    await renderApp()
    await user.click(askAgent())
    expect(questionBox()).toHaveFocus()
  })

  it('closed, Ask Agent and Ctrl+Shift+C each open it with focus in its question box at once', async () => {
    const user = userEvent.setup()
    await renderApp()
    expect(chat()).toHaveAttribute('inert', '')
    await user.click(askAgent())
    expect(questionBox()).toHaveFocus()
    // Closed again by the same key, focus goes back to Ask Agent; the key opens it again, focus in the box
    await user.keyboard(SHORTCUT)
    expect(askAgent()).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'On the page' }))
    await user.keyboard(SHORTCUT)
    expect(questionBox()).toHaveFocus()
  })
})
