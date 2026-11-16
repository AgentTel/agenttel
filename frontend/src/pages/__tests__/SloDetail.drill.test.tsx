import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Suspense, lazy, useEffect, useRef, useSyncExternalStore, type CSSProperties, type ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { api, type SloAgentInsights, type SloBudgetInfo, type SloInfo, type SloSeries } from '@/api/client'
import { WriteAccessProvider } from '@/ui'
import { ok, stubApi, type ApiStub } from '@/test/apiStub'
import { breakdown, newestErrors, requestPage, serveDrill } from '@/test/drillFixtures'
import { SlowBackRouter } from '@/test/slowBackRouter'

// The SLO page's drill-down: the Errors (or Slow requests) chart opens a panel on a bucket or a
// range, kept in the URL; the pick is a band on every chart that shares the time axis; the charts hold
// still while it's open.

// Local times, so the words read the same in any time zone
const local = (h: number, m = 0) => new Date(2026, 10, 12, h, m).getTime()
const Q = 15 * 60_000
// When the chart was read: its last bucket, 16:00, is still filling up
const AS_OF = local(16, 2)
const BAD = [5, 118, 402, 377, 41, 3, 2, 4, 1]

const checkout: SloInfo = {
  id: 'slo-1',
  name: 'checkout-availability',
  service_name: 'checkout',
  operation_name: 'POST /checkout',
  slo_type: 'availability',
  target: 0.995,
  objective: 0.995,
  threshold_ms: null,
  statement: '99.5% availability',
  statement_short: '99.5%',
  bad_noun: 'failed requests',
  window_days: 30,
  created_by: 'slo-agent',
}
const latencySlo: SloInfo = {
  ...checkout,
  name: 'checkout-latency',
  slo_type: 'latency',
  target: 300,
  objective: 0.99,
  threshold_ms: 300,
  statement: '99% of requests under 300 ms',
  statement_short: '99% under 300 ms',
  bad_noun: 'slow requests',
}

const series: SloSeries = {
  slo_id: 'slo-1',
  from: new Date(local(14)).toISOString(),
  to: new Date(AS_OF).toISOString(),
  step_seconds: 900,
  as_of: new Date(AS_OF).toISOString(),
  resolution_seconds: 60,
  slo_updated_at: '2026-11-02T09:14:00Z',
  covered_from: null,
  buckets: BAD.map((bad, i) => ({
    start: new Date(local(14) + i * Q).toISOString(),
    total: 1800,
    errors: bad,
    bad,
    sli: 1 - bad / 1800,
    burn_rate: bad / 1800 / 0.005,
    p99_ms: 250,
  })),
}

let budget: { data: SloBudgetInfo; isLoading: boolean; isError: boolean; refetch: () => void }
const seriesAsked = vi.fn()
const seriesRefetch = vi.fn()
// A test can hold back the series of a range, by its from, as a read still on the wire: the chart's card shows its
// placeholder until the test lets it in. Or have the series come in again, the same figures: the page draws again.
// Or have every read fail
const seriesWire = { held: null as string | null, failing: false, reads: 0, listeners: new Set<() => void>() }
function seriesRead(held: string | null) {
  seriesWire.held = held
  seriesWire.reads++
  for (const listener of seriesWire.listeners) listener()
}
const letSeriesIn = () => seriesRead(null)
const seriesAgain = () => seriesRead(seriesWire.held)
let drillApi: ApiStub

vi.mock('@/hooks/useSlos', () => ({
  useSloBudget: () => budget,
  useSloStatusHistory: () => ({ data: undefined, isLoading: true, isError: false, refetch: vi.fn() }),
  useSloStatusHistoryInRange: () => ({ data: undefined, isLoading: true, isError: false, refetch: vi.fn() }),
  useSloSeries: (_id: string, range: { from: string }, options?: { frozen?: boolean }) => {
    seriesAsked(options)
    useSyncExternalStore(
      listener => {
        seriesWire.listeners.add(listener)
        return () => seriesWire.listeners.delete(listener)
      },
      () => seriesWire.reads,
    )
    const { held } = seriesWire
    if (seriesWire.failing) return { data: undefined, isLoading: false, error: new Error('Server error'), refetch: seriesRefetch, dataUpdatedAt: 0 }
    if (held != null && held === range.from) return { data: undefined, isLoading: true, error: null, refetch: seriesRefetch, dataUpdatedAt: 0 }
    return { data: series, isLoading: false, error: null, refetch: seriesRefetch, dataUpdatedAt: AS_OF }
  },
  useSloBudgetHistory: () => ({
    data: {
      slo_id: 'slo-1',
      window_days: 30,
      step_seconds: 21_600,
      covered_from: null,
      points: [
        { at: new Date(AS_OF - 21_600_000).toISOString(), budget_remaining: 0.8, partial: false },
        { at: new Date(AS_OF).toISOString(), budget_remaining: 0.7, partial: false },
      ],
    },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  }),
}))
vi.mock('@/hooks/useSloAgent', () => ({
  useEditSloTarget: () => ({ mutate: vi.fn(), isPending: false }),
  useSloCorrectionWindows: () => ({ data: [] }),
  useCreateCorrectionWindow: () => ({ mutate: vi.fn(), isPending: false, error: null, reset: vi.fn() }),
  useRemoveCorrectionWindow: () => ({ mutate: vi.fn(), isPending: false }),
}))
vi.mock('@/components/slo/sloForm', async importOriginal => ({
  ...(await importOriginal<typeof import('@/components/slo/sloForm')>()),
  useSloRules: () => null,
  useSloPreview: () => null,
}))
vi.mock('@/hooks/useDeployments', () => ({ useDeployments: () => ({ data: [] }) }))
vi.mock('@/contexts/ThemeContext', () => ({ useTheme: () => ({ resolvedTheme: 'light' }) }))
const { toastDone, toastFailed, copyWithToast } = vi.hoisted(() => ({ toastDone: vi.fn(), toastFailed: vi.fn(), copyWithToast: vi.fn() }))
vi.mock('@/ui/toast', async importOriginal => ({ ...(await importOriginal<typeof import('@/ui/toast')>()), toastDone, toastFailed }))
vi.mock('@/lib/clipboard', async importOriginal => ({ ...(await importOriginal<typeof import('@/lib/clipboard')>()), copyWithToast }))

// The charts draw on a canvas jsdom doesn't have: each gets a stand-in for its ECharts instance whose
// plot is 40 to 520 px across and 12 to 160 px down, so the bands find their place
vi.mock('echarts-for-react/lib/core', () => {
  function EChartsStandIn({ option, style, onChartReady }: { option: unknown; style: CSSProperties; onChartReady?: (chart: unknown) => void }) {
    const latest = useRef(option)
    latest.current = option
    useEffect(() => {
      const axis = () => (latest.current as { xAxis: { min: number; max: number } }).xAxis
      const plot = { left: 40, right: 520, top: 12, bottom: 160 }
      onChartReady?.({
        isDisposed: () => false,
        getWidth: () => 560,
        getHeight: () => Number(style.height),
        convertToPixel: (_: unknown, v: number) => plot.left + ((v - axis().min) / (axis().max - axis().min)) * (plot.right - plot.left),
        containPixel: (_: unknown, [x, y]: number[]) => x! >= plot.left && x! <= plot.right && y! >= plot.top && y! <= plot.bottom,
        dispatchAction: () => {},
        resize: () => {},
        on: () => {},
        off: () => {},
      })
    }, [onChartReady, style.height])
    return <div style={style} />
  }
  return { default: EChartsStandIn }
})

