import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { TraceDetail } from '../TraceDetail'
import type { TraceDetail as TraceDetailData } from '@/api/client'
import { ChatPanelProvider } from '@/contexts/ChatPanelContext'
import { ChatPanelWrapper } from '@/components/ChatPanelWrapper'
import { Sidebar } from '@/components/layout/Sidebar'
import { SidebarProvider } from '@/components/layout/SidebarContext'
import { RING_ATTRIBUTE } from '@/lib/focus'
import postcss from 'postcss'
import tailwindcss from 'tailwindcss'
import tailwindConfig from '../../../tailwind.config.js'
import { focusVisibleAttribute } from '../../../postcss.config.js'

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

function renderAt(url: string, client = new QueryClient({ defaultOptions: { queries: { retry: false } } })) {
  return render(
    <QueryClientProvider client={client}>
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
const spanRow = (operation: string) => within(screen.getByRole('grid')).getByText(operation).closest('tr')!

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

  // An ID has no space to break at: on a phone it ran past its card, over the one beside it, and past the page's edge
  it("breaks the trace's ID where its card or the page ends", async () => {
    renderAt('/traces/60c7fe5b4d52cb4d876ec845c0cf1f92')
    expect(await screen.findByText('60c7fe5b4d52cb4d876e...')).toHaveClass('break-all')
    expect(screen.getByText('Trace 60c7fe5b4d52cb4d876ec845c0cf1f92')).toHaveClass('[overflow-wrap:anywhere]')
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
              <Sidebar showLogout={false} />
              <Routes>
                <Route path="/traces/:traceId" element={<TraceDetail />} />
              </Routes>
              <ChatPanelWrapper />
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
      // All spans' one Tab stop is the row focus came back to
      expect(spanRow('POST /pay')).toHaveAttribute('tabindex', '0')
      expect(spanRow('GET /checkout')).toHaveAttribute('tabindex', '-1')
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

describe('Trace detail, All spans from the keyboard', () => {
  type User = ReturnType<typeof userEvent.setup>
  const EDGE = 'shadow-[inset_2px_0_0_var(--accent)]'
  const RING = ['focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:-outline-offset-2', 'focus-visible:outline-accent']
  const grid = () => screen.getByRole('grid')
  const rows = () => within(grid()).getAllByRole('row').slice(1)
  const tabStops = () => rows().map(row => row.getAttribute('tabindex'))
  const panel = () => screen.queryByRole('button', { name: 'Close span detail' })?.closest('div.fixed') ?? null
  const panelHeading = (operation: string) => within(panel() as HTMLElement).getByRole('heading', { name: operation })
  const newClient = () => new QueryClient({ defaultOptions: { queries: { retry: false } } })

  /** The page, then Tab past its back button into All spans. */
  async function tabToSpans(user: User, client = newClient()) {
    renderAt('/traces/trace-abc', client)
    await screen.findByText('Span Waterfall')
    await user.tab()
    await user.tab()
  }

  function traceOf(spans: TraceDetailData['spans']): TraceDetailData {
    return { ...TRACE, spans, summary: { ...TRACE.summary, span_count: spans.length } }
  }

  it('is a grid named by its heading, its rows of cells under the column headers', async () => {
    renderAt('/traces/trace-abc')
    await screen.findByText('Span Waterfall')
    expect(screen.getByRole('grid', { name: 'All Spans (3)' })).toBeInTheDocument()
    expect(within(grid()).getAllByRole('columnheader').map(th => th.textContent)).toEqual([
      'Service', 'Operation', 'Kind', 'Duration', 'Status',
    ])
    expect(rows()).toHaveLength(3)
    for (const row of rows()) expect(within(row).getAllByRole('gridcell')).toHaveLength(5)
    expect(within(rows()[1]!).getAllByRole('gridcell').map(td => td.textContent)).toEqual([
      'checkout', 'POST /pay', 'SERVER', '8 ms', 'ERROR',
    ])
  })

  it('is one Tab stop, on its first row before any row has had focus', async () => {
    const user = userEvent.setup()
    await tabToSpans(user)
    expect(spanRow('GET /checkout')).toHaveFocus()
    expect(tabStops()).toEqual(['0', '-1', '-1'])
    await user.tab()
    expect(grid()).not.toContainElement(document.activeElement as HTMLElement)
    await user.tab({ shift: true })
    expect(spanRow('GET /checkout')).toHaveFocus()
  })

  it('Down and Up move between rows, Home and End to the first and last, the row with focus drawing the ring', async () => {
    const user = userEvent.setup()
    await tabToSpans(user)
    await user.keyboard('{ArrowDown}')
    expect(spanRow('POST /pay')).toHaveFocus()
    expect(spanRow('POST /pay')).toHaveAttribute(RING_ATTRIBUTE)
    expect(spanRow('GET /checkout')).not.toHaveAttribute(RING_ATTRIBUTE)
    expect(tabStops()).toEqual(['-1', '0', '-1'])
    // The ring the chat draws on the row it gives focus back to, on every row, selected or not
    for (const row of rows()) expect(row).toHaveClass(...RING)
    await user.keyboard('{ArrowDown}')
    expect(spanRow('render')).toHaveFocus()
    // The last row: Down goes no further
    await user.keyboard('{ArrowDown}')
    expect(spanRow('render')).toHaveFocus()
    await user.keyboard('{ArrowUp}')
    expect(spanRow('POST /pay')).toHaveFocus()
    await user.keyboard('{Home}')
    expect(spanRow('GET /checkout')).toHaveFocus()
    expect(spanRow('GET /checkout')).toHaveAttribute(RING_ATTRIBUTE)
    // The first row: Up goes no further
    await user.keyboard('{ArrowUp}')
    expect(spanRow('GET /checkout')).toHaveFocus()
    await user.keyboard('{End}')
    expect(spanRow('render')).toHaveFocus()
    expect(spanRow('render')).toHaveAttribute(RING_ATTRIBUTE)
    await user.keyboard('{Control>}{Home}{/Control}')
    expect(spanRow('GET /checkout')).toHaveFocus()
    await user.keyboard('{Control>}{End}{/Control}')
    expect(spanRow('render')).toHaveFocus()
    // With Alt, Shift or the Mac's Command, the keys are the browser's and the page's, not the grid's
    await user.keyboard('{Alt>}{Home}{/Alt}{Shift>}{Home}{/Shift}{Meta>}{ArrowUp}{/Meta}')
    expect(spanRow('render')).toHaveFocus()
    // And Enter or Space with Ctrl, Alt, Shift or Command opens nothing
    await user.keyboard('{Control>}{Enter}{/Control}{Control>} {/Control}{Alt>}{Enter}{/Alt}{Shift>} {/Shift}{Meta>}{Enter}{/Meta}')
    expect(panel()).toBeNull()
    // Moving focus opens and selects nothing
    expect(panel()).toBeNull()
    expect(rows().map(row => row.getAttribute('aria-selected'))).toEqual(['false', 'false', 'false'])
    // Tab leaves from the row last focused, and Shift+Tab comes back to it
    expect(tabStops()).toEqual(['-1', '-1', '0'])
    await user.tab()
    await user.tab({ shift: true })
    expect(spanRow('render')).toHaveFocus()
  })

  it('takes its keys from the page: Up, Down, Home, End and Space don\'t scroll it as well', async () => {
    const user = userEvent.setup()
    await tabToSpans(user)
    // fireEvent says false when the key's default was prevented. Space last, as it opens the span
    const keys = ['a', 'ArrowDown', 'ArrowUp', 'Home', 'End', ' ']
    expect(keys.map(key => [key, fireEvent.keyDown(document.activeElement!, { key })])).toEqual([
      ['a', true], ['ArrowDown', false], ['ArrowUp', false], ['Home', false], ['End', false], [' ', false],
    ])
  })

  it.each([
    ['Enter', '{Enter}'],
    ['Space', ' '],
  ])('%s opens the focused span, as a click does, and the panel takes focus on its heading', async (_, key) => {
    const user = userEvent.setup()
    await tabToSpans(user)
    await user.keyboard('{ArrowDown}')
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    try {
      await user.keyboard(key)
      // The heading takes focus where the panel is, the page not scrolled for it, as the drill-down's heading does
      const call = focus.mock.contexts.indexOf(panelHeading('POST /pay'))
      expect(call).toBeGreaterThanOrEqual(0)
      expect(focus.mock.calls[call]![0]).toMatchObject({ preventScroll: true })
    } finally {
      focus.mockRestore()
    }
    expect(panel()).not.toBeNull()
    expect(panelHeading('POST /pay')).toHaveFocus()
    expect(panelHeading('POST /pay')).toHaveAttribute(RING_ATTRIBUTE)
    expect(panelHeading('POST /pay')).toHaveClass('focus-visible:outline-2', 'focus-visible:outline-accent')
    expect(spanRow('POST /pay')).toHaveAttribute('aria-selected', 'true')
    expect(spanRow('POST /pay').className).toContain(EDGE)
    expect(spanRow('GET /checkout')).toHaveAttribute('aria-selected', 'false')
    expect(spanRow('render')).toHaveAttribute('aria-selected', 'false')
  })

  it('focus and selection read apart: the selected row keeps its edge and aria-selected as focus moves on', async () => {
    const user = userEvent.setup()
    await tabToSpans(user)
    await user.keyboard('{Enter}')
    expect(panelHeading('GET /checkout')).toHaveFocus()
    // Back from the panel to All spans' Tab stop, the row it opened from
    await user.tab({ shift: true })
    expect(spanRow('GET /checkout')).toHaveFocus()
    await user.keyboard('{ArrowDown}')
    expect(spanRow('POST /pay')).toHaveFocus()
    expect(spanRow('POST /pay')).toHaveAttribute(RING_ATTRIBUTE)
    expect(spanRow('POST /pay')).toHaveAttribute('aria-selected', 'false')
    expect(spanRow('POST /pay').className).not.toContain(EDGE)
    expect(spanRow('GET /checkout')).toHaveAttribute('aria-selected', 'true')
    expect(spanRow('GET /checkout').className).toContain(EDGE)
    expect(spanRow('GET /checkout')).not.toHaveAttribute(RING_ATTRIBUTE)
    // Opened again from the keyboard, the panel open already: focus on the new span's heading
    await user.keyboard('{Enter}')
    expect(panelHeading('POST /pay')).toHaveFocus()
    expect(spanRow('POST /pay')).toHaveAttribute('aria-selected', 'true')
    expect(spanRow('GET /checkout')).toHaveAttribute('aria-selected', 'false')
  })

  it('a row with focus draws the 2px accent ring inside its edges; on the selected row the ring stands in for the accent edge, and the tint stays', async () => {
    // The accent edge goes while the row has focus, the ring drawn in its place; nothing that has focus changes the tint
    const RING_FOR_EDGE = '[&:focus-visible>td:first-child]:shadow-none'
    const tintWithFocus = (row: HTMLElement) => [...row.classList].filter(c => c.includes('focus-visible') && /(^|:)bg-/.test(c))
    const user = userEvent.setup()
    await tabToSpans(user)
    // Every row, selected or not, draws the ring with focus
    for (const row of rows()) expect(row).toHaveClass(...RING)
    // No span selected: no edge for the ring to stand in for
    for (const row of rows()) expect(row).not.toHaveClass(RING_FOR_EDGE)
    // The error span selected, focus on its row: its edge gives way to the ring, its error tint stays
    await user.keyboard('{ArrowDown}{Enter}')
    await user.tab({ shift: true })
    expect(spanRow('POST /pay')).toHaveFocus()
    expect(spanRow('POST /pay')).toHaveAttribute('aria-selected', 'true')
    expect(spanRow('POST /pay').className).toContain(EDGE)
    expect(spanRow('POST /pay')).toHaveClass(...RING, RING_FOR_EDGE)
    expect(spanRow('POST /pay').className).toContain('var(--bad-soft)')
    expect(tintWithFocus(spanRow('POST /pay'))).toEqual([])
    for (const row of [spanRow('GET /checkout'), spanRow('render')]) expect(row).not.toHaveClass(RING_FOR_EDGE)
    // A span with no error selected: the same, its selected tint staying
    await user.keyboard('{ArrowUp}{Enter}')
    expect(spanRow('GET /checkout')).toHaveAttribute('aria-selected', 'true')
    expect(spanRow('GET /checkout')).toHaveClass('bg-primary-50', ...RING, RING_FOR_EDGE)
    expect(spanRow('GET /checkout').className).toContain(EDGE)
    expect(tintWithFocus(spanRow('GET /checkout'))).toEqual([])
    expect(spanRow('POST /pay')).not.toHaveClass(RING_FOR_EDGE)
  })

  /** The rules a row's classes make in the app's CSS: Tailwind with the app's config, then each :focus-visible rule's copy for [data-focus-visible]. */
  async function rulesOf(className: string) {
    const tailwind = tailwindcss({ ...tailwindConfig, content: [{ raw: `<tr class="${className}"></tr>`, extension: 'html' }], corePlugins: { preflight: false } })
    const css = (await postcss([tailwind, focusVisibleAttribute()]).process('@tailwind utilities;', { from: undefined })).css
    const rules: postcss.Rule[] = []
    postcss.parse(css).walkRules(rule => {
      rules.push(rule)
    })
    return rules
  }
  const declarations = (rules: postcss.Rule[]) => rules.flatMap(rule => (rule.nodes ?? []).flatMap(node => (node.type === 'decl' ? [node] : [])))
  // A selector for the element with focus: :focus, :focus-visible, :focus-within, or the attribute standing in for the ring
  const FOCUSED = /(?<!\\):focus|\[data-focus-visible\]/
  // A class name, escaped as Tailwind writes it, as .c: the rest of the selector is what decides which rule wins
  const shape = (selector: string) => selector.replace(/\.(?:\\.|[\w-])+/g, '.c').replace(/\s+/g, '')

  it('in the CSS the app builds, a row with focus draws the 2px accent ring inside its edges; on the selected row the ring stands in for the accent edge, and the tint stays', async () => {
    const user = userEvent.setup()
    await tabToSpans(user)
    await user.keyboard('{ArrowDown}{Enter}')
    expect(spanRow('POST /pay')).toHaveAttribute('aria-selected', 'true')
    const selectedError = spanRow('POST /pay').className
    const notSelected = [spanRow('GET /checkout').className, spanRow('render').className]
    await user.tab({ shift: true })
    await user.keyboard('{ArrowUp}{Enter}')
    expect(spanRow('GET /checkout')).toHaveAttribute('aria-selected', 'true')
    const selected = spanRow('GET /checkout').className
    const errorNotSelected = spanRow('POST /pay').className

    // Each row's classes, and the tint it has at all times: an error span's, selected or not, the selected span's, or none
    const tints: [string, string | null][] = [
      [selectedError, 'var(--bad-soft)'],
      [selected, 'var(--p-fill-50)'],
      [errorNotSelected, 'var(--bad-soft)'],
      ...notSelected.map(c => [c, null] as [string, null]),
    ]
    for (const [className, tint] of tints) {
      const rules = await rulesOf(className)
      // The ring: 2px of accent, drawn inside the row's edges, while the row matches :focus-visible or has the attribute
      const ringRules = rules.filter(rule => !rule.selector.includes('td') && rule.selectors.some(s => /(?<!\\):focus-visible/.test(s)))
      for (const rule of ringRules) expect(rule.selectors.map(shape)).toEqual(['.c:focus-visible', '.c[data-focus-visible]'])
      expect(Object.fromEntries(declarations(ringRules).map(d => [d.prop, d.value]))).toEqual({
        'outline-style': 'solid',
        'outline-width': '2px',
        'outline-offset': '-2px',
        'outline-color': 'var(--accent)',
      })
      // The tint stays: no rule for a row or a cell with focus changes a background
      const focusRules = rules.filter(rule => rule.selectors.some(s => FOCUSED.test(s)))
      for (const d of declarations(focusRules)) expect(d.prop).not.toMatch(/^(background|--tw-bg-)/)
      const tinted = declarations(rules.filter(rule => !/(?<!\\):(?!:)[a-z]/.test(rule.selector))).filter(d => d.prop === 'background-color')
      expect(tinted.map(d => d.value.includes(tint ?? '-'))).toEqual(tint ? [true] : [])
    }

    for (const className of [selectedError, selected]) {
      const cellRules = (await rulesOf(className)).filter(rule => rule.selector.includes('td:first-child'))
      // The accent edge, on the first cell, at all times
      const edge = cellRules.filter(rule => !FOCUSED.test(rule.selector))
      expect(edge.map(rule => rule.selectors.map(shape))).toEqual([['.c>td:first-child']])
      expect(declarations(edge).find(d => d.prop === '--tw-shadow')?.value).toBe('inset 2px 0 0 var(--accent)')
      // The ring standing in for it: only while the ring shows, never on a focus with no ring (a click's), and with one
      // more pseudo-class or attribute than the edge's selector, neither marked !important, so it wins over the edge
      const standIn = cellRules.filter(rule => !edge.includes(rule))
      expect(standIn.map(rule => rule.selectors.map(shape))).toEqual([['.c:focus-visible>td:first-child', '.c[data-focus-visible]>td:first-child']])
      expect(declarations(standIn).find(d => d.prop === '--tw-shadow')?.value).toBe('0 0 #0000')
      for (const d of declarations(cellRules)) expect(d.important).toBeFalsy()
    }
    for (const className of [errorNotSelected, ...notSelected]) {
      expect((await rulesOf(className)).filter(rule => rule.selector.includes('td:first-child'))).toEqual([])
    }
  })

  const closers: [string, boolean, (user: User) => Promise<void>][] = [
    ['Escape', true, user => user.keyboard('{Escape}')],
    ['Enter on its X', true, async user => {
      await user.tab()
      expect(screen.getByRole('button', { name: 'Close span detail' })).toHaveFocus()
      await user.keyboard('{Enter}')
    }],
    ['a click on its X', false, user => user.click(screen.getByRole('button', { name: 'Close span detail' }))],
  ]

  it.each(closers)("opened from the keyboard, %s closes it, and focus is back on that span's row", async (_, ring, close) => {
    const user = userEvent.setup()
    await tabToSpans(user)
    await user.keyboard('{ArrowDown}')
    await user.keyboard('{Enter}')
    expect(panelHeading('POST /pay')).toHaveFocus()
    await close(user)
    expect(panel()).toBeNull()
    expect(spanRow('POST /pay')).toHaveFocus()
    // The ring after a key's close, none after a pointer's
    expect(spanRow('POST /pay').hasAttribute(RING_ATTRIBUTE)).toBe(ring)
    expect(tabStops()).toEqual(['-1', '0', '-1'])
    // Closed, as its X always has: no span selected
    expect(spanRow('POST /pay')).toHaveAttribute('aria-selected', 'false')
    expect(spanRow('POST /pay').className).not.toContain(EDGE)
  })

  it('Escape that closes it is taken, so nothing else on the page acts on it as well', async () => {
    const user = userEvent.setup()
    await tabToSpans(user)
    await user.keyboard('{Enter}')
    expect(panelHeading('GET /checkout')).toHaveFocus()
    // fireEvent says false when the key's default was prevented
    expect(fireEvent.keyDown(document.activeElement!, { key: 'Escape' })).toBe(false)
    expect(panel()).toBeNull()
  })

  it('a click on a row gives it focus, the grid\'s Tab stop from then on', async () => {
    const user = userEvent.setup()
    renderAt('/traces/trace-abc')
    await screen.findByText('Span Waterfall')
    await user.click(spanRow('render'))
    expect(spanRow('render')).toHaveFocus()
    expect(tabStops()).toEqual(['-1', '-1', '0'])
    await user.tab()
    await user.tab({ shift: true })
    expect(spanRow('render')).toHaveFocus()
  })

  it('Enter held on its X closes it, and the key repeating on the row it gives focus back to opens nothing', async () => {
    const user = userEvent.setup()
    await tabToSpans(user)
    await user.keyboard('{ArrowDown}{Enter}')
    await user.tab()
    expect(screen.getByRole('button', { name: 'Close span detail' })).toHaveFocus()
    // Pressed, Enter closes it; held, the key goes on, its repeats (user-event marks none) on the row now with focus
    await user.keyboard('{Enter>}')
    expect(panel()).toBeNull()
    expect(spanRow('POST /pay')).toHaveFocus()
    fireEvent.keyDown(spanRow('POST /pay'), { key: 'Enter', repeat: true })
    fireEvent.keyDown(spanRow('POST /pay'), { key: 'Enter', repeat: true })
    await user.keyboard('{/Enter}')
    expect(panel()).toBeNull()
    expect(spanRow('POST /pay')).toHaveFocus()
    // Space held on a row scrolls nothing either, and opens the span once
    const opens = [' ', ' ', ' '].map((key, i) => fireEvent.keyDown(spanRow('POST /pay'), { key, repeat: i > 0 }))
    expect(opens).toEqual([false, false, false])
    expect(panelHeading('POST /pay')).toHaveFocus()
  })

  it.each(closers)(
    "%s puts focus back on the span's row, scrolling the page to it only after a key",
    async (_, ring, close) => {
      const user = userEvent.setup()
      await tabToSpans(user)
      await user.keyboard('{ArrowDown}{Enter}')
      const focus = vi.spyOn(HTMLElement.prototype, 'focus')
      try {
        await close(user)
        expect(spanRow('POST /pay')).toHaveFocus()
        const call = focus.mock.contexts.lastIndexOf(spanRow('POST /pay'))
        expect(call).toBeGreaterThanOrEqual(0)
        // A mouse's close leaves the page where it was scrolled to, as before; a key's brings the row into view
        expect((focus.mock.calls[call]![0] as FocusOptions | undefined)?.preventScroll === true).toBe(!ring)
      } finally {
        focus.mockRestore()
      }
    },
  )

  it('a click opens and closes a span as before, the panel leaving focus where it was', async () => {
    const user = userEvent.setup()
    renderAt('/traces/trace-abc')
    await screen.findByText('Span Waterfall')
    await user.click(spanRow('POST /pay'))
    expect(panel()).not.toBeNull()
    expect(panelHeading('POST /pay')).not.toHaveFocus()
    expect(spanRow('POST /pay').className).toContain(EDGE)
    await user.click(spanRow('render'))
    expect(panelHeading('render')).not.toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Close span detail' }))
    expect(panel()).toBeNull()
  })

  it('opened by a click, Escape closes it too, moving no focus and asking for no ring', async () => {
    const user = userEvent.setup()
    renderAt('/traces/trace-abc')
    await screen.findByText('Span Waterfall')
    await user.click(spanRow('POST /pay'))
    const focused = document.activeElement
    await user.keyboard('{Escape}')
    expect(panel()).toBeNull()
    expect(document.activeElement).toBe(focused)
    expect(document.querySelector(`[${RING_ATTRIBUTE}]`)).toBeNull()
  })

  it('Escape something nearer has taken leaves it open', async () => {
    const user = userEvent.setup()
    renderAt('/traces/trace-abc')
    await screen.findByText('Span Waterfall')
    await user.click(spanRow('POST /pay'))
    // As a menu or a dialog over it takes the key
    const copy = screen.getByRole('button', { name: /Copy Span ID/ })
    copy.addEventListener('keydown', e => e.key === 'Escape' && e.preventDefault())
    act(() => copy.focus())
    await user.keyboard('{Escape}')
    expect(panel()).not.toBeNull()
    expect(copy).toHaveFocus()
  })

  // Escape closes the span panel wherever focus is. Focus goes back to the span's row only when it was inside the
  // panel; otherwise it stays where it was
  const insidePanel: [string, () => HTMLElement][] = [
    ['its heading', () => panelHeading('POST /pay')],
    ['its Copy Span ID button', () => screen.getByRole('button', { name: /Copy Span ID/ })],
    ['its View as JSON button', () => screen.getByRole('button', { name: 'View as JSON' })],
  ]

  it.each(insidePanel)("Escape with focus inside the panel, on %s, closes it and puts focus back on the span's row", async (_, inPanel) => {
    const user = userEvent.setup()
    renderAt('/traces/trace-abc')
    await screen.findByText('Span Waterfall')
    await user.click(spanRow('POST /pay'))
    act(() => inPanel().focus())
    expect(panel()).toContainElement(document.activeElement as HTMLElement)
    await user.keyboard('{Escape}')
    expect(panel()).toBeNull()
    expect(spanRow('POST /pay')).toHaveFocus()
    // A key's close: the row draws its ring
    expect(spanRow('POST /pay')).toHaveAttribute(RING_ATTRIBUTE)
  })

  it("Escape with focus inside the panel puts focus back on the span's row, not on another row All spans' Tab stop has moved to", async () => {
    const user = userEvent.setup()
    renderAt('/traces/trace-abc')
    await screen.findByText('Span Waterfall')
    await user.click(spanRow('POST /pay'))
    act(() => spanRow('render').focus())
    expect(tabStops()).toEqual(['-1', '-1', '0'])
    act(() => panelHeading('POST /pay').focus())
    await user.keyboard('{Escape}')
    expect(panel()).toBeNull()
    expect(spanRow('POST /pay')).toHaveFocus()
    expect(spanRow('POST /pay')).toHaveAttribute(RING_ATTRIBUTE)
  })

  const outsidePanel: [string, (user: User) => Promise<HTMLElement>][] = [
    ['another row of All spans', async user => {
      await user.tab({ shift: true })
      await user.keyboard('{ArrowDown}')
      return spanRow('render')
    }],
    ["the page's back button", async () => {
      const back = screen.getByTitle('Back to Traces')
      act(() => back.focus())
      return back
    }],
    ['nothing, the page itself', async () => {
      act(() => (document.activeElement as HTMLElement).blur())
      return document.body
    }],
  ]

  it.each(outsidePanel)('Escape with focus outside the panel, on %s, closes it and focus stays where it was', async (_, moveFocus) => {
    const user = userEvent.setup()
    await tabToSpans(user)
    await user.keyboard('{ArrowDown}{Enter}')
    expect(panelHeading('POST /pay')).toHaveFocus()
    const there = await moveFocus(user)
    expect(document.activeElement).toBe(there)
    expect(panel()).not.toContainElement(there)
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    try {
      await user.keyboard('{Escape}')
      expect(panel()).toBeNull()
      expect(document.activeElement).toBe(there)
      expect(focus).not.toHaveBeenCalled()
    } finally {
      focus.mockRestore()
    }
    expect(spanRow('POST /pay')).not.toHaveFocus()
    expect(spanRow('POST /pay')).toHaveAttribute('aria-selected', 'false')
  })

  // A click on the panel's X puts focus on the span's row, with no ring and no scroll
  const openedThen: [string, (user: User) => Promise<void>, (user: User, x: HTMLElement) => Promise<void>][] = [
    ['opened by a click', user => user.click(spanRow('POST /pay')), (user, x) => user.click(x)],
    ['opened from the keyboard', async user => {
      await user.tab()
      await user.tab()
      await user.keyboard('{ArrowDown}{Enter}')
    }, (user, x) => user.click(x)],
    // Safari's click, and Firefox's on macOS, doesn't focus the button: focus is elsewhere on the page as the X is clicked
    ['opened by a click, focus then on another row, and the click on the X leaving focus there', async user => {
      await user.click(spanRow('POST /pay'))
      act(() => spanRow('render').focus())
    }, async (_, x) => {
      fireEvent.click(x, { detail: 1 })
    }],
  ]

  it.each(openedThen)("%s, a click on the panel's X puts focus on the span's row, with no ring and no scroll", async (_, open, clickX) => {
    const user = userEvent.setup()
    renderAt('/traces/trace-abc')
    await screen.findByText('Span Waterfall')
    await open(user)
    expect(panelHeading('POST /pay')).toBeInTheDocument()
    const scrollIntoView = vi.fn()
    Element.prototype.scrollIntoView = scrollIntoView
    const scrolls = [vi.spyOn(window, 'scrollTo').mockImplementation(() => {}), vi.spyOn(window, 'scrollBy').mockImplementation(() => {})]
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    const scrolledTo = [window.scrollX, window.scrollY]
    try {
      await clickX(user, screen.getByRole('button', { name: 'Close span detail' }))
      expect(panel()).toBeNull()
      expect(spanRow('POST /pay')).toHaveFocus()
      // No ring: none asked of the browser (focusVisible false), and no attribute standing in for it
      const call = focus.mock.contexts.lastIndexOf(spanRow('POST /pay'))
      expect(call).toBeGreaterThanOrEqual(0)
      expect(focus.mock.calls[call]![0]).toMatchObject({ preventScroll: true, focusVisible: false })
      expect(spanRow('POST /pay')).not.toHaveAttribute(RING_ATTRIBUTE)
      expect(document.querySelector(`[${RING_ATTRIBUTE}]`)).toBeNull()
      // No scroll: the page stays where it was
      expect(scrollIntoView).not.toHaveBeenCalled()
      for (const scroll of scrolls) expect(scroll).not.toHaveBeenCalled()
      expect([window.scrollX, window.scrollY]).toEqual(scrolledTo)
    } finally {
      focus.mockRestore()
      for (const scroll of scrolls) scroll.mockRestore()
      delete (Element.prototype as Partial<Element>).scrollIntoView
    }
  })

  it('a refetch keeps focus on its row, and the Tab stop with it', async () => {
    const user = userEvent.setup()
    const client = newClient()
    await tabToSpans(user, client)
    await user.keyboard('{ArrowDown}')
    // The trace still coming in: a span's duration has grown
    const grown = TRACE.spans.map(span => (span.span_id === 'paint' ? { ...span, duration_ms: 3 } : span))
    answer = { status: 200, body: { data: traceOf(grown), error: null } }
    await act(() => client.refetchQueries())
    await waitFor(() => expect(spanRow('render').querySelectorAll('td')[3]).toHaveTextContent(/^3 ms$/))
    expect(spanRow('POST /pay')).toHaveFocus()
    expect(tabStops()).toEqual(['-1', '0', '-1'])
  })

  it('a span new to the list leaves focus on the span it was on', async () => {
    const user = userEvent.setup()
    const client = newClient()
    await tabToSpans(user, client)
    await user.keyboard('{ArrowDown}')
    const early = { ...TRACE.spans[2]!, id: 'dns', span_id: 'dns', operation_name: 'lookup' }
    answer = { status: 200, body: { data: traceOf([early, ...TRACE.spans]), error: null } }
    await act(() => client.refetchQueries())
    await waitFor(() => expect(rows()).toHaveLength(4))
    expect(spanRow('POST /pay')).toHaveFocus()
    expect(tabStops()).toEqual(['-1', '-1', '0', '-1'])
    await user.keyboard('{ArrowDown}')
    expect(spanRow('render')).toHaveFocus()
  })

  it.each([
    ['a row in the middle', '{ArrowDown}', 'pay', 'render'],
    ['the last row', '{End}', 'paint', 'POST /pay'],
  ])('the span on %s gone from the list, focus goes to the row now in its place', async (_, key, gone, next) => {
    const user = userEvent.setup()
    const client = newClient()
    await tabToSpans(user, client)
    await user.keyboard(key)
    answer = { status: 200, body: { data: traceOf(TRACE.spans.filter(span => span.span_id !== gone)), error: null } }
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    try {
      await act(() => client.refetchQueries())
      await waitFor(() => expect(rows()).toHaveLength(2))
      expect(spanRow(next)).toHaveFocus()
      expect(spanRow(next)).toHaveAttribute('tabindex', '0')
      // Where the page is scrolled to stays: the person may be reading elsewhere on it
      expect(focus.mock.contexts).toEqual([spanRow(next)])
      expect(focus.mock.calls).toEqual([[{ preventScroll: true }]])
    } finally {
      focus.mockRestore()
    }
  })

  it.each(closers)(
    "the open span gone from the list, %s closes the panel and focus goes to the grid's Tab stop",
    async (_, ring, close) => {
      const user = userEvent.setup()
      const client = newClient()
      await tabToSpans(user, client)
      await user.keyboard('{ArrowDown}{Enter}')
      expect(panelHeading('POST /pay')).toHaveFocus()
      answer = { status: 200, body: { data: traceOf(TRACE.spans.filter(span => span.span_id !== 'pay')), error: null } }
      await act(() => client.refetchQueries())
      await waitFor(() => expect(rows()).toHaveLength(2))
      expect(panelHeading('POST /pay')).toHaveFocus()
      await close(user)
      expect(panel()).toBeNull()
      expect(tabStops()).toEqual(['0', '-1'])
      expect(spanRow('GET /checkout')).toHaveFocus()
      expect(spanRow('GET /checkout').hasAttribute(RING_ATTRIBUTE)).toBe(ring)
    },
  )

  // React gives focus back to the element that had it before a commit, once the commit is done (react-dom's
  // restoreSelection), before the page's own fix-up runs
  it('the spans in a new order, the row React moves losing focus as a browser drops it, focus stays with its span', async () => {
    const user = userEvent.setup()
    const client = newClient()
    await tabToSpans(user, client)
    expect(spanRow('GET /checkout')).toHaveFocus()
    // A browser takes focus from a node moved in the page (DOM's remove steps, then HTML's focus fixup); jsdom keeps it
    let dropped = 0
    const dropFocus = (node: Node) => {
      const active = document.activeElement
      if (node.isConnected && active instanceof HTMLElement && node.contains(active)) {
        dropped += 1
        active.blur()
      }
    }
    const { insertBefore, appendChild } = Node.prototype
    const moves = [
      vi.spyOn(Node.prototype, 'insertBefore').mockImplementation(function <T extends Node>(this: Node, node: T, child: Node | null) {
        dropFocus(node)
        return insertBefore.call(this, node, child) as T
      }),
      vi.spyOn(Node.prototype, 'appendChild').mockImplementation(function <T extends Node>(this: Node, node: T) {
        dropFocus(node)
        return appendChild.call(this, node) as T
      }),
    ]
    try {
      const [root, pay, paint] = TRACE.spans
      answer = { status: 200, body: { data: traceOf([pay!, paint!, root!]), error: null } }
      await act(() => client.refetchQueries())
      await waitFor(() => expect(rows()[0]).toHaveTextContent('POST /pay'))
    } finally {
      for (const move of moves) move.mockRestore()
    }
    expect(dropped).toBeGreaterThan(0)
    expect(spanRow('GET /checkout')).toHaveFocus()
    expect(tabStops()).toEqual(['-1', '-1', '0'])
  })

  it('with one span, its row is the Tab stop and the keys keep focus on it', async () => {
    answer = { status: 200, body: { data: traceOf([TRACE.spans[0]!]), error: null } }
    const user = userEvent.setup()
    await tabToSpans(user)
    expect(spanRow('GET /checkout')).toHaveFocus()
    for (const key of ['{ArrowDown}', '{ArrowUp}', '{End}', '{Home}']) {
      await user.keyboard(key)
      expect(spanRow('GET /checkout')).toHaveFocus()
    }
    await user.keyboard('{Enter}')
    expect(panelHeading('GET /checkout')).toHaveFocus()
  })

  it('in a long list, the row a key moves focus to is focused with scrolling left on, to bring it into view', async () => {
    const many = Array.from({ length: 200 }, (_, i) => ({
      ...TRACE.spans[2]!, id: `s${i}`, span_id: `s${i}`, operation_name: `step ${i}`,
    }))
    answer = { status: 200, body: { data: traceOf(many), error: null } }
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    try {
      const user = userEvent.setup()
      await tabToSpans(user)
      await user.keyboard('{End}')
      const last = spanRow('step 199')
      expect(last).toHaveFocus()
      const call = focus.mock.contexts.lastIndexOf(last)
      expect(call).toBeGreaterThanOrEqual(0)
      expect((focus.mock.calls[call]![0] as FocusOptions | undefined)?.preventScroll).not.toBe(true)
      await user.keyboard('{ArrowUp}')
      expect(spanRow('step 198')).toHaveFocus()
      // Brought into view clear of the fixed top bar, as SloDetail scrolls its chart in under it
      for (const row of rows()) expect(row).toHaveClass('scroll-mt-14')
    } finally {
      focus.mockRestore()
    }
  })
})
