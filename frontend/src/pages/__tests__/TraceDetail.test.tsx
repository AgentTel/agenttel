import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { TraceDetail } from '../TraceDetail'
import type { TraceDetail as TraceDetailData } from '@/api/client'
import { ChatPanelProvider } from '@/contexts/ChatPanelContext'
import { ChatPanelWrapper } from '@/components/ChatPanelWrapper'
import { Sidebar } from '@/components/layout/Sidebar'
import { SidebarProvider } from '@/components/layout/SidebarContext'

vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }))
// The app's own ways into the chat beside the page: the sidebar's count, its agents and its account are other tests'
vi.mock('@/components/decisions/useDecisionQueue', async importOriginal => ({
  ...(await importOriginal<typeof import('@/components/decisions/useDecisionQueue')>()),
  useDecisionCount: () => 0,
}))
vi.mock('@/components/layout/SidebarAgentList', () => ({ SidebarAgentList: () => null }))
vi.mock('@/auth/useAuth', () => ({ useAuth: () => ({ logout: vi.fn() }) }))

// A palette shade or a hex fallback in a class stays light in dark mode: the page uses tokens.
const RAW_PALETTE = /(?<![\w-])(?:[a-z]+:)*(?:text|bg|border|ring)-(?:red|green|amber|yellow|blue|gray|slate|emerald|orange|indigo|violet|purple)-\d{2,3}(?![\w-])/
const HEX_FALLBACK = /var\(--[\w-]+,#/

const TRACE: TraceDetailData = {
  trace_id: 'trace-abc',
  spans: [
    {
      id: 'root', span_id: 'root', trace_id: 'trace-abc', parent_span_id: null,
      service_name: 'storefront', operation_name: 'GET /checkout', span_kind: 'SERVER',
      status_code: 0, is_error: false, duration_ms: 1300, self_time_ms: 1291.6, child_time_ms: 8.4,
      start_time: '2026-10-26T12:00:00.000Z', end_time: '2026-10-26T12:00:01.300Z',
      attributes: {}, events: [],
    },
    {
      id: 'pay', span_id: 'pay', trace_id: 'trace-abc', parent_span_id: 'root',
      service_name: 'checkout', operation_name: 'POST /pay', span_kind: 'SERVER',
      status_code: 2, is_error: true, duration_ms: 8, self_time_ms: 8, child_time_ms: 0,
      start_time: '2026-10-26T12:00:00.100Z', end_time: '2026-10-26T12:00:00.108Z',
      attributes: {}, events: [],
    },
    {
      id: 'paint', span_id: 'paint', trace_id: 'trace-abc', parent_span_id: 'root',
      service_name: 'storefront-web', operation_name: 'render', span_kind: 'INTERNAL',
      status_code: 0, is_error: false, duration_ms: 0.4, self_time_ms: 0.4, child_time_ms: 0,
      start_time: '2026-10-26T12:00:00.200Z', end_time: '2026-10-26T12:00:00.2004Z',
      attributes: {}, events: [],
    },
  ],
  summary: {
    span_count: 3,
    total_duration_ms: 1300,
    services: ['storefront', 'checkout', 'storefront-web'],
    has_errors: true,
    call_chain: ['storefront-web', 'storefront', 'checkout'],
    root_cause_service: 'checkout',
  },
}

let answer: { status: number; body: unknown }

beforeEach(() => {
  answer = { status: 200, body: { data: TRACE, error: null } }
  vi.stubGlobal(
    'fetch',
    vi.fn(async () => ({ ok: answer.status < 400, status: answer.status, json: async () => answer.body })),
  )
})

afterEach(() => {
  vi.unstubAllGlobals()
})

function renderAt(url: string) {
  return render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route path="/traces/:traceId" element={<TraceDetail />} />
          <Route path="/traces" element={<TraceDetail />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const summaryCard = (label: string) => screen.getByText(label, { selector: 'p' }).parentElement!
const spanRow = (operation: string) => within(screen.getByRole('table')).getByText(operation).closest('tr')!

describe('Trace detail', () => {
  it('keeps its words', async () => {
    renderAt('/traces/trace-abc')
    expect(await screen.findByText('Span Waterfall')).toBeInTheDocument()
    expect(within(summaryCard('Status')).getByText('HAS ERRORS')).toBeInTheDocument()
    expect(screen.getByText('Services Involved (3)')).toBeInTheDocument()
    expect(screen.getByText('All Spans (3)')).toBeInTheDocument()
    expect(screen.getByText('ROOT CAUSE')).toBeInTheDocument()
    expect(within(spanRow('POST /pay')).getByText('ERROR')).toBeInTheDocument()
    expect(within(spanRow('GET /checkout')).getByText('OK')).toBeInTheDocument()
  })

  it('reads durations as the rest of the app does', async () => {
    renderAt('/traces/trace-abc')
    await screen.findByText('Span Waterfall')
    // The Duration card's value, then each row's Duration cell, whole: "1.30s", "8ms" and "<1ms" before
    expect(summaryCard('Duration').lastElementChild).toHaveTextContent(/^1\.3 s$/)
    const durationCell = (operation: string) => spanRow(operation).querySelectorAll('td')[3]!
    expect(durationCell('GET /checkout')).toHaveTextContent(/^1\.3 s$/)
    expect(durationCell('POST /pay')).toHaveTextContent(/^8 ms$/)
    expect(durationCell('render')).toHaveTextContent(/^0\.4 ms$/)
  })

  it('opens a span in the panel, its times in the same form', async () => {
    renderAt('/traces/trace-abc')
    await screen.findByText('Span Waterfall')
    // A leaf span: no children, so its self time is all of it
    fireEvent.click(spanRow('render'))
    const panel = screen.getByRole('button', { name: 'Close span detail' }).closest('div.fixed') as HTMLElement
    expect(within(panel).getByText('Self time').nextSibling).toHaveTextContent(/^0\.4 ms$/)
    expect(within(panel).getByText('Child time').nextSibling).toHaveTextContent(/^0 ms$/)
  })

  it("opens a span with children in the panel, with the server's child time", async () => {
    renderAt('/traces/trace-abc')
    await screen.findByText('Span Waterfall')
    // GET /checkout's two children ran 8 ms and 0.4 ms of its 1300 ms
    fireEvent.click(spanRow('GET /checkout'))
    const panel = screen.getByRole('button', { name: 'Close span detail' }).closest('div.fixed') as HTMLElement
    expect(within(panel).getByText('Child time').nextSibling).toHaveTextContent(/^8\.4 ms$/)
    expect(within(panel).getByText('Self time').nextSibling).toHaveTextContent(/^1\.3 s$/)
  })

  it('draws its colours from the tokens, so dark mode follows', async () => {
    const { container } = renderAt('/traces/trace-abc')
    await screen.findByText('Span Waterfall')
    fireEvent.click(spanRow('POST /pay'))
    const classes = [...container.querySelectorAll('[class]')].map(el => el.getAttribute('class') ?? '')
    expect(classes.filter(c => RAW_PALETTE.test(c))).toEqual([])
    expect(classes.filter(c => HEX_FALLBACK.test(c))).toEqual([])
    // The error span's row is tinted with the bad token, not a light shade
    expect(spanRow('POST /pay').className).toContain('var(--bad-soft)')
  })

  it('marks the selected span, an error span included, with the accent edge', async () => {
    renderAt('/traces/trace-abc')
    await screen.findByText('Span Waterfall')
    const EDGE = 'shadow-[inset_2px_0_0_var(--accent)]'
    expect(spanRow('POST /pay').className).not.toContain(EDGE)
    fireEvent.click(spanRow('POST /pay'))
    // It keeps its error tint, and shows that it's the one open
    expect(spanRow('POST /pay').className).toContain('var(--bad-soft)')
    expect(spanRow('POST /pay').className).toContain(EDGE)
    expect(spanRow('GET /checkout').className).not.toContain(EDGE)
    fireEvent.click(spanRow('GET /checkout'))
    expect(spanRow('GET /checkout').className).toContain('bg-primary-50')
    expect(spanRow('GET /checkout').className).toContain(EDGE)
    expect(spanRow('POST /pay').className).not.toContain(EDGE)
  })

  it('marks a frontend service in the fe tokens, not a status colour', async () => {
    renderAt('/traces/trace-abc')
    await screen.findByText('Span Waterfall')
    const involved = screen.getByText('Services Involved (3)').parentElement!
    const chip = within(involved).getByText('storefront-web')
    expect(chip.className).toContain('bg-fe-soft')
    expect(chip.className).toContain('text-fe-text')
    expect(chip.className).not.toMatch(/var\(--(bad|warn|ok)/)
  })

  it('says when the trace is missing', async () => {
    answer = { status: 200, body: { data: null, error: null } }
    renderAt('/traces/trace-gone')
    expect(await screen.findByText('Trace not found.')).toBeInTheDocument()
  })

  it('says when the trace failed to load', async () => {
    answer = { status: 422, body: { data: null, error: 'Trace lookup refused' } }
    renderAt('/traces/trace-abc')
    expect(await screen.findByText('Failed to load trace')).toBeInTheDocument()
  })

  it('says when the URL has no trace', () => {
    renderAt('/traces')
    expect(screen.getByText('No trace ID provided in URL.')).toBeInTheDocument()
  })
})

describe('Trace detail, the span panel and the chat: one panel on the right at a time', () => {
  /** The page as the app holds it, with the chat and its ways in: the sidebar's Ask Agent and Ctrl+Shift+C. */
  function renderWithChat() {
    return render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter initialEntries={['/traces/trace-abc']}>
          <ChatPanelProvider>
            <SidebarProvider>
              <ChatPanelWrapper />
              <Sidebar showLogout={false} />
              <Routes>
                <Route path="/traces/:traceId" element={<TraceDetail />} />
              </Routes>
            </SidebarProvider>
          </ChatPanelProvider>
        </MemoryRouter>
      </QueryClientProvider>,
    )
  }

  beforeEach(() => {
    // The chat scrolls to its last message, which jsdom doesn't
    Element.prototype.scrollIntoView = () => {}
  })
  afterEach(() => {
    delete (Element.prototype as Partial<Element>).scrollIntoView
  })

  type User = ReturnType<typeof userEvent.setup>
  const EDGE = 'shadow-[inset_2px_0_0_var(--accent)]'
  const SHORTCUT = '{Control>}{Shift>}C{/Shift}{/Control}'
  const panel = () => screen.queryByRole('button', { name: 'Close span detail' })?.closest('div.fixed') ?? null
  const question = () => screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'Ask a question', hidden: true })
  const chatOpen = () => (question().closest('.fixed') as HTMLElement).classList.contains('translate-x-0')
  const askAgent = () => screen.getByRole('button', { name: 'Ask Agent' })

  async function openSpan(operation: string) {
    renderWithChat()
    await screen.findByText('Span Waterfall')
    fireEvent.click(spanRow(operation))
    expect(panel()).not.toBeNull()
  }

  // Opened from inside the panel, which goes as the chat opens, or with no opener: the chat's way back is the row's
  const openers: [string, (user: User) => Promise<void>][] = [
    ['Ctrl+Shift+C, pressed in the panel', async user => {
      act(() => screen.getByRole('button', { name: 'View as JSON' }).focus())
      await user.keyboard(SHORTCUT)
    }],
    ['Ctrl+Shift+C, from the page body', async user => {
      act(() => (document.activeElement as HTMLElement | null)?.blur())
      await user.keyboard(SHORTCUT)
    }],
  ]
  const closers: [string, (user: User) => Promise<void>][] = [
    ['its X', user => user.click(screen.getByRole('button', { name: 'Close chat panel' }))],
    ['Escape', user => user.keyboard('{Escape}')],
    ['Ctrl+Shift+C', user => user.keyboard(SHORTCUT)],
  ]

  it.each([...openers, ["the sidebar's Ask Agent", (user: User) => user.click(askAgent())] as [string, (user: User) => Promise<void>]])(
    '%s closes the panel and leaves the span selected; the chat opens with focus straight in its question box',
    async (_, open) => {
      const user = userEvent.setup()
      await openSpan('POST /pay')
      await open(user)
      expect(panel()).toBeNull()
      expect(chatOpen()).toBe(true)
      expect(question()).toHaveFocus()
      // Still marked as the one selected, its error tint kept
      expect(spanRow('POST /pay').className).toContain(EDGE)
      expect(spanRow('POST /pay').className).toContain('var(--bad-soft)')
    },
  )

  it('picking a span with the chat open closes the chat at once, its question kept, and opens the panel on it', async () => {
    const user = userEvent.setup()
    renderWithChat()
    await screen.findByText('Span Waterfall')
    await user.click(askAgent())
    fireEvent.change(question(), { target: { value: 'why is pay slow?' } })
    fireEvent.click(spanRow('GET /checkout'))
    expect(panel()).not.toBeNull()
    expect(within(panel() as HTMLElement).getByText('GET /checkout')).toBeInTheDocument()
    expect(chatOpen()).toBe(false)
    // Not sliding off over the panel
    expect(question().closest('.fixed')).toHaveClass('transition-none')
    expect(localStorage.getItem('agenttel_chat_open')).toBe('false')
    expect(question().value).toBe('why is pay slow?')
  })

  it('the span the chat left selected opens the panel again, and closes the chat', async () => {
    const user = userEvent.setup()
    await openSpan('POST /pay')
    await user.keyboard(SHORTCUT)
    expect(panel()).toBeNull()
    fireEvent.click(spanRow('POST /pay'))
    expect(panel()).not.toBeNull()
    expect(chatOpen()).toBe(false)
  })

  it.each(openers.flatMap(([opener, open]) => closers.map(([closer, close]) => [opener, closer, open, close] as const)))(
    'the chat %s opens, closed by %s, puts focus on the selected span’s row, where the reader was',
    async (_, __, open, close) => {
      const user = userEvent.setup()
      await openSpan('POST /pay')
      await open(user)
      expect(question()).toHaveFocus()
      await close(user)
      expect(chatOpen()).toBe(false)
      expect(spanRow('POST /pay')).toHaveFocus()
      // Programmatic focus only: the row isn't in the Tab order
      expect(spanRow('POST /pay')).toHaveAttribute('tabindex', '-1')
      expect(spanRow('GET /checkout')).not.toHaveAttribute('tabindex')
    },
  )

  it.each(closers)("the chat the sidebar's Ask Agent opens, closed by %s, puts focus back on Ask Agent, its own opener", async (_, close) => {
    const user = userEvent.setup()
    await openSpan('POST /pay')
    await user.click(askAgent())
    await close(user)
    expect(chatOpen()).toBe(false)
    expect(askAgent()).toHaveFocus()
  })

  // Safari's click, and Firefox's on macOS, doesn't focus the button: focus is still in the panel as the panel goes
  it.each(closers)("the chat the sidebar's Ask Agent opens with a click that leaves focus in the panel, closed by %s, puts focus back on Ask Agent", async (_, close) => {
    const user = userEvent.setup()
    await openSpan('POST /pay')
    act(() => screen.getByRole('button', { name: 'View as JSON' }).focus())
    fireEvent.click(askAgent())
    expect(panel()).toBeNull()
    expect(question()).toHaveFocus()
    await close(user)
    expect(chatOpen()).toBe(false)
    expect(askAgent()).toHaveFocus()
  })

  it('its own X still closes it and selects no span', async () => {
    const user = userEvent.setup()
    await openSpan('POST /pay')
    await user.click(screen.getByRole('button', { name: 'Close span detail' }))
    expect(panel()).toBeNull()
    expect(spanRow('POST /pay').className).not.toContain(EDGE)
    expect(chatOpen()).toBe(false)
  })
})