// The app's own ways into the chat beside the page: the sidebar's count, its agents and its account are other tests'
vi.mock('@/components/decisions/useDecisionQueue', async importOriginal => ({
  ...(await importOriginal<typeof import('@/components/decisions/useDecisionQueue')>()),
  useDecisionCount: () => 0,
}))
vi.mock('@/components/layout/SidebarAgentList', () => ({ SidebarAgentList: () => null }))
vi.mock('@/auth/useAuth', () => ({ useAuth: () => ({ logout: vi.fn() }) }))

import { SloDetail } from '../SloDetail'
import { ChatPanelProvider, useChatPanel } from '@/contexts/ChatPanelContext'
import { ChatPanelWrapper } from '@/components/ChatPanelWrapper'
import { CommandPalette } from '@/components/CommandPalette'
import { Sidebar } from '@/components/layout/Sidebar'
import { SidebarProvider } from '@/components/layout/SidebarContext'

// The window: wide enough to dock the panel, or not; a mouse, or a touch screen
let viewport = 1440
let coarse = false
const realMatchMedia = window.matchMedia

// The browser's Back and Forward, and a link followed in the app
let goBack = () => {}
let goForward = () => {}
let goTo = (_: string) => {}
function Where() {
  const { pathname, search } = useLocation()
  const navigate = useNavigate()
  goBack = () => navigate(-1)
  goForward = () => navigate(1)
  goTo = to => navigate(to)
  return <span data-testid="search" data-path={pathname}>{search}</span>
}
const search = () => new URLSearchParams(screen.getByTestId('search').textContent ?? '')
const path = () => screen.getByTestId('search').getAttribute('data-path')

function renderPage(url = '/slos/slo-1') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <WriteAccessProvider readOnlyDemo={false} role="operator">
        <MemoryRouter initialEntries={[url]}>
          <Routes>
            <Route path="/slos/:sloId" element={<><SloDetail /><Where /></>} />
          </Routes>
        </MemoryRouter>
      </WriteAccessProvider>
    </QueryClientProvider>,
  )
}

const errorsChart = () => screen.getByRole('application', { name: /^Errors of POST \/checkout availability/, hidden: true })
const figure = (name: RegExp) => Array.from(document.querySelectorAll('figure')).find(f => name.test(f.getAttribute('aria-label') ?? '')) as HTMLElement
const band = (el: HTMLElement) => el.querySelector<HTMLElement>('[data-band="fill"]')
const bandLeft = (el: HTMLElement) => band(el)?.style.left
// x on the stand-in's plot for a time on the chart's axis, 14:00 to 16:02
const xAt = (t: number) => `${40 + ((t - local(14)) / (AS_OF - local(14))) * 480}px`
const press = (el: HTMLElement, key: string, shiftKey = false) => fireEvent.keyDown(el, { key, shiftKey })
/** A time as the drill writes it into the URL: UTC, to the second. */
const utc = (t: number) => new Date(t).toISOString().replace('.000Z', 'Z')
const drillUrl = (from: number, to: number, chart = 'errors') =>
  `/slos/slo-1?${new URLSearchParams({ drill: chart, dfrom: new Date(from).toISOString(), dto: new Date(to).toISOString() })}`

/** Picks the bucket `back` before the last one with the keys, as a keyboard reader would. */
function pickWithKeys(back: number) {
  const chart = errorsChart()
  act(() => chart.focus())
  for (let i = 0; i < back; i++) press(chart, 'ArrowLeft')
  press(chart, 'Enter')
  return chart
}

beforeEach(() => {
  viewport = 1440
  coarse = false
  window.matchMedia = (query: string) =>
    ({
      matches: query.includes('pointer: coarse') ? coarse : Number(/min-width:\s*(\d+)px/.exec(query)?.[1] ?? Infinity) <= viewport,
      media: query,
      onchange: null,
      addEventListener: () => {},
      removeEventListener: () => {},
      addListener: () => {},
      removeListener: () => {},
      dispatchEvent: () => false,
    }) as MediaQueryList
  vi.spyOn(api, 'getAgentInsights').mockResolvedValue({ agent: { config: { params: {} } }, recommendations: [] } as unknown as SloAgentInsights)
  budget = {
    data: {
      slo: checkout,
      budget: { budget_remaining: 0.7, burn_rate: 0.4, sli: 0.997, status: 'healthy', status_reason: 'within_target', exhaustion_hours: null },
    },
    isLoading: false,
    isError: false,
    refetch: vi.fn(),
  }
  seriesAsked.mockClear()
  seriesRefetch.mockClear()
  seriesWire.held = null
  seriesWire.failing = false
  // The drill's own reads: the 15:00 bucket as its bar has it, unless a test says otherwise
  drillApi = stubApi()
  serveDrill(drillApi, {
    [local(15)]: {
      breakdown: breakdown({
        slo_id: 'slo-1',
        from: new Date(local(15)).toISOString(),
        to: new Date(local(15, 15)).toISOString(),
        as_of: new Date(AS_OF).toISOString(),
        figures: { total: 1800, errors: 41, bad: 41, sli: 1 - 41 / 1800, burn_rate: 41 / 1800 / 0.005, p99_ms: 250 },
        slo_updated_at: '2026-11-02T09:14:00Z',
      }),
      requests: requestPage({
        matched: 41,
        spans: newestErrors(local(15, 15), 20),
        groups: { by: 'status', rows: [{ scheme: 'http', code: 502, spans: 41, weight: 41 }], unattributed: null },
        traces_link: {
          service: 'checkout',
          operation: 'POST /checkout',
          entry: 'served',
          tab: 'errors',
          min_duration: null,
          from: new Date(local(15)).toISOString(),
          to: new Date(local(15, 15)).toISOString(),
        },
      }),
      hasMore: true,
    },
  })
  toastDone.mockClear()
  toastFailed.mockClear()
  copyWithToast.mockReset()
})
afterEach(() => {
  window.matchMedia = realMatchMedia
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('the SLO page’s drill-down', () => {
  it('the Errors chart says how to open its panel; the charts without one say nothing new', () => {
    renderPage()
    expect(screen.getByText('15 min buckets · 953 errors in 16.2k requests · click or drag for details')).toBeInTheDocument()
    expect(screen.getByText('15 min buckets · target 99.50%')).toBeInTheDocument()
    expect(screen.getAllByText(/for details$/)).toHaveLength(1)
    expect(figure(/^SLI of /)).toHaveAttribute('role', 'img')
    expect(figure(/^Error budget left of /)).toHaveAttribute('role', 'img')
  })

  it('on a touch screen it says to tap', () => {
    coarse = true
    renderPage()
    expect(screen.getByText('15 min buckets · 953 errors in 16.2k requests · tap for details')).toBeInTheDocument()
  })

  it('with the panel closed the charts sit in two columns, keep refreshing and show no band', () => {
    const { container } = renderPage()
    expect(container.querySelector('.grid.lg\\:grid-cols-2')).not.toBeNull()
    expect(container.querySelectorAll('[data-band]')).toHaveLength(0)
    expect(seriesAsked).toHaveBeenLastCalledWith({ frozen: false })
    expect(screen.queryByRole('complementary')).not.toBeInTheDocument()
  })

  it('Enter on a bucket opens the panel beside the page, in the URL, with focus on its heading', () => {
    const { container } = renderPage()
    pickWithKeys(4)
    const panel = screen.getByRole('complementary', { name: 'Errors, 12\u00a0Nov\u00a015:00 – 15:15' })
    expect(within(panel).getByText('Errors · POST /checkout availability')).toBeInTheDocument()
    expect(within(panel).getByRole('heading', { level: 2, name: '12\u00a0Nov\u00a015:00 – 15:15' })).toHaveFocus()
    expect(search().get('drill')).toBe('errors')
    expect(Date.parse(search().get('dfrom') as string)).toBe(local(15))
    expect(Date.parse(search().get('dto') as string)).toBe(local(15, 15))
    // The page narrows: its charts go to one column, and the chart holds still
    expect(container.querySelector('.grid.lg\\:grid-cols-2')).toBeNull()
    expect(seriesAsked).toHaveBeenLastCalledWith({ frozen: true })
  })

  it('outlines the Errors card while its panel is open, and scrolls the whole card into view once the page has made room', async () => {
    const scrolled = vi.fn()
    Element.prototype.scrollIntoView = scrolled
    try {
      renderPage()
      const card = () => errorsChart().closest('.rounded-token') as HTMLElement
      expect(card()).not.toHaveClass('outline')
      pickWithKeys(4)
      expect(card()).toHaveClass('outline', 'outline-2', 'outline-offset-2', 'outline-accent')
      // The other charts carry the band, not the outline
      expect(figure(/^SLI of /).closest('.rounded-token')).not.toHaveClass('outline')
      await waitFor(() => expect(scrolled).toHaveBeenCalled())
      expect(scrolled.mock.contexts.at(-1)).toBe(card())
      expect(scrolled).toHaveBeenLastCalledWith({ block: 'nearest' })
      await userEvent.setup().keyboard('{Escape}')
      expect(card()).not.toHaveClass('outline')
    } finally {
      // jsdom has none
      delete (Element.prototype as Partial<Element>).scrollIntoView
    }
  })

  it('draws the pick as a band on every chart that shares the time axis, never on Error budget left', () => {
    renderPage()
    pickWithKeys(4)
    for (const name of [/^SLI of /, /^Burn rate of /, /^Errors of /]) {
      expect(bandLeft(figure(name)), String(name)).toBe(xAt(local(15)))
    }
    expect(band(figure(/^Error budget left of /))).toBeNull()
  })

  it('the chart’s live region reads the bucket and its errors, counted as the panel counts them', () => {
    renderPage()
    const chart = errorsChart()
    act(() => chart.focus())
    expect(chart.querySelector('[aria-live]')).toHaveTextContent('12 Nov 16:00 – 16:15, 1 error')
    press(chart, 'ArrowLeft')
    expect(chart.querySelector('[aria-live]')).toHaveTextContent('12 Nov 15:45 – 16:00, 4 errors')
    press(chart, 'ArrowLeft', true)
    press(chart, 'ArrowLeft', true)
    expect(chart.querySelector('[aria-live]')).toHaveTextContent('12 Nov 15:15 – 16:00, 3 buckets, 9 errors')
  })

  it('Earlier and Later move the panel and its band by the selection’s own length', async () => {
    const user = userEvent.setup()
    renderPage(drillUrl(local(14, 15), local(15)))
    const panel = screen.getByRole('complementary')
    expect(within(panel).getByRole('heading', { level: 2 })).toHaveTextContent('12 Nov 14:15 – 15:00 · 45 min')
    await user.click(within(panel).getByRole('button', { name: 'Later' }))
    expect(within(panel).getByRole('heading', { level: 2 })).toHaveTextContent('12 Nov 15:00 – 15:45 · 45 min')
    expect(bandLeft(figure(/^SLI of /))).toBe(xAt(local(15)))
    await user.click(within(panel).getByRole('button', { name: 'Earlier' }))
    await user.click(within(panel).getByRole('button', { name: 'Earlier' }))
    expect(within(panel).getByRole('heading', { level: 2 })).toHaveTextContent('12 Nov 14:00 – 14:45 · 45 min')
    // Off at the chart's start, and focus stays on it rather than dropping to the page
    const earlier = within(panel).getByRole('button', { name: 'Earlier' })
    expect(earlier).toHaveAttribute('aria-disabled', 'true')
    expect(earlier).toHaveFocus()
    expect(panel.querySelector('[aria-live="polite"]')).toHaveTextContent('12 Nov 14:00 – 14:45 · 45 min')
  })

  it('the last bucket reads in progress, and Later is off on it', () => {
    renderPage()
    pickWithKeys(0)
    const panel = screen.getByRole('complementary', { name: 'Errors, 12\u00a0Nov\u00a016:00 – 16:15 · in progress' })
    expect(within(panel).getByRole('heading', { level: 2 })).toHaveTextContent('12 Nov 16:00 – 16:15 · in progress')
    expect(within(panel).getByRole('button', { name: 'Later' })).toHaveAttribute('aria-disabled', 'true')
    expect(Date.parse(search().get('dto') as string)).toBe(local(16, 15))
  })

  it('Esc closes it and puts focus back on the chart, on the same bucket', async () => {
    const user = userEvent.setup()
    const { container } = renderPage()
    pickWithKeys(4)
    await user.click(screen.getByRole('button', { name: 'Later' }))
    await user.keyboard('{Escape}')
    expect(screen.queryByRole('complementary')).not.toBeInTheDocument()
    expect(search().get('drill')).toBeNull()
    const chart = errorsChart()
    expect(chart).toHaveFocus()
    expect(chart.querySelector('[aria-live]')).toHaveTextContent('12 Nov 15:15 – 15:30, 3 errors')
    expect(container.querySelector('.grid.lg\\:grid-cols-2')).not.toBeNull()
    expect(container.querySelectorAll('[data-band]')).toHaveLength(0)
    expect(seriesAsked).toHaveBeenLastCalledWith({ frozen: false })
  })

  it('Zoom page to this sets the page’s range to the selection and closes the panel', async () => {
    vi.useFakeTimers({ now: AS_OF, toFake: ['Date'] })
    const user = userEvent.setup()
    renderPage(drillUrl(local(14, 15), local(15)))
    await user.click(screen.getByRole('button', { name: 'Zoom page to this' }))
    expect(screen.queryByRole('complementary')).not.toBeInTheDocument()
    // In the form the drill's own times have in the URL, never this browser's offset
    expect(search().get('from')).toBe(utc(local(14, 15)))
    expect(search().get('to')).toBe(utc(local(15)))
    expect(search().get('drill')).toBeNull()
  })

  it.each([
    ['docked beside the page', 1440],
    ['a sheet', 900],
  ])('after Zoom page to this on the panel %s, focus goes to the chart once it’s drawn on the new range', async (_, width) => {
    viewport = width
    vi.useFakeTimers({ now: AS_OF, toFake: ['Date'] })
    const user = userEvent.setup()
    renderPage(drillUrl(local(14, 15), local(15)))
    // The new range's series is still on its way: the Errors card holds its placeholder, with no chart to focus
    seriesWire.held = utc(local(14, 15))
    await user.click(await screen.findByRole('button', { name: 'Zoom page to this' }))
    expect(screen.queryByRole('application', { hidden: true })).not.toBeInTheDocument()
    // The sheet hands focus back a moment after it's gone
    await act(() => new Promise(resolve => setTimeout(resolve, 0)))
    act(() => letSeriesIn())
    expect(errorsChart()).toHaveFocus()
  })

  it.each([
    ['docked beside the page', 1440],
    ['a sheet', 900],
  ])('after Zoom page to this on the panel %s, focus goes to the chart when the page draws again before its range moves', async (_, width) => {
    viewport = width
    vi.useFakeTimers({ now: AS_OF, toFake: ['Date'] })
    renderPage(drillUrl(local(14, 15), local(15)))
    seriesWire.held = utc(local(14, 15))
    const zoom = await screen.findByRole('button', { name: 'Zoom page to this' })
    act(() => zoom.focus())
    // The router moves to the new range in a transition: a read that comes in first, here the chart's series again,
    // draws the page with the panel still open and focus still on Zoom page to this
    act(() => {
      fireEvent.click(zoom)
      seriesAgain()
    })
    expect(screen.queryByRole('application', { hidden: true })).not.toBeInTheDocument()
    await act(() => new Promise(resolve => setTimeout(resolve, 0)))
    act(() => letSeriesIn())
    expect(errorsChart()).toHaveFocus()
  })

  it('Zoom page to this with nothing to zoom to leaves the page as it is, and focus with it', async () => {
    // This browser's clock is a little behind the server's: the last bucket, filling up as the chart read it, starts at
    // this browser's now, to the second
    vi.useFakeTimers({ now: local(16) + 500, toFake: ['Date'] })
    const user = userEvent.setup()
    renderPage()
    pickWithKeys(0)
    const before = search().toString()
    const zoom = screen.getByRole('button', { name: 'Zoom page to this' })
    await user.click(zoom)
    expect(screen.getByRole('complementary')).toBeInTheDocument()
    expect(search().toString()).toBe(before)
    expect(zoom).toHaveFocus()
    // Back closes it later with focus outside it, which stays where the reader left it, as it does for any panel
    act(() => zoom.blur())
    await act(async () => goBack())
    expect(screen.queryByRole('complementary')).not.toBeInTheDocument()
    expect(search().get('drill')).toBeNull()
    expect(document.body).toHaveFocus()
  })

  it('after Zoom page to this, focus the reader has put somewhere else meanwhile stays there', async () => {
    vi.useFakeTimers({ now: AS_OF, toFake: ['Date'] })
    const user = userEvent.setup()
    renderPage(drillUrl(local(14, 15), local(15)))
    seriesWire.held = utc(local(14, 15))
    await user.click(screen.getByRole('button', { name: 'Zoom page to this' }))
    const more = screen.getByRole('button', { name: 'More actions' })
    act(() => more.focus())
    act(() => letSeriesIn())
    expect(more).toHaveFocus()
  })

  it('Copy link copies the page with its range pinned where the chart read it', async () => {
    const user = userEvent.setup()
    copyWithToast.mockResolvedValue(true)
    renderPage('/slos/slo-1?from=now-2h')
    pickWithKeys(4)
    await user.click(screen.getByRole('button', { name: 'Copy link' }))
    await waitFor(() => expect(toastDone).toHaveBeenCalledWith('Link copied'))
    // Through the app's own copy toast, which words a failure for a link and stays quiet on success
    expect(copyWithToast).toHaveBeenCalledWith(expect.any(String), 'link', { hint: null, quiet: true })
    const link = new URL(copyWithToast.mock.calls[0]?.[0] as string)
    expect(link.pathname).toBe('/slos/slo-1')
    expect(Date.parse(link.searchParams.get('from') as string)).toBe(AS_OF - 2 * 3_600_000)
    expect(Date.parse(link.searchParams.get('to') as string)).toBe(AS_OF)
    expect(link.searchParams.get('drill')).toBe('errors')
    expect(Date.parse(link.searchParams.get('dfrom') as string)).toBe(local(15))
  })

  it('under 1024 px it is a sheet over the dimmed page, and the page keeps its two columns', async () => {
    viewport = 900
    const { container } = renderPage()
    pickWithKeys(4)
    const sheet = await screen.findByRole('dialog', { name: 'Errors, 12\u00a0Nov\u00a015:00 – 15:15' })
    expect(within(sheet).getByRole('heading', { level: 2 })).toHaveFocus()
    expect(screen.queryByRole('complementary')).not.toBeInTheDocument()
    expect(container.querySelector('.grid.lg\\:grid-cols-2')).not.toBeNull()
    expect(seriesAsked).toHaveBeenLastCalledWith({ frozen: true })
  })

  it('a link to times off the chart’s buckets opens on the buckets they fall in, and the URL follows', async () => {
    // Read at a 5-minute step, opened on this chart's 15
    renderPage(drillUrl(local(14, 20), local(14, 40)))
    expect(screen.getByRole('complementary', { name: 'Errors, 12\u00a0Nov\u00a014:15 – 14:45' })).toBeInTheDocument()
    await waitFor(() => expect(Date.parse(search().get('dfrom') as string)).toBe(local(14, 15)))
    expect(Date.parse(search().get('dto') as string)).toBe(local(14, 45))
    expect(bandLeft(figure(/^SLI of /))).toBe(xAt(local(14, 15)))
    // Its reads are on whole buckets, which the server takes
    await waitFor(() => expect(drillApi.callsTo('GET /api/slos/:id/breakdown').length).toBeGreaterThan(0))
    expect(drillApi.callsTo('GET /api/slos/:id/breakdown').map(c => Date.parse(c.query.get('from') as string))).toEqual([local(14, 15)])
  })

  it('a link to times outside the chart opens nothing, and leaves the URL', async () => {
    renderPage(drillUrl(local(10), local(10, 15)))
    expect(screen.queryByRole('complementary')).not.toBeInTheDocument()
    await waitFor(() => expect(search().get('drill')).toBeNull())
    expect(search().get('dfrom')).toBeNull()
    expect(drillApi.callsTo('GET /api/slos/:id/breakdown')).toEqual([])
    expect(seriesAsked).toHaveBeenLastCalledWith({ frozen: false })
  })

  it('a link opens the panel once the chart is in', () => {
    renderPage(drillUrl(local(14, 15), local(15)))
    expect(screen.getByRole('complementary', { name: 'Errors, 12\u00a0Nov\u00a014:15 – 15:00' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { level: 2, name: '12\u00a0Nov\u00a014:15 – 15:00 ·\u00a045\u00a0min' })).toBeInTheDocument()
    expect(bandLeft(figure(/^Burn rate of /))).toBe(xAt(local(14, 15)))
  })

  describe('the panel’s sections', () => {
    it('reads the picked bucket with the chart’s plan and shows what happened in it, in order', async () => {
      renderPage()
      pickWithKeys(4)
      const panel = screen.getByRole('complementary', { name: 'Errors, 12\u00a0Nov\u00a015:00 – 15:15' })
      await within(panel).findByText('Showing 20 of 41 · newest first · each opens its trace')
      expect(within(panel).getAllByRole('heading', { level: 3 }).map(h => h.textContent)).toEqual([
        'What the agents did',
        'What changed',
        'By status',
        'The errors',
      ])
      expect(within(panel).getByText('of 1,800 requests')).toBeInTheDocument()
      const [read] = drillApi.callsTo('GET /api/slos/:id/breakdown')
      expect(read?.params.id).toBe('slo-1')
      expect(Date.parse(read?.query.get('from') as string)).toBe(local(15))
      expect(Date.parse(read?.query.get('to') as string)).toBe(local(15, 15))
      expect(read?.query.get('as_of')).toBe(series.as_of)
      expect(read?.query.get('step')).toBe('900')
      expect(read?.query.get('resolution')).toBe('60')
      // The bucket matches its bar: the chart stays as it was read
      expect(seriesRefetch).not.toHaveBeenCalled()
      const traces = within(panel).getByRole('link', { name: 'Open in Traces' })
      expect(traces.getAttribute('href')).toMatch(/^\/traces\?from=[^&]+&to=[^&]+&tab=errors&service=checkout&operation=POST\+%2Fcheckout&entry=served$/)
      expect(within(panel).getAllByRole('link', { name: /^\d\d:\d\d:\d\d 502/ })[0]).toHaveAttribute('href', expect.stringMatching(/^\/traces\/trace-/))
    })

    it('the last bucket’s pin ends where the chart read, and its figures are so far', async () => {
      renderPage()
      pickWithKeys(0)
      await waitFor(() => expect(drillApi.callsTo('GET /api/slos/:id/breakdown')).toHaveLength(1))
      expect(drillApi.callsTo('GET /api/slos/:id/breakdown')[0]?.query.get('to')).toBe(series.to)
    })

    it('a closed bucket whose figures moved since the chart was read reads the chart once more', async () => {
      drillApi.use({
        'GET /api/slos/:id/breakdown': () => ({
          status: 200,
          body: { data: breakdown({ figures: { total: 1803, errors: 44, bad: 44, sli: 0.9756, burn_rate: 4.9, p99_ms: 250 } }), error: null },
        }),
      })
      renderPage()
      pickWithKeys(4)
      await waitFor(() => expect(seriesRefetch).toHaveBeenCalledTimes(1))
    })

    it('on a phone the sheet holds the same sections, with the footer under them', async () => {
      viewport = 375
      coarse = true
      renderPage(drillUrl(local(15), local(15, 15)))
      const sheet = await screen.findByRole('dialog', { name: 'Errors, 12\u00a0Nov\u00a015:00 – 15:15' })
      await within(sheet).findByText('Showing 20 of 41 · newest first · each opens its trace')
      expect(within(sheet).getAllByRole('heading', { level: 3 }).map(h => h.textContent)).toEqual([
        'What the agents did',
        'What changed',
        'By status',
        'The errors',
      ])
      for (const name of ['Open in Traces', 'Zoom page to this', 'Copy link']) {
        expect(within(sheet).getByRole(name === 'Open in Traces' ? 'link' : 'button', { name })).toBeInTheDocument()
      }
      expect(screen.getByText('15 min buckets · 953 errors in 16.2k requests · tap for details')).toBeInTheDocument()
    })
  })

  describe('a latency SLO', () => {
    beforeEach(() => {
      budget = { ...budget, data: { ...budget.data, slo: latencySlo } }
    })

    it('with the panel closed p99 spans both columns; beside the docked panel every chart has the one column', () => {
      const { unmount } = renderPage()
      const p99Card = () => figure(/^p99 of /).closest('.grid > *') as HTMLElement
      expect(p99Card()).toHaveClass('lg:col-span-2')
      unmount()
      const { container } = renderPage(drillUrl(local(15), local(15, 15), 'slow'))
      expect(screen.getByRole('complementary')).toBeInTheDocument()
      expect(p99Card()).not.toHaveClass('lg:col-span-2')
      expect(container.querySelector('.lg\\:col-span-2')).toBeNull()
    })

    it('opens its Slow requests panel, with the band on p99 too', () => {
      renderPage(drillUrl(local(15), local(15, 15), 'slow'))
      expect(screen.getByRole('complementary', { name: 'Slow requests, 12\u00a0Nov\u00a015:00 – 15:15' })).toBeInTheDocument()
      expect(screen.getByText('Slow requests · POST /checkout latency')).toBeInTheDocument()
      for (const name of [/^SLI of /, /^Burn rate of /, /^Slow requests of /, /^p99 of /]) {
        expect(bandLeft(figure(name)), String(name)).toBe(xAt(local(15)))
      }
      expect(screen.getByText('15 min buckets · 953 over 300 ms in 16.2k requests · click or drag for details')).toBeInTheDocument()
    })

    it('a link to the Errors chart it doesn’t have opens nothing', () => {
      renderPage(drillUrl(local(15), local(15, 15)))
      expect(screen.queryByRole('complementary')).not.toBeInTheDocument()
      expect(seriesAsked).toHaveBeenLastCalledWith({ frozen: false })
    })
  })
})

describe('the drill-down and the chat, one panel on the right at a time', () => {
  // The page as the app holds it: with the chat and its ways in (the sidebar's Ask Agent, the command palette's Open
  // Chat, Ctrl+Shift+C), and the SLO list as the entry before it, so Back says how far it goes. Back and Forward land
  // `landsIn` ms after they're asked for, as a browser's do; at once with none. `page` is the SLO page, or the page
  // as App.tsx has it, lazy; `seen` takes whether the chat is open on each render of its context, from the first
  function renderWithChat(
    url = '/slos/slo-1',
    { landsIn, page = <SloDetail />, seen }: { landsIn?: number; page?: ReactNode; seen?: boolean[] } = {},
  ) {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    return render(
      <QueryClientProvider client={client}>
        <WriteAccessProvider readOnlyDemo={false} role="operator">
          <SlowBackRouter initialEntries={['/slos', url]} initialIndex={1} landsIn={landsIn}>
            <ChatPanelProvider>
              {seen && <ChatSeen seen={seen} />}
              <SidebarProvider>
                <CommandPalette />
                <ChatPanelWrapper />
                <Sidebar showLogout={false} />
                <Routes>
                  <Route path="/slos" element={<Where />} />
                  <Route path="/slos/:sloId" element={<>{page}<Where /></>} />
                </Routes>
              </SidebarProvider>
            </ChatPanelProvider>
          </SlowBackRouter>
        </WriteAccessProvider>
      </QueryClientProvider>,
    )
  }
  function ChatSeen({ seen }: { seen: boolean[] }) {
    seen.push(useChatPanel().isOpen)
    return null
  }

  const question = () => screen.getByRole<HTMLTextAreaElement>('textbox', { name: 'Ask a question', hidden: true })
  /** The chat slides in from the window's right edge, and stays in the page once it's closed. */
  const chatRoot = () => question().closest('.fixed') as HTMLElement
  const chatOpen = () => chatRoot().classList.contains('translate-x-0')
  const drillPanel = () => screen.queryByRole('complementary', { name: /^Errors, / }) ?? screen.queryByRole('dialog', { name: /^Errors, / })
  const drillHeading = () => within(drillPanel() as HTMLElement).getByRole('heading', { level: 2 })
  const askAgent = () => screen.getByRole('button', { name: 'Ask Agent' })
  const moment = (ms: number) => act(() => new Promise(resolve => setTimeout(resolve, ms)))

  const openers: Record<string, (user: ReturnType<typeof userEvent.setup>) => Promise<void>> = {
    'the sidebar’s Ask Agent': user => user.click(askAgent()),
    'the command palette’s Open Chat': async user => {
      await user.keyboard('{Control>}k{/Control}')
      // Its words in one go, not a key at a time: each key filters the whole list again
      fireEvent.change(screen.getByPlaceholderText('Search pages, agents, services and SLOs…'), { target: { value: 'Open Chat' } })
      // Where focus goes from the key that opens the chat
      moves = []
      await user.keyboard('{Enter}')
    },
    'Ctrl+Shift+C': user => user.keyboard('{Control>}{Shift>}C{/Shift}{/Control}'),
  }
  /** Where focus goes from the opener's click or key on: the question box, after Ask Agent itself for a click there. */
  const straightToTheBox = (opener: string) => (opener === 'the sidebar’s Ask Agent' ? [askAgent(), question()] : [question()])

  // Where focus goes, in order
  let moves: Element[] = []
  const onFocusIn = (e: FocusEvent) => moves.push(e.target as Element)
  beforeEach(() => {
    moves = []
    document.addEventListener('focusin', onFocusIn)
    // cmdk measures and scrolls its list, and the chat scrolls to its last message: jsdom does neither
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
    Element.prototype.scrollIntoView = () => {}
  })
  afterEach(() => {
    document.removeEventListener('focusin', onFocusIn)
    delete (Element.prototype as Partial<Element>).scrollIntoView
  })

  it.each([
    ['the sidebar’s Ask Agent', 'docked beside the page', 1440],
    ['the command palette’s Open Chat', 'docked beside the page', 1440],
    ['Ctrl+Shift+C', 'docked beside the page', 1440],
    // The sheet is a dialog over the dimmed page, so the sidebar can't be reached while it's open
    ['the command palette’s Open Chat', 'a sheet', 900],
    ['Ctrl+Shift+C', 'a sheet', 900],
  ])('%s closes the panel %s as its Close does, and the chat opens with focus straight in its question box', async (opener, _, width) => {
    viewport = width
    const user = userEvent.setup()
    renderWithChat()
    pickWithKeys(4)
    await waitFor(() => expect(drillPanel()).not.toBeNull())
    expect(drillHeading()).toHaveFocus()
    expect(search().get('drill')).toBe('errors')
    expect(chatOpen()).toBe(false)
    // What the chart's live region says from now on
    const region = errorsChart().querySelector('[aria-live]') as HTMLElement
    const said: string[] = []
    const listen = new MutationObserver(() => said.push(region.textContent ?? ''))
    listen.observe(region, { childList: true, characterData: true, subtree: true })
    moves = []
    await openers[opener]!(user)
    expect(drillPanel()).toBeNull()
    expect(search().get('drill')).toBeNull()
    // The entry it opened is gone, and only that one: the page is where it was
    expect(path()).toBe('/slos/slo-1')
    expect(chatOpen()).toBe(true)
    // It slides in, as it always has: the panel has already gone
    expect(chatRoot()).toHaveClass('transition-transform')
    // At once, with no stop on the chart (its tooltip, the bucket read out again) or the page on the way
    expect(question()).toHaveFocus()
    expect(moves).toEqual(straightToTheBox(opener))
    // Nor after: not the chat's 200 ms, nor the sheet handing focus back to the chart once it has gone
    await moment(250)
    expect(question()).toHaveFocus()
    expect(moves).toEqual(straightToTheBox(opener))
    listen.disconnect()
    expect(said).toEqual([])
    // Back leaves the page
    await act(async () => goBack())
    expect(path()).toBe('/slos')
  })

  it.each([
    ['Close', 'docked beside the page', 1440],
    ['Esc', 'docked beside the page', 1440],
    ['Close', 'a sheet', 900],
    ['Esc', 'a sheet', 900],
  ])('its own %s, %s with the chat beside it, still puts focus back on the chart', async (how, _, width) => {
    viewport = width
    const user = userEvent.setup()
    renderWithChat()
    pickWithKeys(4)
    await waitFor(() => expect(drillHeading()).toHaveFocus())
    moves = []
    if (how === 'Close') await user.click(within(drillPanel() as HTMLElement).getByRole('button', { name: 'Close' }))
    else await user.keyboard('{Escape}')
    await waitFor(() => expect(errorsChart()).toHaveFocus())
    expect(drillPanel()).toBeNull()
    expect(chatOpen()).toBe(false)
    expect(moves.at(-1)).toBe(errorsChart())
  })

  it.each([
    ['Enter on a bucket', () => void pickWithKeys(4)],
    [
      'a range picked with the keys',
      () => {
        const chart = errorsChart()
        act(() => chart.focus())
        press(chart, 'ArrowLeft')
        press(chart, 'ArrowLeft', true)
        press(chart, 'Enter')
      },
    ],
    ['a link to it followed in the app', () => act(async () => goTo(drillUrl(local(15), local(15, 15))))],
  ])('%s opens the panel and closes the chat, which keeps its question; focus is on the panel’s heading', async (_, openPanel) => {
    const user = userEvent.setup()
    renderWithChat()
    await user.click(askAgent())
    await waitFor(() => expect(question()).toHaveFocus())
    fireEvent.change(question(), { target: { value: 'how is checkout?' } })
    await openPanel()
    expect(drillPanel()).not.toBeNull()
    expect(search().get('drill')).toBe('errors')
    expect(chatOpen()).toBe(false)
    // At once, not sliding off over the panel
    expect(chatRoot()).toHaveClass('transition-none')
    expect(chatRoot()).not.toHaveClass('transition-transform')
    expect(localStorage.getItem('agenttel_chat_open')).toBe('false')
    expect(drillHeading()).toHaveFocus()
    expect(question().value).toBe('how is checkout?')
  })

  it('a sheet opening closes the chat, focus on its heading', async () => {
    viewport = 900
    const user = userEvent.setup()
    renderWithChat()
    await user.click(askAgent())
    await waitFor(() => expect(question()).toHaveFocus())
    pickWithKeys(4)
    const sheet = await screen.findByRole('dialog', { name: /^Errors, / })
    expect(chatOpen()).toBe(false)
    await waitFor(() => expect(within(sheet).getByRole('heading', { level: 2 })).toHaveFocus())
  })

  it('Forward to the panel’s entry, popped by the chat opening, opens it again and closes the chat; Back goes one entry', async () => {
    const user = userEvent.setup()
    renderWithChat()
    pickWithKeys(4)
    await user.click(askAgent())
    expect(drillPanel()).toBeNull()
    // Within the chat's 200 ms: its focus mustn't come to the box once it has closed
    await act(async () => goForward())
    expect(drillPanel()).not.toBeNull()
    expect(search().get('drill')).toBe('errors')
    expect(chatOpen()).toBe(false)
    expect(drillHeading()).toHaveFocus()
    await moment(250)
    expect(drillHeading()).toHaveFocus()
    await act(async () => goBack())
    expect(drillPanel()).toBeNull()
    expect(path()).toBe('/slos/slo-1')
    expect(chatOpen()).toBe(false)
  })

  it.each([
    ['docked beside the page', 1440],
    ['a sheet', 900],
  ])('with the chat stored open and the panel in the link, the page opens with the panel %s and the chat closed', async (_, width) => {
    viewport = width
    localStorage.setItem('agenttel_chat_open', 'true')
    renderWithChat(drillUrl(local(15), local(15, 15)))
    await waitFor(() => expect(drillPanel()).not.toBeNull())
    expect(chatOpen()).toBe(false)
    expect(localStorage.getItem('agenttel_chat_open')).toBe('false')
    // The chat's own focus, 200 ms after it opened at load, doesn't come: its box is off the window
    await moment(250)
    expect(drillHeading()).toHaveFocus()
    expect(question()).not.toHaveFocus()
    expect(moves).not.toContain(question())
  })

  it('the chat keeps its conversation and its question while the panel is open', async () => {
    drillApi.use({ 'POST /api/chat': () => ok({ reply: 'Checkout is within its target.', sources: [], agent_id: null }) })
    const user = userEvent.setup()
    renderWithChat()
    await user.click(askAgent())
    await user.type(question(), 'how is checkout?{Enter}')
    await screen.findByText('Checkout is within its target.')
    await user.type(question(), 'and payments?')
    pickWithKeys(4)
    expect(drillPanel()).not.toBeNull()
    expect(chatOpen()).toBe(false)
    await user.click(askAgent())
    expect(drillPanel()).toBeNull()
    expect(chatOpen()).toBe(true)
    expect(screen.getByText('how is checkout?')).toBeInTheDocument()
    expect(screen.getByText('Checkout is within its target.')).toBeInTheDocument()
    expect(question().value).toBe('and payments?')
  })

  it('a panel a link opened, closed by the chat opening, leaves the URL in place, as its Close does', async () => {
    const user = userEvent.setup()
    renderWithChat(drillUrl(local(15), local(15, 15)))
    await waitFor(() => expect(drillPanel()).not.toBeNull())
    await user.click(askAgent())
    expect(drillPanel()).toBeNull()
    expect(search().get('drill')).toBeNull()
    // No entry popped: the link's own entry, now without the panel, and the list before it
    expect(path()).toBe('/slos/slo-1')
    expect(chatOpen()).toBe(true)
    await act(async () => goBack())
    expect(path()).toBe('/slos')
  })

  describe('a page loaded with drill= in its URL, the chat stored open', () => {
    // The URL the app loads on, which the chat reads before the page's code is in: the window's, as BrowserRouter's is
    const loadOn = (url: string) => window.history.replaceState(null, '', url)
    afterEach(() => loadOn('/'))

    /** The SLO page as App.tsx has it, lazy: its code comes in when the test lets it. */
    function lazyPage() {
      let letIn = () => {}
      const Page = lazy(
        () =>
          new Promise<{ default: typeof SloDetail }>(resolve => {
            letIn = () => resolve({ default: SloDetail })
          }),
      )
      return {
        page: (
          <Suspense fallback={<span>Loading...</span>}>
            <Page />
          </Suspense>
        ),
        codeIn: () => act(async () => letIn()),
      }
    }

    it.each([
      ['docked beside the page', 1440],
      ['a sheet', 900],
    ])('the chat is closed from the first render, and stored so, before and after the page’s code and its chart come in; the panel opens %s', async (_, width) => {
      viewport = width
      const url = drillUrl(local(15), local(15, 15))
      loadOn(url)
      localStorage.setItem('agenttel_chat_open', 'true')
      const seen: boolean[] = []
      const { page, codeIn } = lazyPage()
      // The chart's series, on the SLO's own 30 days, still on the wire once the code is in
      seriesWire.held = 'now-30d'
      renderWithChat(url, { page, seen })
      expect(seen[0]).toBe(false)
      expect(screen.getByText('Loading...')).toBeInTheDocument()
      expect(chatOpen()).toBe(false)
      expect(localStorage.getItem('agenttel_chat_open')).toBe('false')
      await codeIn()
      expect(screen.queryByText('Loading...')).not.toBeInTheDocument()
      expect(drillPanel()).toBeNull()
      expect(chatOpen()).toBe(false)
      act(() => letSeriesIn())
      await waitFor(() => expect(drillPanel()).not.toBeNull())
      expect(chatOpen()).toBe(false)
      expect(localStorage.getItem('agenttel_chat_open')).toBe('false')
      // Never open, and never with focus, past the 200 ms the chat's own focus would come at
      await moment(250)
      expect(seen).not.toContain(true)
      expect(moves).not.toContain(question())
      expect(drillHeading()).toHaveFocus()
    })

    it.each([
      ['a chart the page doesn’t have', () => drillUrl(local(15), local(15, 15), 'slow')],
      ['buckets outside the chart', () => drillUrl(local(10), local(10, 15))],
      [
        'a read of the chart that fails',
        () => {
          seriesWire.failing = true
          return drillUrl(local(15), local(15, 15))
        },
      ],
    ])('a link to a panel the page can’t open, %s, opens nothing: the chat stays closed too', async (_, link) => {
      const url = link()
      loadOn(url)
      localStorage.setItem('agenttel_chat_open', 'true')
      const seen: boolean[] = []
      const user = userEvent.setup()
      renderWithChat(url, { seen })
      await moment(250)
      expect(drillPanel()).toBeNull()
      expect(chatOpen()).toBe(false)
      expect(seen).not.toContain(true)
      expect(localStorage.getItem('agenttel_chat_open')).toBe('false')
      expect(moves).not.toContain(question())
      // The chat still opens, as it always has
      await user.click(askAgent())
      expect(chatOpen()).toBe(true)
    })

    it('a page loaded without drill= opens the chat stored open, as it always has', async () => {
      loadOn('/slos/slo-1')
      localStorage.setItem('agenttel_chat_open', 'true')
      const seen: boolean[] = []
      renderWithChat('/slos/slo-1', { seen })
      expect(seen[0]).toBe(true)
      expect(chatOpen()).toBe(true)
      await waitFor(() => expect(question()).toHaveFocus())
      expect(localStorage.getItem('agenttel_chat_open')).toBe('true')
    })
  })

  describe('with Back landing after the chat’s 200 ms, as on a slow machine', () => {
    // In a browser Back lands a moment after it's asked for, and the router draws the page in a transition after that
    const LANDS_IN = 300
    const landed = () => moment(LANDS_IN + 50)

    it.each([
      ['the sidebar’s Ask Agent', 'docked beside the page', 1440],
      ['Ctrl+Shift+C', 'docked beside the page', 1440],
      // With focus in the sheet, which holds it: the chat's focus would go back into the sheet while it's still there
      ['the command palette’s Open Chat', 'docked beside the page', 1440],
      ['the command palette’s Open Chat', 'a sheet', 900],
      ['Ctrl+Shift+C', 'a sheet', 900],
    ])('%s closes the panel %s at once, and focus goes straight to the question box', async (opener, _, width) => {
      viewport = width
      const user = userEvent.setup()
      renderWithChat('/slos/slo-1', { landsIn: LANDS_IN })
      pickWithKeys(4)
      await waitFor(() => expect(drillHeading()).toHaveFocus())
      moves = []
      await openers[opener]!(user)
      // Gone in the render the chat opens in, focus in its box; the URL follows when Back lands
      expect(drillPanel()).toBeNull()
      expect(chatOpen()).toBe(true)
      expect(question()).toHaveFocus()
      expect(moves).toEqual(straightToTheBox(opener))
      expect(search().get('drill')).toBe('errors')
      await landed()
      expect(search().get('drill')).toBeNull()
      expect(path()).toBe('/slos/slo-1')
      expect(question()).toHaveFocus()
      expect(moves).toEqual(straightToTheBox(opener))
      await act(async () => goBack())
      await landed()
      expect(path()).toBe('/slos')
    })

    it.each([
      ['Esc, then Ctrl+Shift+C', async (user: ReturnType<typeof userEvent.setup>) => {
        await user.keyboard('{Escape}')
        await openers['Ctrl+Shift+C']!(user)
      }],
      ['Ctrl+Shift+C, then Esc', async (user: ReturnType<typeof userEvent.setup>) => {
        await openers['Ctrl+Shift+C']!(user)
        await user.keyboard('{Escape}')
      }],
      ['Close, then the sidebar’s Ask Agent', async (user: ReturnType<typeof userEvent.setup>) => {
        await user.click(within(drillPanel() as HTMLElement).getByRole('button', { name: 'Close' }))
        await user.click(askAgent())
      }],
    ])('%s before Back lands go back the panel’s one entry, not two', async (_, steps) => {
      const user = userEvent.setup()
      renderWithChat('/slos/slo-1', { landsIn: LANDS_IN })
      pickWithKeys(4)
      await waitFor(() => expect(drillHeading()).toHaveFocus())
      await steps(user)
      // Gone before Back has landed
      expect(drillPanel()).toBeNull()
      await landed()
      expect(drillPanel()).toBeNull()
      expect(search().get('drill')).toBeNull()
      expect(path()).toBe('/slos/slo-1')
      expect(chatOpen()).toBe(true)
      await act(async () => goBack())
      await landed()
      expect(path()).toBe('/slos')
    })

    describe('and a move or a zoom on its way as the panel closes', () => {
      // The router draws Later's move, or Zoom page to this, in a transition too: a key or a click the window takes
      // before then closes the panel on the page the router has drawn, the move still to come. In one act, React draws
      // nothing in between
      const key = (init: KeyboardEventInit) => fireEvent.keyDown(document.activeElement ?? document.body, init)
      const ctrlShiftC = () => key({ key: 'C', code: 'KeyC', ctrlKey: true, shiftKey: true })
      const esc = () => key({ key: 'Escape', code: 'Escape' })
      const paletteInput = () => screen.getByPlaceholderText('Search pages, agents, services and SLOs…')
      const chatOpeners: Record<string, { ready?: (user: ReturnType<typeof userEvent.setup>) => Promise<void>; now: () => void }> = {
        'the sidebar’s Ask Agent': {
          now: () => {
            askAgent().focus()
            askAgent().click()
          },
        },
        'the command palette’s Open Chat': {
          ready: async user => {
            await user.keyboard('{Control>}k{/Control}')
            fireEvent.change(paletteInput(), { target: { value: 'Open Chat' } })
          },
          now: () => fireEvent.keyDown(paletteInput(), { key: 'Enter', code: 'Enter' }),
        },
        'Ctrl+Shift+C': { now: ctrlShiftC },
      }
      /** The panel on 15:00, and its Later, Close and Zoom page to this. */
      async function openPanel() {
        pickWithKeys(4)
        await waitFor(() => expect(drillHeading()).toHaveFocus())
        const panel = within(drillPanel() as HTMLElement)
        return {
          later: panel.getByRole('button', { name: 'Later' }),
          close: panel.getByRole('button', { name: 'Close' }),
          zoom: panel.getByRole('button', { name: 'Zoom page to this' }),
        }
      }

      it.each([
        ['the sidebar’s Ask Agent', 'docked beside the page', 1440],
        ['the command palette’s Open Chat', 'docked beside the page', 1440],
        ['Ctrl+Shift+C', 'docked beside the page', 1440],
        ['the command palette’s Open Chat', 'a sheet', 900],
        ['Ctrl+Shift+C', 'a sheet', 900],
      ])('Later, then %s: the panel %s goes for good, as the move is drawn and as Back lands, and the chat keeps focus', async (opener, _, width) => {
        viewport = width
        const user = userEvent.setup()
        renderWithChat('/slos/slo-1', { landsIn: LANDS_IN })
        const { later } = await openPanel()
        const { ready, now } = chatOpeners[opener]!
        await ready?.(user)
        moves = []
        act(() => {
          later.click()
          now()
        })
        // The move is drawn, the panel isn't
        expect(Date.parse(search().get('dfrom') as string)).toBe(local(15, 15))
        expect(drillPanel()).toBeNull()
        expect(chatOpen()).toBe(true)
        expect(moves).toEqual(straightToTheBox(opener))
        await landed()
        expect(drillPanel()).toBeNull()
        expect(search().get('drill')).toBeNull()
        expect(path()).toBe('/slos/slo-1')
        expect(chatOpen()).toBe(true)
        expect(localStorage.getItem('agenttel_chat_open')).toBe('true')
        expect(question()).toHaveFocus()
        expect(moves).toEqual(straightToTheBox(opener))
        await act(async () => goBack())
        await landed()
        expect(path()).toBe('/slos')
      })

      it.each([
        ['Close', 'docked beside the page', 1440],
        ['Esc', 'docked beside the page', 1440],
        ['Close', 'a sheet', 900],
        ['Esc', 'a sheet', 900],
      ])('Later, then its own %s: the panel %s goes for good, and focus goes back to the chart', async (how, _, width) => {
        viewport = width
        renderWithChat('/slos/slo-1', { landsIn: LANDS_IN })
        const { later, close } = await openPanel()
        act(() => {
          later.click()
          if (how === 'Close') close.click()
          else esc()
        })
        expect(drillPanel()).toBeNull()
        await landed()
        expect(drillPanel()).toBeNull()
        expect(search().get('drill')).toBeNull()
        expect(path()).toBe('/slos/slo-1')
        expect(errorsChart()).toHaveFocus()
        await act(async () => goBack())
        await landed()
        expect(path()).toBe('/slos')
      })

      it.each([
        ['Ctrl+Shift+C', 'docked beside the page', 1440],
        ['Ctrl+Shift+C', 'a sheet', 900],
        ['Close', 'docked beside the page', 1440],
      ])('Later, then %s, then Esc before Back lands: the panel %s goes back its one entry, not two', async (how, _, width) => {
        viewport = width
        renderWithChat('/slos/slo-1', { landsIn: LANDS_IN })
        const { later, close } = await openPanel()
        act(() => {
          later.click()
          if (how === 'Close') close.click()
          else ctrlShiftC()
        })
        act(() => esc())
        await landed()
        expect(drillPanel()).toBeNull()
        expect(search().get('drill')).toBeNull()
        expect(path()).toBe('/slos/slo-1')
        await act(async () => goBack())
        await landed()
        expect(path()).toBe('/slos')
      })

      it.each([['Ctrl+Shift+C'], ['Esc']])(
        'Zoom page to this, then %s: the page zooms, the panel goes with no entry gone back, focus lands once the chart is in, and Back opens the panel again',
        async how => {
          vi.useFakeTimers({ now: AS_OF, toFake: ['Date'] })
          renderWithChat('/slos/slo-1', { landsIn: LANDS_IN })
          const { zoom } = await openPanel()
          // The new range's series is still on its way once the zoom is drawn: the Errors card holds its placeholder
          seriesWire.held = utc(local(15))
          moves = []
          act(() => {
            zoom.click()
            if (how === 'Esc') esc()
            else ctrlShiftC()
          })
          expect(drillPanel()).toBeNull()
          await landed()
          expect(drillPanel()).toBeNull()
          expect(search().get('from')).toBe(utc(local(15)))
          expect(search().get('to')).toBe(utc(local(15, 15)))
          expect(search().get('drill')).toBeNull()
          expect(chatOpen()).toBe(how === 'Ctrl+Shift+C')
          act(() => letSeriesIn())
          // Esc puts focus on the chart, once it's drawn on the new range, as Zoom page to this does; the chat keeps it
          expect(how === 'Esc' ? errorsChart() : question()).toHaveFocus()
          if (how === 'Ctrl+Shift+C') expect(moves).toEqual(straightToTheBox(how))
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos/slo-1')
          expect(drillPanel()).not.toBeNull()
          expect(search().get('from')).toBeNull()
        },
      )
    })
  })
})
