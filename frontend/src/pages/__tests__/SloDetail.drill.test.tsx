import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Suspense, lazy, useEffect, useRef, useSyncExternalStore, type CSSProperties, type ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation, useNavigate, useNavigationType, type InitialEntry } from 'react-router-dom'
import { api, type SloAgentInsights, type SloBudgetInfo, type SloInfo, type SloSeries } from '@/api/client'
import { WriteAccessProvider } from '@/ui'
import { ok, stubApi, type ApiStub } from '@/test/apiStub'
import { breakdown, newestErrors, requestPage, serveDrill } from '@/test/drillFixtures'
import { SlowBackRouter, land, landed, nothingToLand } from '@/test/slowBackRouter'
import { modelFocusVisible } from '@/test/focusVisible'
import { RING_ATTRIBUTE } from '@/lib/focus'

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
  settle_seconds: 300,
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

const emptySeries: SloSeries = {
  ...series,
  buckets: series.buckets.map(b => ({ ...b, total: 0, errors: 0, bad: 0, sli: null, burn_rate: null, p99_ms: null })),
}

let budget: { data: SloBudgetInfo; isLoading: boolean; isError: boolean; refetch: () => void }
// A test can hold back the SLO's own read, as on the wire: the page shows its loading state until the test lets it in
// Or hold back one SLO's read alone, by its id: another SLO's page, never read in this page yet
const budgetWire = { held: false, heldId: null as string | null, reads: 0, listeners: new Set<() => void>() }
function letBudgetIn() {
  budgetWire.held = false
  budgetWire.heldId = null
  budgetWire.reads++
  for (const listener of budgetWire.listeners) listener()
}
const seriesAsked = vi.fn()
const seriesRefetch = vi.fn()
// A test can hold back the series of a range, by its from, as a read still on the wire: the chart's card shows its
// placeholder until the test lets it in. Or have the series come in again, the same figures: the page draws again.
// Or have every read fail
// Or, real, have the page read its series through the app's own query, from api.getSloSeries, with its 30 s refetch
const seriesWire = { held: null as string | null, failing: false, empty: false, real: false, reads: 0, listeners: new Set<() => void>() }
function seriesRead(held: string | null) {
  seriesWire.held = held
  seriesWire.reads++
  for (const listener of seriesWire.listeners) listener()
}
const letSeriesIn = () => seriesRead(null)
const seriesAgain = () => seriesRead(seriesWire.held)
// The budget's history, Error budget left's read: a test can have it fail, or hold it on the wire, as for the series
const burnDownRefetch = vi.fn()
const burnDownWire = { held: false, failing: false, reads: 0, listeners: new Set<() => void>() }
function burnDownRead() {
  burnDownWire.reads++
  for (const listener of burnDownWire.listeners) listener()
}
let drillApi: ApiStub

// For what no test looks at: these hooks run at each draw, and Vitest keeps every vi.fn() to the end of the file
const { noop } = vi.hoisted(() => ({ noop: () => {} }))

vi.mock('@/hooks/useSlos', async importOriginal => {
  const actual = await importOriginal<typeof import('@/hooks/useSlos')>()
  return {
  useSloBudget: (id: string) => {
    useSyncExternalStore(
      listener => {
        budgetWire.listeners.add(listener)
        return () => budgetWire.listeners.delete(listener)
      },
      () => budgetWire.reads,
    )
    return budgetWire.held || budgetWire.heldId === id ? { data: undefined, isLoading: true, isError: false, refetch: noop } : budget
  },
  useSloStatusHistory: () => ({ data: undefined, isLoading: true, isError: false, refetch: noop }),
  useSloStatusHistoryInRange: () => ({ data: undefined, isLoading: true, isError: false, refetch: noop }),
  useSloSeries: (id: string, range: { from: string; to: string }, options?: { frozen?: boolean }) => {
    seriesAsked(options)
    // The app's own query, its SLO's id left out (so it reads nothing) unless the test asks for the real read
    const real = actual.useSloSeries(seriesWire.real ? id : '', range, options)
    useSyncExternalStore(
      listener => {
        seriesWire.listeners.add(listener)
        return () => seriesWire.listeners.delete(listener)
      },
      () => seriesWire.reads,
    )
    if (seriesWire.real) return real
    const { held } = seriesWire
    if (seriesWire.failing) return { data: undefined, isLoading: false, error: new Error('Server error'), refetch: seriesRefetch, dataUpdatedAt: 0 }
    if (held != null && held === range.from) return { data: undefined, isLoading: true, error: null, refetch: seriesRefetch, dataUpdatedAt: 0 }
    // A range with no data at all: every bucket with no requests, so no figures
    if (seriesWire.empty) return { data: emptySeries, isLoading: false, error: null, refetch: seriesRefetch, dataUpdatedAt: AS_OF }
    return { data: series, isLoading: false, error: null, refetch: seriesRefetch, dataUpdatedAt: AS_OF }
  },
  useSloBudgetHistory: () => {
    useSyncExternalStore(
      listener => {
        burnDownWire.listeners.add(listener)
        return () => burnDownWire.listeners.delete(listener)
      },
      () => burnDownWire.reads,
    )
    if (burnDownWire.failing) return { data: undefined, isLoading: false, error: new Error('Server error'), refetch: burnDownRefetch }
    if (burnDownWire.held) return { data: undefined, isLoading: true, error: null, refetch: burnDownRefetch }
    return {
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
      refetch: burnDownRefetch,
    }
  },
  }
})
vi.mock('@/hooks/useSloAgent', () => ({
  useEditSloTarget: () => ({ mutate: noop, isPending: false }),
  useSloCorrectionWindows: () => ({ data: [] }),
  useCreateCorrectionWindow: () => ({ mutate: noop, isPending: false, error: null, reset: noop }),
  useRemoveCorrectionWindow: () => ({ mutate: noop, isPending: false }),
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
// plot is 40 to 520 px across and 12 to 160 px down, so the bands find their place. It notes every option a chart
// is handed, which ECharts would draw again, putting its tooltip away
const { handed } = vi.hoisted(() => ({ handed: [] as unknown[] }))
vi.mock('echarts-for-react/lib/core', () => {
  function EChartsStandIn({ option, style, onChartReady }: { option: unknown; style: CSSProperties; onChartReady?: (chart: unknown) => void }) {
    const latest = useRef(option)
    latest.current = option
    useEffect(() => {
      handed.push(option)
    }, [option])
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
vi.mock('@/auth/useAuth', () => ({ useAuth: () => ({ logout: noop }) }))

import { SloDetail } from '../SloDetail'
import { ChatPanelProvider, useChatPanel } from '@/contexts/ChatPanelContext'
import { OPENED, useDrillLink } from '@/hooks/useDrillLink'
import { DRILL_PAGES } from '@/routes'
import { useTimeRange } from '@/contexts/TimeRangeContext'
import { CommandPaletteProvider } from '@/contexts/CommandPaletteContext'
import { ChatPanelWrapper } from '@/components/ChatPanelWrapper'
import { CommandPalette } from '@/components/CommandPalette'
import { Sidebar } from '@/components/layout/Sidebar'
import { DockProvider } from '@/components/layout/DockContext'
import { SidebarProvider } from '@/components/layout/SidebarContext'
import { TimeControl } from '@/ui/TimeControl'
import { Toasts } from '@/ui/Toasts'
import { toast } from 'sonner'

// The window: wide enough to dock the panel, or not; a mouse, or a touch screen
let viewport = 1440
let coarse = false
const realMatchMedia = window.matchMedia

// The browser's Back and Forward, and a link followed in the app
let goBack = () => {}
let goForward = () => {}
let goTo = (_: string) => {}
let goBy = (_: number) => {}
function Where() {
  const { pathname, search } = useLocation()
  const navigate = useNavigate()
  goBack = () => navigate(-1)
  goForward = () => navigate(1)
  goTo = to => navigate(to)
  goBy = n => navigate(n)
  return <span data-testid="search" data-path={pathname} data-action={useNavigationType()}>{search}</span>
}
const search = () => new URLSearchParams(screen.getByTestId('search').textContent ?? '')
const path = () => screen.getByTestId('search').getAttribute('data-path')
/** How the router came to the location it has drawn: PUSH, REPLACE (in place), or POP (Back, Forward). */
const action = () => screen.getByTestId('search').getAttribute('data-action')

// Hundreds of tests draw a page here, so nothing may keep a finished one: each would slow the tests after it down.
// A query's cache would, for the five minutes of its timer
const newClient = () =>
  new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: Infinity }, mutations: { gcTime: Infinity } } })

function renderPage(url = '/slos/slo-1') {
  const client = newClient()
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
  // sonner's stylesheet, which nothing here reads: jsdom keeps every element it checks against its :nth-child rules
  for (const style of document.querySelectorAll('style')) if (style.textContent?.includes('[data-sonner-toaster]')) style.remove()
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
  seriesWire.empty = false
  seriesWire.real = false
  burnDownWire.held = false
  burnDownWire.failing = false
  burnDownRefetch.mockReset()
  budgetWire.held = false
  budgetWire.heldId = null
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

  it('draws a range being picked with Shift and the arrows on every chart that shares the time axis, its label on the picked one', () => {
    renderPage()
    const chart = errorsChart()
    act(() => chart.focus())
    press(chart, 'ArrowLeft')
    press(chart, 'ArrowLeft', true)
    press(chart, 'ArrowLeft', true)
    // 15:15 to 16:00, not picked yet: the same band on SLI, Burn rate and Errors, never on Error budget left
    const bands = [/^SLI of /, /^Burn rate of /, /^Errors of /].map(name => band(figure(name)))
    for (const b of bands) {
      expect(b?.style.left).toBe(xAt(local(15, 15)))
      expect(b?.style.width).toBe(bands[2]?.style.width)
    }
    expect(band(figure(/^Error budget left of /))).toBeNull()
    expect(figure(/^Errors of /).querySelector('[data-band="label"]')).not.toBeNull()
    expect(figure(/^SLI of /).querySelector('[data-band="label"]')).toBeNull()
    expect(screen.queryByRole('complementary')).not.toBeInTheDocument()
    // It grows on every chart as it grows on the picked one
    press(chart, 'ArrowLeft', true)
    expect(bandLeft(figure(/^SLI of /))).toBe(xAt(local(15)))
    // Esc drops it, from every chart
    press(chart, 'Escape')
    expect(document.querySelectorAll('[data-band]')).toHaveLength(0)
    // Picked with Enter, the panel's band takes its place on each
    press(chart, 'ArrowLeft', true)
    press(chart, 'Enter')
    for (const name of [/^SLI of /, /^Burn rate of /, /^Errors of /]) {
      expect(bandLeft(figure(name)), String(name)).toBe(xAt(local(14, 45)))
    }
  })

  it('a range being picked draws only the bands again: no chart is handed a new option, which would put its tooltip away', () => {
    renderPage()
    const chart = errorsChart()
    act(() => chart.focus())
    handed.length = 0
    press(chart, 'ArrowLeft', true)
    press(chart, 'ArrowLeft', true)
    expect(bandLeft(figure(/^SLI of /))).toBe(xAt(local(15, 30)))
    expect(bandLeft(figure(/^Burn rate of /))).toBe(xAt(local(15, 30)))
    press(chart, 'Escape')
    expect(document.querySelectorAll('[data-band]')).toHaveLength(0)
    // Not the page drawn again with its charts: the tooltip under the pointer (a press let go with Esc) stays
    expect(handed).toHaveLength(0)
  })

  it('a range being picked shows over the open panel’s band on the other charts too, which get the panel’s back when it’s dropped', () => {
    renderPage()
    const chart = pickWithKeys(4)
    const width = (name: RegExp) => parseFloat(band(figure(name))?.style.width ?? '')
    const one = width(/^SLI of /)
    expect(bandLeft(figure(/^SLI of /))).toBe(xAt(local(15)))
    // From the panel's bucket, 15:00, on to 15:45: three buckets on every chart
    act(() => chart.focus())
    press(chart, 'ArrowRight', true)
    press(chart, 'ArrowRight', true)
    for (const name of [/^SLI of /, /^Burn rate of /]) {
      expect(bandLeft(figure(name)), String(name)).toBe(xAt(local(15)))
      expect(width(name), String(name)).toBe(width(/^Errors of /))
      expect(width(name), String(name)).toBeGreaterThan(2.5 * one)
    }
    // Esc drops the range and leaves the panel open: each chart has the panel's bucket again
    press(chart, 'Escape')
    expect(screen.getByRole('complementary')).toBeInTheDocument()
    for (const name of [/^SLI of /, /^Burn rate of /, /^Errors of /]) {
      expect(bandLeft(figure(name)), String(name)).toBe(xAt(local(15)))
      expect(width(name), String(name)).toBe(one)
    }
  })

  // The last bucket, 16:00, was filling up as the figures were read (their as_of, 16:02): in progress, as the panel says
  // it is, by the same clock, whatever the browser's (here 30 Nov, far past it; an earlier version read it closed by
  // that)
  it('the chart’s live region reads the bucket and its errors, counted as the panel counts them', () => {
    renderPage()
    const chart = errorsChart()
    act(() => chart.focus())
    expect(chart.querySelector('[aria-live]')).toHaveTextContent('12 Nov 16:00 – 16:15 · in progress, 1 error')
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
    const panel = screen.getByRole('complementary', { name: 'Errors, 12\u00a0Nov\u00a016:00 – 16:15 ·\u00a0in\u00a0progress' })
    expect(within(panel).getByRole('heading', { level: 2 })).toHaveTextContent('12 Nov 16:00 – 16:15 · in progress')
    // "· in progress" moves to a new line whole, as "· 45 min" does: only the space before the dot and the en dash's break
    expect(within(panel).getByRole('heading', { level: 2 }).textContent).toBe('12\u00a0Nov\u00a016:00 – 16:15 ·\u00a0in\u00a0progress')
    expect(within(panel).getByRole('button', { name: 'Later' })).toHaveAttribute('aria-disabled', 'true')
    expect(Date.parse(search().get('dto') as string)).toBe(local(16, 15))
  })

  // The bucket still filling up is never hatched, and draws no value: no point on any chart, never a
  // full budget. The tooltip reads it as it reads any bucket with no data, and the panel on it says so in its usual
  // words, under "· in progress", with no "so far". An earlier version hatched it
  it('the last bucket still filling up with no requests: no hatch and no point on any chart, the tooltip’s no-data reading, and its panel’s no-requests line in progress', async () => {
    vi.useFakeTimers({ now: AS_OF, toFake: ['Date'] })
    const last = series.buckets[series.buckets.length - 1] as (typeof series.buckets)[number]
    const was = { ...last }
    Object.assign(last, { total: 0, errors: 0, bad: 0, sli: null, burn_rate: null, p99_ms: null })
    const none = { total: 0, errors: 0, bad: 0, sli: null, burn_rate: null, p99_ms: null }
    serveDrill(drillApi, {
      [local(16)]: {
        breakdown: breakdown({
          slo_id: 'slo-1',
          from: new Date(local(16)).toISOString(),
          to: new Date(local(16, 15)).toISOString(),
          as_of: new Date(AS_OF).toISOString(),
          in_progress: true,
          figures: none,
          by_time: { bar_seconds: 60, anchored: 'epoch', bars: [] },
          slo_updated_at: '2026-11-02T09:14:00Z',
        }),
      },
    })
    try {
      handed.length = 0
      renderPage()
      type Option = { series: { name?: string; id?: string; data?: unknown[]; markArea?: { data: { xAxis: number }[][] } }[]; tooltip: { formatter: (params: unknown[]) => string } }
      const latest = (name: string) => [...handed].reverse().find(o => (o as Option).series?.[0]?.name === name) as Option
      for (const name of ['SLI', 'Burn rate', 'Errors']) {
        const option = latest(name)
        const hatched = (option.series[0]?.markArea?.data ?? []).map(([a, b]) => [a?.xAxis, b?.xAxis] as [number, number])
        // Nothing hatched in it, from its start to the chart's as_of
        expect(hatched.filter(([, b]) => b > local(16))).toEqual([])
        // No value drawn in it on any series: no point, no dot, no dashed part
        const drawn = option.series.flatMap(sr => (sr.data ?? []).map(p => (Array.isArray(p) ? p : (p as { value: unknown[] }).value)))
        expect(drawn.filter(p => (p[0] as number) >= local(16) && p[1] != null)).toEqual([])
      }
      // The tooltip on it: the no-data reading, as for any bucket with none
      const tip = latest('Errors').tooltip.formatter([{ seriesId: 'gaps', seriesName: undefined, value: [local(16), null], axisValue: local(16) }])
      expect(tip).toContain('12 Nov 16:00 · No data')
      expect(tip).not.toMatch(/in progress|so far/)
      // Its panel: no figures, so no SLI and no budget; the usual line, under "· in progress"
      pickWithKeys(0)
      const panel = screen.getByRole('complementary', { name: 'Errors, 12\u00a0Nov\u00a016:00 – 16:15 ·\u00a0in\u00a0progress' })
      expect(await within(panel).findByText('No requests in this bucket.')).toBeInTheDocument()
      expect(panel.querySelector('dl')).toBeNull()
      expect(within(panel).queryByText(/so\u00a0far|so far/)).toBeNull()
    } finally {
      Object.assign(last, was)
    }
  })

  // Which bucket is still filling up is decided by when the figures were read, the series' as_of, as the panel decides
  // its "in progress", not by the clock as the page draws again: with the panel open its figures are held, and the clock
  // goes on past the bucket's end. Figures read after it closed hatch it, as any closed bucket with no data
  describe('the last bucket with no requests, by when its figures were read', () => {
    type Option = { series: { name?: string; markArea?: { data: { xAxis: number }[][] } }[] }
    const latest = (name: string) => [...handed].reverse().find(o => (o as Option).series?.[0]?.name === name) as Option
    const hatchedFrom16 = (name: string) =>
      (latest(name).series[0]?.markArea?.data ?? []).map(([a, b]) => [a?.xAxis, b?.xAxis] as [number, number]).filter(([, b]) => b > local(16))
    const none = { total: 0, errors: 0, bad: 0, sli: null, burn_rate: null, p99_ms: null }
    /** The series with its last bucket, 16:00, empty, read at `asOf`, for the test's length. */
    async function withLastEmpty(asOf: number, test: () => Promise<void>) {
      const last = series.buckets[series.buckets.length - 1] as (typeof series.buckets)[number]
      const was = { ...last }
      const wasAsOf = series.as_of
      Object.assign(last, none)
      series.as_of = new Date(asOf).toISOString()
      try {
        await test()
      } finally {
        Object.assign(last, was)
        series.as_of = wasAsOf
      }
    }

    it('read while it filled up, the panel open on it, the clock past its end, the page drawn again: still not hatched on any chart, and the panel still in progress', async () => {
      vi.useFakeTimers({ now: AS_OF, toFake: ['Date'] })
      serveDrill(drillApi, {
        [local(16)]: {
          breakdown: breakdown({
            slo_id: 'slo-1',
            from: new Date(local(16)).toISOString(),
            to: new Date(local(16, 15)).toISOString(),
            as_of: new Date(AS_OF).toISOString(),
            in_progress: true,
            figures: none,
            by_time: { bar_seconds: 60, anchored: 'epoch', bars: [] },
            slo_updated_at: '2026-11-02T09:14:00Z',
          }),
        },
      })
      await withLastEmpty(AS_OF, async () => {
        handed.length = 0
        renderPage()
        pickWithKeys(0)
        const name = 'Errors, 12\u00a0Nov\u00a016:00 – 16:15 ·\u00a0in\u00a0progress'
        const panel = screen.getByRole('complementary', { name })
        expect(await within(panel).findByText('No requests in this bucket.')).toBeInTheDocument()
        // The clock passes the bucket's end; the figures are held while the panel is open. The budget's read coming in
        // draws the page again
        vi.setSystemTime(local(16, 16))
        handed.length = 0
        act(() => letBudgetIn())
        expect(handed.length).toBeGreaterThan(0)
        for (const chart of ['SLI', 'Burn rate', 'Errors']) expect(hatchedFrom16(chart)).toEqual([])
        expect(screen.getByRole('complementary', { name })).toBeInTheDocument()
      })
    })

    // The page passes the series' as_of as each chart's now, so the dashed last segment, the chart's
    // live region, the hatch and the panel all judge "still filling" by that one clock, the browser's ahead of it or
    // behind it. An earlier version judged the dashed segment and the live region by the browser's clock
    describe('one clock, the series’ as_of, the browser’s ahead of it or behind it', () => {
      type Drawn = { series: { name?: string; id?: string; data?: unknown[]; markArea?: { data: { xAxis: number }[][] } }[]; tooltip: { formatter: (params: unknown[]) => string } }
      const drawn = (name: string) => [...handed].reverse().find(o => (o as Drawn).series?.[0]?.name === name) as Drawn
      const dashed = (name: string) => drawn(name).series.some(s => s.id === 's0:partial')
      const tipOn16 = (name: string, v: number | null) =>
        drawn(name).tooltip.formatter([{ seriesId: v == null ? 'gaps' : 's0', seriesName: name, value: [local(16), v], axisValue: local(16), color: '#000' }])
      const live = () => errorsChart().querySelector('[aria-live]')
      const clocks = [
        ['ahead of it', 2 * 3_600_000],
        ['behind it', -2 * 3_600_000],
      ] as const

      it.each(clocks)('read while 16:00 filled up, its requests in, the browser’s clock %s: dashed, in progress in the tooltip, the live region and the panel', async (_, off) => {
        vi.useFakeTimers({ now: AS_OF + off, toFake: ['Date'] })
        handed.length = 0
        renderPage()
        for (const chart of ['SLI', 'Burn rate', 'Errors']) {
          expect(dashed(chart)).toBe(true)
          expect(tipOn16(chart, 1)).toContain('in progress')
          expect(hatchedFrom16(chart)).toEqual([])
        }
        act(() => errorsChart().focus())
        expect(live()).toHaveTextContent('12 Nov 16:00 – 16:15 · in progress, 1 error')
        press(errorsChart(), 'Enter')
        expect(screen.getByRole('complementary', { name: 'Errors, 12\u00a0Nov\u00a016:00 – 16:15 ·\u00a0in\u00a0progress' })).toBeInTheDocument()
      })

      it.each(clocks)('read while 16:00 filled up, none of its requests in, the browser’s clock %s: not hatched, in progress in the live region and the panel', async (_, off) => {
        vi.useFakeTimers({ now: AS_OF + off, toFake: ['Date'] })
        serveDrill(drillApi, {
          [local(16)]: {
            breakdown: breakdown({
              slo_id: 'slo-1',
              from: new Date(local(16)).toISOString(),
              to: new Date(local(16, 15)).toISOString(),
              as_of: new Date(AS_OF).toISOString(),
              in_progress: true,
              figures: none,
              by_time: { bar_seconds: 60, anchored: 'epoch', bars: [] },
              slo_updated_at: '2026-11-02T09:14:00Z',
            }),
          },
        })
        await withLastEmpty(AS_OF, async () => {
          handed.length = 0
          renderPage()
          for (const chart of ['SLI', 'Burn rate', 'Errors']) {
            expect(hatchedFrom16(chart)).toEqual([])
            // 15:45 had closed as of then: drawn solid
            expect(dashed(chart)).toBe(false)
          }
          act(() => errorsChart().focus())
          expect(live()).toHaveTextContent('12 Nov 16:00 – 16:15 · in progress, No data')
          press(errorsChart(), 'Enter')
          const panel = screen.getByRole('complementary', { name: 'Errors, 12\u00a0Nov\u00a016:00 – 16:15 ·\u00a0in\u00a0progress' })
          expect(await within(panel).findByText('No requests in this bucket.')).toBeInTheDocument()
        })
      })

      it.each(clocks)('read after 16:00 closed, at 16:30, the range cut at 16:02, the browser’s clock %s: solid, hatched where it has no data, never in progress', async (_, off) => {
        vi.useFakeTimers({ now: local(16, 30) + off, toFake: ['Date'] })
        await withLastEmpty(local(16, 30), async () => {
          handed.length = 0
          renderPage()
          for (const chart of ['SLI', 'Burn rate', 'Errors']) {
            expect(hatchedFrom16(chart)).toEqual([[local(16), AS_OF]])
            expect(dashed(chart)).toBe(false)
            expect(tipOn16(chart, null)).not.toContain('in progress')
          }
          act(() => errorsChart().focus())
          expect(live()).toHaveTextContent('No data')
          expect(live()).not.toHaveTextContent('in progress')
          press(errorsChart(), 'Enter')
          expect(screen.getByRole('complementary', { name: /^Errors, 12\u00a0Nov\u00a016:00/ }).getAttribute('aria-label')).not.toMatch(/progress/)
        })
      })
    })

    // The platform's settle rule, SETTLE from the series (settle_seconds). A closed bucket within 5 minutes of as_of is
    // settling: with no requests it isn't hatched, and draws no value, as the bucket still filling up doesn't; it reads
    // as closed, never "in progress". The boundary is platform/drill.py's: as_of - its end < SETTLE is settling. An
    // earlier version hatched it from the moment it closed (read at 16:16, it hatched 16:00 on every chart)
    it.each([
      ['1 minute', local(16, 16), false],
      ['4:59', local(16, 19) + 59_000, false],
      ['5:00', local(16, 20), true],
      ['5:01', local(16, 20) + 1000, true],
    ] as const)('read %s after it closed (the range cut where it was): hatched on every chart only once it has settled, and never in progress', async (_, asOf, settled) => {
      vi.useFakeTimers({ now: asOf, toFake: ['Date'] })
      await withLastEmpty(asOf, async () => {
        handed.length = 0
        renderPage()
        for (const chart of ['SLI', 'Burn rate', 'Errors']) {
          expect(hatchedFrom16(chart)).toEqual(settled ? [[local(16), AS_OF]] : [])
          // No value drawn in it, settling or settled: no point, no dot, no dashed part
          const option = latest(chart) as unknown as { series: { data?: unknown[] }[] }
          const drawn = option.series.flatMap(sr => (sr.data ?? []).map(p => (Array.isArray(p) ? p : (p as { value: unknown[] }).value)))
          expect(drawn.filter(p => (p[0] as number) >= local(16) && p[1] != null)).toEqual([])
        }
        // Read as closed, as any closed bucket is: no "in progress" in the live region or on the panel
        act(() => errorsChart().focus())
        expect(errorsChart().querySelector('[aria-live]')).not.toHaveTextContent('in progress')
        press(errorsChart(), 'Enter')
        expect(screen.getByRole('complementary', { name: /^Errors, 12\u00a0Nov\u00a016:00/ }).getAttribute('aria-label')).not.toMatch(/progress/)
      })
    })

    it('read 2 minutes after it closed, its requests in: drawn as any closed bucket, solid and never in progress', async () => {
      vi.useFakeTimers({ now: local(16, 17), toFake: ['Date'] })
      const wasAsOf = series.as_of
      series.as_of = new Date(local(16, 17)).toISOString()
      try {
        handed.length = 0
        renderPage()
        type Drawn = { series: { id?: string }[]; tooltip: { formatter: (params: unknown[]) => string } }
        for (const chart of ['SLI', 'Burn rate', 'Errors']) {
          const option = latest(chart) as unknown as Drawn
          expect(option.series.some(s => s.id === 's0:partial')).toBe(false)
          expect(option.tooltip.formatter([{ seriesId: 's0', seriesName: chart, value: [local(16), 1], axisValue: local(16), color: '#000' }])).not.toContain('in progress')
          expect(hatchedFrom16(chart)).toEqual([])
        }
        act(() => errorsChart().focus())
        expect(errorsChart().querySelector('[aria-live]')).toHaveTextContent('12 Nov 16:00 – 16:15, 1 error')
      } finally {
        series.as_of = wasAsOf
      }
    })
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

  // A whole range with no data stays a figure saying so, nothing on it to pick. A panel a
  // link opened on it sends focus back to that figure as it closes, as the X and Esc send it to a chart, with the ring
  // only after a key's close. The figure is outside the Tab order
  describe('on a range with no data', () => {
    // Behind the sheet, the page is hidden from the accessibility tree while it's open
    const noData = () => screen.getByRole('img', { name: /^Errors of POST \/checkout availability.*: no data in this range$/, hidden: true })
    const dock = () => screen.queryByRole('complementary', { name: /^Errors, / }) ?? screen.queryByRole('dialog', { name: /^Errors, / })

    it.each([
      ['Esc', 'docked beside the page', 1440, true],
      ['Esc', 'a sheet', 900, true],
      ['Enter on Close', 'docked beside the page', 1440, true],
      ['a mouse click on Close', 'docked beside the page', 1440, false],
      ['a mouse click on Close', 'a sheet', 900, false],
    ] as [string, string, number, boolean][])('a link’s panel closed by %s (%s): focus on the figure that says so, the ring as the close came', async (how, _, width, ring) => {
      viewport = width
      seriesWire.empty = true
      const user = userEvent.setup()
      renderPage(drillUrl(local(15), local(15, 15)))
      const panel = await waitFor(() => {
        const found = dock()
        expect(found).not.toBeNull()
        return found as HTMLElement
      })
      expect(noData()).toHaveAttribute('tabindex', '-1')
      expect(screen.queryByRole('application', { name: /^Errors of / })).toBeNull()
      const focus = vi.spyOn(noData(), 'focus')
      const close = within(panel).getByRole('button', { name: 'Close' })
      if (how === 'Esc') await user.keyboard('{Escape}')
      else if (how === 'Enter on Close') {
        act(() => close.focus())
        await user.keyboard('{Enter}')
      } else await user.click(close)
      await waitFor(() => expect(dock()).toBeNull())
      expect(search().get('drill')).toBeNull()
      await waitFor(() => expect(noData()).toHaveFocus())
      expect(focus).toHaveBeenLastCalledWith({ focusVisible: ring })
    })

    it('the figure is outside the Tab order; on the charts nobody picks on it takes focus from a script too, for their card, and is no panel’s', () => {
      seriesWire.empty = true
      renderPage()
      expect(noData()).toHaveAttribute('tabindex', '-1')
      // The other charts on the time axis open no panel, so theirs is no panel's to go back to; but each takes focus
      // from a script, outside the Tab order, as its card hands focus on after Try again
      for (const other of [/^SLI of /, /^Burn rate of /]) {
        const figure = screen.getByRole('img', { name: other, hidden: true })
        expect(figure).toHaveAttribute('tabindex', '-1')
        expect(figure).not.toHaveAttribute('data-empty-range')
        expect(figure).toHaveClass('focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:outline-offset-2', 'focus-visible:outline-accent')
      }
    })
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

  // A new SLO opens on the shortest of the last 1, 6 and 24 hours that holds its history, with no range picked. The
  // drill-down works on that range as on any other: the range holds still under an open
  // panel as the history grows past it, and the drill-down's own moves (Zoom page to this, a link's range) stay
  describe('on a new SLO, opened on the range that holds its history', () => {
    const MINUTE = 60_000
    const newSloBudget = (at: number) => ({
      ...budget,
      data: {
        slo: checkout,
        budget: {
          budget_remaining: 0.97,
          burn_rate: 0.4,
          sli: 0.997,
          status: 'warming_up' as const,
          status_reason: 'warming_up' as const,
          warming_up: true,
          // 50 minutes of history
          warming_up_until: new Date(at - 50 * MINUTE + 24 * 3_600_000).toISOString(),
          covered_from: new Date(at - 50 * MINUTE).toISOString(),
          exhaustion_hours: null,
        },
      },
    })
    const pageRange = () => screen.getByRole('heading', { name: /^Status · / })
    beforeEach(() => {
      vi.useFakeTimers({ now: AS_OF, toFake: ['Date'] })
      budget = newSloBudget(AS_OF)
    })

    it('a panel opens on it, and neither moves while the budget is read again as the history grows past it', () => {
      renderPage()
      expect(pageRange()).toHaveTextContent('Status · Last 1 hour')
      pickWithKeys(4)
      const name = 'Errors, 12 Nov 15:00 – 15:15'
      expect(screen.getByRole('complementary', { name })).toBeInTheDocument()
      const url = screen.getByTestId('search').textContent
      // 20 minutes on, the budget read again: 70 minutes of history, past Last 1 hour
      act(() => {
        vi.setSystemTime(AS_OF + 20 * MINUTE)
        letBudgetIn()
      })
      expect(pageRange()).toHaveTextContent('Status · Last 1 hour')
      expect(screen.getByRole('complementary', { name })).toBeInTheDocument()
      expect(screen.getByTestId('search').textContent).toBe(url)
      expect(search().get('from')).toBeNull()
      expect(seriesAsked).toHaveBeenLastCalledWith({ frozen: true })
    })

    it('Zoom page to this sets the range, and it stays as the budget is read again', async () => {
      const user = userEvent.setup()
      renderPage(drillUrl(local(15), local(15, 15)))
      expect(pageRange()).toHaveTextContent('Status · Last 1 hour')
      await user.click(screen.getByRole('button', { name: 'Zoom page to this' }))
      expect(search().get('from')).toBe(utc(local(15)))
      expect(search().get('to')).toBe(utc(local(15, 15)))
      const zoomed = pageRange().textContent
      expect(zoomed).not.toBe('Status · Last 1 hour')
      act(() => letBudgetIn())
      expect(pageRange()).toHaveTextContent(zoomed as string)
      expect(search().get('from')).toBe(utc(local(15)))
    })

    it('a link to a panel with its range, as Copy link writes it, opens on that range and that panel', () => {
      const link = new URLSearchParams({
        from: utc(local(14)),
        to: utc(AS_OF),
        drill: 'errors',
        dfrom: utc(local(15)),
        dto: utc(local(15, 15)),
      })
      renderPage(`/slos/slo-1?${link}`)
      expect(pageRange()).not.toHaveTextContent('Last 1 hour')
      expect(screen.getByRole('complementary', { name: 'Errors, 12 Nov 15:00 – 15:15' })).toBeInTheDocument()
      act(() => letBudgetIn())
      expect(search().get('from')).toBe(utc(local(14)))
      expect(screen.getByRole('complementary', { name: 'Errors, 12 Nov 15:00 – 15:15' })).toBeInTheDocument()
    })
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

    // The charts hold their figures while the panel is open on them, its band on each: the panel's one read of the chart
    // again failing takes none of them away. Closed, the cards say the read failed, as after any refresh that fails, and
    // focus the close sent to the chart goes to its card's Try again, never to the page
    it('the panel’s read of the chart again failing: the charts, their band and the panel stay; closed, each card says the read failed, focus on the Errors card’s Try again', async () => {
      seriesWire.real = true
      let reads = 0
      const getSeries = vi.spyOn(api, 'getSloSeries').mockImplementation(() => {
        reads++
        return reads === 1 ? Promise.resolve(series) : Promise.reject(new Error('Server error'))
      })
      drillApi.use({
        'GET /api/slos/:id/breakdown': () => ({
          status: 200,
          body: { data: breakdown({ figures: { total: 1803, errors: 44, bad: 44, sli: 0.9756, burn_rate: 4.9, p99_ms: 250 } }), error: null },
        }),
      })
      const user = userEvent.setup()
      renderPage()
      await waitFor(() => expect(errorsChart()).toBeInTheDocument())
      pickWithKeys(4)
      await waitFor(() => expect(getSeries).toHaveBeenCalledTimes(2))
      await act(async () => void (await new Promise(r => setTimeout(r, 50))))
      const panel = screen.getByRole('complementary')
      expect(screen.queryByText(/Couldn't load this chart/)).toBeNull()
      expect(errorsChart()).toBeInTheDocument()
      for (const name of [/^SLI of /, /^Burn rate of /, /^Errors of /]) expect(bandLeft(figure(name)), String(name)).toBe(xAt(local(15)))
      expect(errorsChart().closest('.rounded-token')).toHaveClass('outline')
      act(() => within(panel).getAllByRole('button')[0]!.focus())
      await user.keyboard('{Escape}')
      await waitFor(() => expect(screen.queryByRole('complementary')).toBeNull())
      const errorsCard = screen.getByRole('heading', { name: 'Errors' }).closest('.rounded-token') as HTMLElement
      expect(within(errorsCard).getByText(/Couldn't load this chart\. Server error\./)).toBeInTheDocument()
      expect(screen.getAllByText(/Couldn't load this chart/)).toHaveLength(3)
      expect(within(errorsCard).getByRole('button', { name: 'Try again' })).toHaveFocus()
    })

    // An SLI is rounded once, from its counts, through one helper the panel and the SLO page share, so
    // the two never disagree for the same window. 12,159 bad of 797,314 is 98.4750048%: the API's six places,
    // 0.98475, rounded again read 98.47% in the panel, on the chart's tooltip and over the SLO's window alike
    it('12,159 bad of 797,314 reads 98.48% in the panel’s SLI cell, on the SLI chart’s tooltip for that bucket, and as the SLO’s SLI', async () => {
      const f06 = { total: 797_314, errors: 12_159, bad: 12_159, sli: 0.98475 }
      const at15 = series.buckets[4]!
      const was = { ...at15 }
      Object.assign(at15, f06, { burn_rate: 3.05 })
      budget = {
        ...budget,
        data: { ...budget.data, budget: { budget_remaining: 0.1, burn_rate: 3.05, ...f06, status: 'breached', status_reason: 'budget_spent', exhaustion_hours: null } },
      }
      serveDrill(drillApi, {
        [local(15)]: {
          breakdown: breakdown({
            slo_id: 'slo-1',
            from: new Date(local(15)).toISOString(),
            to: new Date(local(15, 15)).toISOString(),
            as_of: new Date(AS_OF).toISOString(),
            figures: { ...f06, burn_rate: 3.05, p99_ms: 250 },
            slo_updated_at: '2026-11-02T09:14:00Z',
          }),
        },
      })
      try {
        renderPage()
        // The SLO's SLI over its window, and its sentence
        const answer = screen.getByRole('region', { name: 'Answer' })
        expect(within(answer).getByText('98.48%')).toBeInTheDocument()
        expect(within(answer).getByText(/the SLI over the 30-day window is 98\.48%/)).toBeInTheDocument()
        expect(within(answer).queryByText(/98\.47%/)).toBeNull()
        // The SLI chart's tooltip on the 15:00 bucket
        const sliChart = [...handed].reverse().find(o => (o as { series?: { name?: string }[] }).series?.[0]?.name === 'SLI') as {
          tooltip: { formatter: (params: unknown[]) => string }
        }
        const tip = sliChart.tooltip.formatter([{ seriesId: 's0', seriesName: 'SLI', value: [local(15), 0.98475], axisValue: local(15) }])
        expect(tip).toContain('98.48%')
        expect(tip).not.toContain('98.47%')
        // The panel on that bucket
        pickWithKeys(4)
        const panel = screen.getByRole('complementary', { name: 'Errors, 12\u00a0Nov\u00a015:00 – 15:15' })
        const cell = (await within(panel).findByText('SLI')).closest('div') as HTMLElement
        expect(within(cell).getByText('98.48%')).toBeInTheDocument()
      } finally {
        Object.assign(at15, was)
      }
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
  // Chat, Ctrl+Shift+C), told the pages that keep a drill-down as App.tsx tells it, the top bar's range, the drill the
  // URL names held above the pages, and the SLO list as the entry before it, so Back says how far it goes. With `slow`,
  // Back and Forward land when the test says so (`landed`); without it, inside the call. `page` is the SLO page, or
  // the page as App.tsx has it, lazy; `seen` takes whether the chat is open on each render of its context, from the
  // first. `entries` and `index` are the history otherwise, and with `fallback` the pages are under one Suspense, as
  // App.tsx has them, so the router draws a page whose code isn't in yet once it is, the page before it drawn
  // meanwhile. `more` is more of the app beside them (the top bar's time control, the toasts), and with `chatEscape`
  // the chat takes Escape with focus in it (ChatEscape)
  function renderWithChat(
    url: InitialEntry = '/slos/slo-1',
    {
      slow,
      page = <SloDetail />,
      seen,
      entries = ['/slos', url],
      index = entries.length - 1,
      fallback,
      more,
      chatEscape = false,
    }: {
      slow?: boolean
      page?: ReactNode
      seen?: boolean[]
      entries?: InitialEntry[]
      index?: number
      fallback?: ReactNode
      more?: ReactNode
      chatEscape?: boolean
    } = {},
  ) {
    const client = newClient()
    const routes = (
      <Routes>
        <Route path="/slos" element={<Where />} />
        <Route path="/slos/:sloId" element={<>{page}<Where /></>} />
      </Routes>
    )
    return render(
      <QueryClientProvider client={client}>
        <WriteAccessProvider readOnlyDemo={false} role="operator">
          <SlowBackRouter initialEntries={entries} initialIndex={index} slow={slow}>
            <ChatPanelProvider rightEdgePages={DRILL_PAGES}>
              <DrillLink />
              {seen && <ChatSeen seen={seen} />}
              <SidebarProvider>
                <TopBarRange />
                {more}
                <CommandPaletteProvider>
                  <CommandPalette />
                </CommandPaletteProvider>
                <Sidebar showLogout={false} />
                {fallback ? <Suspense fallback={fallback}>{routes}</Suspense> : routes}
                {chatEscape ? (
                  <ChatEscape>
                    <ChatPanelWrapper />
                  </ChatEscape>
                ) : (
                  <ChatPanelWrapper />
                )}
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
  /** The drill the URL names, held above the pages as App.tsx holds it. */
  function DrillLink() {
    useDrillLink(DRILL_PAGES)
    return null
  }
  /**
   * A chat that takes Escape with focus in it, as the chat's own work has it: React's onKeyDown as the key bubbles, which
   * closes the chat and marks the key taken, but not an IME's key (WebKit's says so by its keyCode alone, 229). Here so
   * the drill's own Escape can be seen to leave it be.
   */
  function ChatEscape({ children }: { children: ReactNode }) {
    const { isOpen, close } = useChatPanel()
    return (
      <div
        onKeyDown={e => {
          if (e.key !== 'Escape' || !isOpen || e.defaultPrevented) return
          if (e.nativeEvent.isComposing || e.keyCode === 229) return
          e.preventDefault()
          close()
        }}
      >
        {children}
      </div>
    )
  }
  /** The top bar's time control, as it writes a range: a new entry, with the rest of the URL kept. */
  let setRange = (_from: string, _to: string) => {}
  function TopBarRange() {
    setRange = useTimeRange().setRange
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
    // Nor after: not the sheet handing focus back to the chart once it has gone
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

  // The ring after every key's close, in every engine, and none after a pointer's. The panel's Esc and
  // Close, and the chat closing back to the chart it opened in place of, give the chart focus the same way: where the
  // engine doesn't read focus()'s focusVisible (jsdom's focus() reads none), the ring is takesFocus's attribute, which
  // the chart's ring rules match too
  const chartCloses: Record<string, [(user: ReturnType<typeof userEvent.setup>) => Promise<void>, boolean]> = {
    'the panel’s Esc': [user => user.keyboard('{Escape}'), true],
    'Enter on the panel’s Close': [
      async user => {
        act(() => within(drillPanel() as HTMLElement).getByRole('button', { name: 'Close' }).focus())
        await user.keyboard('{Enter}')
      },
      true,
    ],
    'a click on the panel’s Close': [user => user.click(within(drillPanel() as HTMLElement).getByRole('button', { name: 'Close' })), false],
    'the chat opened from the panel by Ctrl+Shift+C, closed by Esc': [
      async user => {
        await openers['Ctrl+Shift+C']!(user)
        await user.keyboard('{Escape}')
      },
      true,
    ],
    'the chat opened from the panel by Ctrl+Shift+C, closed by a click on its X': [
      async user => {
        await openers['Ctrl+Shift+C']!(user)
        await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
      },
      false,
    ],
  }
  it.each(
    Object.keys(chartCloses).flatMap(how =>
      [
        ['docked beside the page', 1440],
        ['a sheet', 900],
      ].map(([where, width]) => [how, where, width] as [string, string, number]),
    ),
  )('%s, %s, in an engine that reads no focusVisible: focus on the chart, with the ring’s attribute only after a key', async (how, _, width) => {
    viewport = width
    const user = userEvent.setup()
    renderWithChat()
    pickWithKeys(4)
    await waitFor(() => expect(drillHeading()).toHaveFocus())
    const [close, ring] = chartCloses[how]!
    await close(user)
    await waitFor(() => expect(errorsChart()).toHaveFocus())
    expect(drillPanel()).toBeNull()
    expect(chatOpen()).toBe(false)
    expect(errorsChart().hasAttribute(RING_ATTRIBUTE)).toBe(ring)
  })

  // The chat that takes the panel's place, opened from the panel or by a way that isn't a control on the page, closes
  // back to where the panel's Close would have sent focus: the chart, so the person doesn't lose their place. Ask Agent
  // stays its own opener
  const closers: Record<string, (user: ReturnType<typeof userEvent.setup>) => Promise<void>> = {
    'Ctrl+Shift+C': user => user.keyboard('{Control>}{Shift>}C{/Shift}{/Control}'),
    'its Close': user => user.click(screen.getByRole('button', { name: 'Close chat panel' })),
  }
  it.each([
    ['Ctrl+Shift+C', 'Ctrl+Shift+C', 'docked beside the page', 1440],
    ['Ctrl+Shift+C', 'its Close', 'a sheet', 900],
    ['the command palette’s Open Chat', 'its Close', 'docked beside the page', 1440],
    ['the command palette’s Open Chat', 'Ctrl+Shift+C', 'a sheet', 900],
  ])('%s with focus in the panel, then the chat closed by %s, %s: focus goes back to the chart, as the panel’s Close sends it', async (opener, closer, _, width) => {
    viewport = width
    const user = userEvent.setup()
    renderWithChat()
    pickWithKeys(4)
    await waitFor(() => expect(drillHeading()).toHaveFocus())
    await openers[opener]!(user)
    expect(drillPanel()).toBeNull()
    expect(question()).toHaveFocus()
    moves = []
    await closers[closer]!(user)
    expect(chatOpen()).toBe(false)
    expect(errorsChart()).toHaveFocus()
    // Straight there from the chat, with no stop on the sidebar's Ask Agent
    expect(moves.filter(m => m.closest('[inert]') == null && m !== errorsChart())).toEqual([])
    expect(moves.at(-1)).toBe(errorsChart())
  })

  // The ways the chat closes: its X, Esc with focus in it, and Ctrl+Shift+C
  const chatClosers: Record<string, (user: ReturnType<typeof userEvent.setup>) => Promise<void>> = {
    'its X': user => user.click(screen.getByRole('button', { name: 'Close chat panel' })),
    Esc: user => user.keyboard('{Escape}'),
    'Ctrl+Shift+C': user => user.keyboard('{Control>}{Shift>}C{/Shift}{/Control}'),
  }

  // Opened from inside the panel, which goes as the chat opens, or by the palette, its opener isn't there to go back to:
  // the chat takes the panel's own way back, the chart on its bucket, so the reader is where they were
  it.each(
    [
      ['Ctrl+Shift+C', 'docked beside the page', 1440],
      ['the command palette’s Open Chat', 'docked beside the page', 1440],
      ['Ctrl+Shift+C', 'a sheet', 900],
      ['the command palette’s Open Chat', 'a sheet', 900],
    ].flatMap(([opener, where, width]) => Object.keys(chatClosers).map(closer => [opener, where, closer, width] as [string, string, string, number])),
  )('the chat %s opens from inside the panel %s, closed by %s, puts focus back on the chart, as the panel’s Close does', async (opener, _, closer, width) => {
    viewport = width
    const user = userEvent.setup()
    renderWithChat()
    pickWithKeys(4)
    await waitFor(() => expect(drillHeading()).toHaveFocus())
    await openers[opener]!(user)
    expect(drillPanel()).toBeNull()
    expect(question()).toHaveFocus()
    const x = screen.getByRole('button', { name: 'Close chat panel' })
    moves = []
    await chatClosers[closer]!(user)
    expect(chatOpen()).toBe(false)
    expect(errorsChart()).toHaveFocus()
    // Straight there: after the X itself for a click on it, and nowhere else on the way
    expect(moves).toEqual(closer === 'its X' ? [x, errorsChart()] : [errorsChart()])
  })

  it.each(Object.keys(chatClosers))('the chat the sidebar’s Ask Agent opens over the panel, closed by %s, puts focus back on Ask Agent, its own opener', async closer => {
    const user = userEvent.setup()
    renderWithChat()
    pickWithKeys(4)
    await waitFor(() => expect(drillHeading()).toHaveFocus())
    await openers['the sidebar’s Ask Agent']!(user)
    expect(drillPanel()).toBeNull()
    expect(question()).toHaveFocus()
    await chatClosers[closer]!(user)
    expect(chatOpen()).toBe(false)
    expect(askAgent()).toHaveFocus()
  })

  // Safari's click, and Firefox's on macOS, doesn't focus the button: focus is still on the panel's heading as it goes
  it.each(Object.keys(chatClosers))('the chat the sidebar’s Ask Agent opens over the panel with a click that leaves focus in the panel, closed by %s, puts focus back on Ask Agent', async closer => {
    const user = userEvent.setup()
    renderWithChat()
    pickWithKeys(4)
    await waitFor(() => expect(drillHeading()).toHaveFocus())
    fireEvent.click(askAgent())
    expect(drillPanel()).toBeNull()
    expect(question()).toHaveFocus()
    await chatClosers[closer]!(user)
    expect(chatOpen()).toBe(false)
    expect(askAgent()).toHaveFocus()
  })

  it('the sidebar’s Ask Agent stays its own opener: the chat it opened in the panel’s place closes back to it', async () => {
    const user = userEvent.setup()
    renderWithChat()
    pickWithKeys(4)
    await waitFor(() => expect(drillHeading()).toHaveFocus())
    await user.click(askAgent())
    expect(drillPanel()).toBeNull()
    expect(question()).toHaveFocus()
    await user.click(screen.getByRole('button', { name: 'Close chat panel' }))
    expect(askAgent()).toHaveFocus()
    expect(errorsChart()).not.toHaveFocus()
  })

  it('Forward to the panel’s entry, the chat open in its place with focus in it: no stop on the chart on the way to the panel’s heading', async () => {
    const user = userEvent.setup()
    renderWithChat()
    pickWithKeys(4)
    await waitFor(() => expect(drillHeading()).toHaveFocus())
    await openers['Ctrl+Shift+C']!(user)
    expect(question()).toHaveFocus()
    moves = []
    await act(async () => goForward())
    expect(drillPanel()).not.toBeNull()
    expect(chatOpen()).toBe(false)
    expect(drillHeading()).toHaveFocus()
    // Found by its role and name, not as the element there now: the chart can be drawn anew as the panel opens
    expect(moves.filter(m => m.getAttribute('role') === 'application' && /^Errors of /.test(m.getAttribute('aria-label') ?? ''))).toEqual([])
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
    // At once, the chat just opened: nothing brings focus to its box once it has closed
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
    // Nor does focus go to the chat's box later: it's off the window, and the chat takes none as it's drawn at load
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
      // Never open, and never with focus, a moment later either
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

    it('a page loaded without drill= opens the chat stored open, as it always has, and leaves focus to the page', async () => {
      loadOn('/slos/slo-1')
      localStorage.setItem('agenttel_chat_open', 'true')
      const seen: boolean[] = []
      renderWithChat('/slos/slo-1', { seen })
      expect(seen[0]).toBe(true)
      expect(chatOpen()).toBe(true)
      // Drawn as it was left, not opened: its question box takes no focus
      await moment(250)
      expect(question()).not.toHaveFocus()
      expect(moves).not.toContain(question())
      expect(localStorage.getItem('agenttel_chat_open')).toBe('true')
    })
  })

  describe('with Back landing late, as on a slow machine', () => {
    // In a browser Back lands a moment after it's asked for, and the router draws the page in a transition after that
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
      renderWithChat('/slos/slo-1', { slow: true })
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
      await moment(250)
      expect(search().get('drill')).toBeNull()
      expect(path()).toBe('/slos/slo-1')
      expect(question()).toHaveFocus()
      expect(moves).toEqual(straightToTheBox(opener))
      await act(async () => goBack())
      await landed()
      expect(path()).toBe('/slos')
    })

    it.each([
      ['Esc, then Ctrl+Shift+C', true, async (user: ReturnType<typeof userEvent.setup>) => {
        await user.keyboard('{Escape}')
        await openers['Ctrl+Shift+C']!(user)
      }],
      // Esc with focus in the chat's question box is the chat's: it closes, and the key is taken
      ['Ctrl+Shift+C, then Esc', false, async (user: ReturnType<typeof userEvent.setup>) => {
        await openers['Ctrl+Shift+C']!(user)
        await user.keyboard('{Escape}')
      }],
      ['Close, then the sidebar’s Ask Agent', true, async (user: ReturnType<typeof userEvent.setup>) => {
        await user.click(within(drillPanel() as HTMLElement).getByRole('button', { name: 'Close' }))
        await user.click(askAgent())
      }],
    ])('%s before Back lands go back the panel’s one entry, not two', async (_, chatStays, steps) => {
      const user = userEvent.setup()
      renderWithChat('/slos/slo-1', { slow: true })
      pickWithKeys(4)
      await waitFor(() => expect(drillHeading()).toHaveFocus())
      await steps(user)
      // Gone before Back has landed
      expect(drillPanel()).toBeNull()
      await landed()
      expect(drillPanel()).toBeNull()
      expect(search().get('drill')).toBeNull()
      expect(path()).toBe('/slos/slo-1')
      expect(chatOpen()).toBe(chatStays)
      await act(async () => goBack())
      await landed()
      expect(path()).toBe('/slos')
    })

    // The chat's ways and the panel's Esc, each at once, so a test can have one in the same act as another move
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

    describe('and a move or a zoom on its way as the panel closes', () => {
      // The router draws Later's move, or Zoom page to this, in a transition too: a key or a click the window takes
      // before then closes the panel on the page the router has drawn, the move still to come. In one act, React draws
      // nothing in between
      /** The panel on 15:00, and its Earlier, Later, Close and Zoom page to this. */
      async function openPanel() {
        pickWithKeys(4)
        await waitFor(() => expect(drillHeading()).toHaveFocus())
        const panel = within(drillPanel() as HTMLElement)
        return {
          earlier: panel.getByRole('button', { name: 'Earlier' }),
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
        renderWithChat('/slos/slo-1', { slow: true })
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
        await moment(250)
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
        renderWithChat('/slos/slo-1', { slow: true })
        const { later, close } = await openPanel()
        act(() => {
          later.click()
          if (how === 'Close') close.click()
          else esc()
        })
        expect(drillPanel()).toBeNull()
        await landed()
        await moment(250)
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
        renderWithChat('/slos/slo-1', { slow: true })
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
          renderWithChat('/slos/slo-1', { slow: true })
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
          await nothingToLand()
          await moment(250)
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

      it('Zoom page to this, then Later before the zoom is drawn: the move goes with the panel, so the page zooms and the panel doesn’t come back on it; Back opens it where it was', async () => {
        vi.useFakeTimers({ now: AS_OF, toFake: ['Date'] })
        renderWithChat('/slos/slo-1', { slow: true })
        const { zoom, later } = await openPanel()
        act(() => {
          zoom.click()
          later.click()
        })
        await nothingToLand()
        expect(search().get('from')).toBe(utc(local(15)))
        expect(search().get('to')).toBe(utc(local(15, 15)))
        expect(search().get('drill')).toBeNull()
        expect(drillPanel()).toBeNull()
        await act(async () => goBack())
        await landed()
        expect(search().get('from')).toBeNull()
        expect(Date.parse(search().get('dfrom') as string)).toBe(local(15))
        expect(drillPanel()).not.toBeNull()
      })

      it.each([['Esc'], ['Close'], ['the sidebar’s Ask Agent'], ['the command palette’s Open Chat'], ['Ctrl+Shift+C']])(
        'the top bar’s range, then %s before it is drawn: the panel goes for good with the new range kept and no entry gone back, focus lands once the chart is in, and Back goes to the panel on the range before',
        async how => {
          const user = userEvent.setup()
          renderWithChat('/slos/slo-1', { slow: true })
          const { close } = await openPanel()
          const opener = chatOpeners[how]
          await opener?.ready?.(user)
          const chart = errorsChart()
          // The new range's series is still on its way once the range is drawn: the Errors card holds its placeholder
          seriesWire.held = 'now-12h'
          moves = []
          act(() => {
            // A new entry that keeps drill=, drawn in a transition too: a move the panel didn't make
            setRange('now-12h', 'now')
            if (how === 'Esc') esc()
            else if (how === 'Close') close.click()
            else opener?.now()
          })
          const chat = opener != null
          expect(drillPanel()).toBeNull()
          expect(search().get('from')).toBe('now-12h')
          expect(search().get('to')).toBe('now')
          expect(search().get('drill')).toBeNull()
          expect(chatOpen()).toBe(chat)
          // Close and Esc put focus on the chart, which gives way to its placeholder, which keeps it, with
          // the name of the chart that's coming, on the new range, not the one that went; the chat puts
          // it in its box
          const standIn = document.querySelector('[role="img"][aria-busy="true"]')
          expect(moves).toEqual(chat ? straightToTheBox(how) : [chart, standIn])
          const standInName = standIn?.getAttribute('aria-label')
          if (!chat) {
            expect(standIn).toHaveAccessibleName(/^Errors of POST \/checkout availability, Last 12 hours\. /)
            expect(standInName).not.toBe(chart.getAttribute('aria-label'))
          }
          await nothingToLand()
          await moment(250)
          expect(drillPanel()).toBeNull()
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('from')).toBe('now-12h')
          expect(search().get('drill')).toBeNull()
          expect(chatOpen()).toBe(chat)
          expect(localStorage.getItem('agenttel_chat_open')).toBe(String(chat))
          act(() => letSeriesIn())
          // Back on the chart once it's drawn on the new range, from its placeholder; the chat keeps it
          expect(chat ? question() : errorsChart()).toHaveFocus()
          expect(moves).toEqual(chat ? straightToTheBox(how) : [chart, standIn, errorsChart()])
          // The placeholder's name was the new chart's
          if (!chat) expect(standInName).toBe(errorsChart().getAttribute('aria-label'))
          // The entry before the range's is the panel's own, on the page's range before: open there, on its bucket
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('from')).toBeNull()
          expect(search().get('drill')).toBe('errors')
          expect(Date.parse(search().get('dfrom') as string)).toBe(local(15))
          expect(drillPanel()).not.toBeNull()
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('drill')).toBeNull()
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos')
        },
      )

      // The ring as the close came: a key's close shows it, a pointer's doesn't, once the chart is in. The close
      // puts focus on the chart, whose placeholder keeps it, its ring as it was, until the chart is in
      it.each([
        ['Esc', true],
        ['Enter or Space on Close, a click with no pointer', true],
        ['a mouse click on Close', false],
      ] as [string, boolean][])(
        'the top bar’s range, then %s before it is drawn: focus back on the chart once it is in, the ring as the close came',
        async (how, ring) => {
          modelFocusVisible()
          renderWithChat('/slos/slo-1', { slow: true })
          const { close } = await openPanel()
          seriesWire.held = 'now-12h'
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          act(() => {
            setRange('now-12h', 'now')
            if (how === 'Esc') esc()
            else if (how === 'a mouse click on Close') fireEvent.click(close, { detail: 1 })
            else close.click()
          })
          expect(drillPanel()).toBeNull()
          const standIn = document.querySelector('[role="img"][aria-busy="true"]') as HTMLElement
          expect(standIn).toHaveFocus()
          expect(standIn.matches(':focus-visible')).toBe(ring)
          act(() => letSeriesIn())
          expect(errorsChart()).toHaveFocus()
          expect(errorsChart().matches(':focus-visible')).toBe(ring)
          // On its way out, as the close came; once it's in again, from its placeholder, with no scroll, the ring the same
          const told = focus.mock.calls.filter((_, i) => (focus.mock.contexts[i] as Element).matches('[role="application"]'))
          expect(told).toEqual([[{ focusVisible: ring }], [{ preventScroll: true, focusVisible: ring }]])
        },
      )

      // On this path focus is handed on, not let go. Close or Escape from the docked panel puts focus on the chart at
      // once, and with the top bar's range on its way the chart gives way to its placeholder in that same draw: focus is
      // on the placeholder, nothing waits, and a wheel, a touch or another key after that moves nothing. Focus ends on
      // the new chart, handed on in place with no scroll, the ring as the close came. Where the chart gives way in a
      // later draw than the close (in the browser, the router's transition), the move to the placeholder waits, and the
      // let-go rule holds: the person's input before that draw means none is made, focus falls to the page with the
      // chart and stays there
      const laterInputs: [string, () => void][] = [
        ['the wheel', () => fireEvent.wheel(document.activeElement ?? document.body, { deltaY: 120 })],
        ['a touch', () => fireEvent.touchStart(document.activeElement ?? document.body)],
        ['another key', () => fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Shift', code: 'ShiftLeft' })],
      ]
      const closes = [
        ['Esc', true],
        ['Enter or Space on Close, a click with no pointer', true],
        ['a mouse click on Close', false],
      ] as [string, boolean][]
      const closeNow = (how: string, close: HTMLElement) => {
        if (how === 'Esc') esc()
        else if (how === 'a mouse click on Close') fireEvent.click(close, { detail: 1 })
        else close.click()
      }

      it.each(closes)(
        'the top bar’s range, then %s, docked, then the wheel, a touch and another key before the chart is in: focus still ends on the new chart',
        async (how, ring) => {
          modelFocusVisible()
          renderWithChat('/slos/slo-1', { slow: true })
          const { close } = await openPanel()
          seriesWire.held = 'now-12h'
          act(() => {
            setRange('now-12h', 'now')
            closeNow(how, close)
          })
          const held = document.querySelector('[role="img"][aria-busy="true"]') as HTMLElement
          expect(held).toHaveFocus()
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          for (const [, input] of laterInputs) act(() => input())
          expect(held).toHaveFocus()
          act(() => letSeriesIn())
          await moment(250)
          expect(errorsChart()).toHaveFocus()
          expect(errorsChart().matches(':focus-visible')).toBe(ring)
          expect(chartTold(focus)).toEqual([[{ preventScroll: true, focusVisible: ring }]])
        },
      )

      // A pointer pressed in that gap is moving on too, on the chart itself as anywhere: focus stays
      // where the press put it, falls to the page with the chart, and nothing moves it afterwards
      const gapInputs: [string, () => void][] = [
        ...laterInputs,
        ['a pointer pressed on the chart', () => fireEvent.pointerDown(errorsChart(), { pointerType: 'mouse', button: 0 })],
      ]

      it.each(gapInputs.flatMap(([input, fire]) => closes.map(([how]) => [how, input, fire] as const)))(
        'the top bar’s range, then %s, docked, then %s before the chart gives way: the placeholder takes no focus, and nothing moves once the chart is in',
        async (how, _, fire) => {
          renderWithChat('/slos/slo-1', { slow: true })
          const { close } = await openPanel()
          seriesWire.held = 'now-12h'
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          act(() => {
            setRange('now-12h', 'now')
            closeNow(how, close)
            // Before the draw that closes the panel on the new range: the close's focus on the chart, waiting
            expect(errorsChart()).toHaveFocus()
            fire()
          })
          expect(drillPanel()).toBeNull()
          // The card's placeholder, as no chart's stand-in
          const errorsCard = screen.getByRole('heading', { name: 'Errors' }).closest('.rounded-token') as HTMLElement
          expect(errorsCard.querySelector('[aria-busy="true"]')).not.toBeNull()
          expect(errorsCard.querySelector('[aria-busy="true"]')).not.toHaveAttribute('tabindex')
          expect(document.activeElement).toBe(document.body)
          act(() => letSeriesIn())
          await nothingToLand()
          await moment(250)
          expect(errorsChart()).toBeInTheDocument()
          expect(document.activeElement).toBe(document.body)
          // Told only as the close came, on its way out
          expect(focus.mock.contexts.filter(el => !(el as Element).matches('[role="application"]'))).toEqual([])
          expect(chartTold(focus)).toHaveLength(1)
        },
      )

      // What the person moved on from is done with once the page has drawn past the close (OwedFocus's settle, on the
      // SLO page's draw): the chart's focus is the chart's own again, and a later range change with it there hands it to
      // the placeholder, then to the new chart, as any range change does
      it.each(laterInputs)(
        'the top bar’s range, then Esc, docked, then %s before the chart gives way; once that is drawn, the person’s own focus on the chart and the range again: the placeholder takes it, then the new chart',
        async (_, fire) => {
          renderWithChat('/slos/slo-1', { slow: true })
          const { close } = await openPanel()
          seriesWire.held = 'now-12h'
          act(() => {
            setRange('now-12h', 'now')
            closeNow('Esc', close)
            fire()
          })
          act(() => letSeriesIn())
          await nothingToLand()
          await moment(250)
          expect(document.activeElement).toBe(document.body)
          // Later, the person's own focus on the chart, then the top bar's range again
          act(() => errorsChart().focus())
          expect(errorsChart()).toHaveFocus()
          seriesWire.held = 'now-6h'
          act(() => setRange('now-6h', 'now'))
          const held = document.querySelector('[role="img"][aria-busy="true"]') as HTMLElement | null
          expect(held).not.toBeNull()
          expect(held).toHaveFocus()
          act(() => letSeriesIn())
          await nothingToLand()
          await moment(250)
          expect(errorsChart()).toHaveFocus()
        },
      )

      // What a close owes is paid only while the chart's figures are on their way: its read failing instead, the chart a
      // later read brings in (Try again, or the chart's own refresh) comes with no close of its own, so nothing owed puts
      // focus there. Focus the card itself holds is its own: docked, the close put it on the chart, whose placeholder
      // kept it, then Try again, which hands it to the chart a later read brings in
      /** The chart's read fails, its card saying so with Try again; then a later read brings the chart in. */
      function failsThenIn() {
        act(() => {
          seriesWire.failing = true
          seriesAgain()
        })
        expect(screen.getAllByRole('button', { name: 'Try again' }).length).toBeGreaterThan(0)
        act(() => {
          seriesWire.failing = false
          letSeriesIn()
        })
      }
      const chartTold = (spy: { mock: { calls: unknown[][]; contexts: unknown[] } }) =>
        spy.mock.calls.filter((_, i) => (spy.mock.contexts[i] as Element).matches('[role="application"]'))

      it.each([
        ['Esc', true],
        ['Enter or Space on Close, a click with no pointer', true],
        ['a mouse click on Close', false],
      ] as [string, boolean][])(
        'the top bar’s range, then %s before it is drawn, and the chart’s read fails: Try again keeps focus, and hands it to the chart a later read brings in',
        async (how, ring) => {
          modelFocusVisible()
          renderWithChat('/slos/slo-1', { slow: true })
          const { close } = await openPanel()
          seriesWire.held = 'now-12h'
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          act(() => {
            setRange('now-12h', 'now')
            if (how === 'Esc') esc()
            else if (how === 'a mouse click on Close') fireEvent.click(close, { detail: 1 })
            else close.click()
          })
          expect(drillPanel()).toBeNull()
          failsThenIn()
          await moment(250)
          expect(errorsChart()).toBeInTheDocument()
          // Told on its way out, as the close came; then by the card, from Try again, with no scroll, the ring the same.
          // Nothing owed is paid: once
          expect(errorsChart()).toHaveFocus()
          expect(errorsChart().matches(':focus-visible')).toBe(ring)
          expect(chartTold(focus)).toEqual([[{ focusVisible: ring }], [{ preventScroll: true, focusVisible: ring }]])
        },
      )

      it('Zoom page to this, and the new range’s read fails: focus stays on the page once a later read brings the chart in', async () => {
        vi.useFakeTimers({ now: AS_OF, toFake: ['Date'] })
        renderWithChat('/slos/slo-1', { slow: true })
        const { zoom } = await openPanel()
        seriesWire.held = utc(local(15))
        act(() => zoom.click())
        expect(drillPanel()).toBeNull()
        await nothingToLand()
        expect(search().get('from')).toBe(utc(local(15)))
        expect(document.activeElement).toBe(document.body)
        const focus = vi.spyOn(HTMLElement.prototype, 'focus')
        failsThenIn()
        await moment(250)
        expect(errorsChart()).toBeInTheDocument()
        expect(document.activeElement).toBe(document.body)
        expect(chartTold(focus)).toEqual([])
      })

      // Zoom page to this isn't a close by a key or a pointer: focus goes to the chart once the new range is in, as the
      // browser decides for a focus a script moves, with no ring said either way
      it('Zoom page to this, the new range in: focus on the chart, focus() told nothing of the ring', async () => {
        vi.useFakeTimers({ now: AS_OF, toFake: ['Date'] })
        renderWithChat('/slos/slo-1', { slow: true })
        const { zoom } = await openPanel()
        seriesWire.held = utc(local(15))
        act(() => zoom.click())
        expect(drillPanel()).toBeNull()
        await nothingToLand()
        expect(document.activeElement).toBe(document.body)
        const focus = vi.spyOn(HTMLElement.prototype, 'focus')
        act(() => letSeriesIn())
        await moment(250)
        expect(errorsChart()).toHaveFocus()
        expect(chartTold(focus)).toEqual([[]])
      })

      // What a close owes the chart is let go on any input from the person after the close, before the
      // chart is in: a pointer pressed, the wheel, a touch, a key other than the closing one itself, or focus moved
      // elsewhere. Focus then stays where the person left it, and the page doesn't scroll back to the chart. A repeat of
      // the closing key held down is still that key: what's owed is paid. So is it after an Escape that nothing takes:
      // the drill-down's own key, asking for the close already made (Zoom page to this then
      // Escape: focus on the chart, as when the panel is still there to take it); one something else takes is a move
      // elsewhere, and lets it go
      const takenElsewhere = (e: KeyboardEvent) => e.preventDefault()
      const inputs: [string, () => void, boolean][] = [
        ['a pointer pressed on the page', () => fireEvent.pointerDown(document.body, { pointerType: 'mouse', button: 0 }), false],
        ['the wheel', () => fireEvent.wheel(document.body, { deltaY: 120 }), false],
        ['a touch', () => fireEvent.touchStart(document.body), false],
        ['another key', () => fireEvent.keyDown(document.body, { key: 'Shift', code: 'ShiftLeft' }), false],
        [
          'focus moved elsewhere and let go',
          () => {
            const link = screen.getByRole('link', { name: 'Services', hidden: true })
            link.focus()
            link.blur()
          },
          false,
        ],
        ['the closing key held down, its repeat', () => fireEvent.keyDown(document.body, { key: 'Escape', code: 'Escape', repeat: true }), true],
        ['an Escape that nothing takes', () => fireEvent.keyDown(document.body, { key: 'Escape', code: 'Escape' }), true],
        [
          'an Escape something else takes',
          () => {
            document.addEventListener('keydown', takenElsewhere)
            try {
              fireEvent.keyDown(document.body, { key: 'Escape', code: 'Escape' })
            } finally {
              document.removeEventListener('keydown', takenElsewhere)
            }
          },
          false,
        ],
      ]
      const viewports = [
        ['docked beside the page', 1440],
        ['a sheet', 900],
      ] as [string, number][]

      const rows = inputs.flatMap(([how, input, paid]) =>
        viewports.map(([where, width]) => [how, where, paid ? 'paid: focus on the chart' : 'let go: focus left on the page, the chart told nothing', width, input, paid] as const),
      )

      it.each(rows)(
        'Zoom page to this, then %s before the new range is in (%s): %s',
        async (_, __, ___, width, input, paid) => {
          viewport = width
          vi.useFakeTimers({ now: AS_OF, toFake: ['Date'] })
          renderWithChat('/slos/slo-1', { slow: true })
          const { zoom } = await openPanel()
          seriesWire.held = utc(local(15))
          act(() => zoom.click())
          expect(drillPanel()).toBeNull()
          await nothingToLand()
          expect(document.activeElement).toBe(document.body)
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          act(() => input())
          act(() => letSeriesIn())
          await moment(250)
          expect(errorsChart()).toBeInTheDocument()
          if (paid) {
            expect(errorsChart()).toHaveFocus()
            expect(chartTold(focus)).toEqual([[]])
          } else {
            expect(document.activeElement).toBe(document.body)
            expect(chartTold(focus)).toEqual([])
          }
        },
      )

      // The repeat rule with a closing key other than Escape: Enter or Space on Close, held down. Its
      // repeats are still the closing key, not the person moving on, so what the close owes the chart is paid once the
      // chart is in, with the ring (a key's close). Only the repeat check tells them from another key: Escape's own repeats
      // are paid anyway, as an Escape that nothing takes
      const held = [
        ['Enter', 'Enter', 'Enter'],
        ['Space', ' ', 'Space'],
      ] as [string, string, string][]
      it.each(held.flatMap(([name, key, code]) => viewports.map(([where, width]) => [name, where, key, code, width] as const)))(
        'the top bar’s range, then %s held down on Close (%s), its repeats before the new range is in: focus on the chart once it is in, with the ring',
        async (_, __, key, code, width) => {
          viewport = width
          renderWithChat('/slos/slo-1', { slow: true })
          const { close } = await openPanel()
          seriesWire.held = 'now-12h'
          act(() => close.focus())
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          act(() => {
            setRange('now-12h', 'now')
            // The key goes down on Close, and its click closes the panel, a click with no pointer
            fireEvent.keyDown(close, { key, code })
            close.click()
          })
          expect(drillPanel()).toBeNull()
          // Docked, the close put focus on the chart before it gave way to its placeholder, which keeps it. The sheet, a
          // dialog, gives focus back a moment after it has gone: with the chart still its placeholder
          // there's none to give it to, so only what the close owes puts it there
          await moment(50)
          const docked = width === 1440
          expect(document.activeElement).toBe(docked ? document.querySelector('[role="img"][aria-busy="true"]') : document.body)
          // Held down: the key's repeats, wherever focus is now
          for (let i = 0; i < 3; i++) act(() => void fireEvent.keyDown(document.activeElement ?? document.body, { key, code, repeat: true }))
          act(() => letSeriesIn())
          await moment(250)
          expect(errorsChart()).toHaveFocus()
          // Paid once the chart is in, as the close came: with the ring (docked, handed on by the placeholder, with no scroll)
          expect(chartTold(focus).at(-1)).toEqual([docked ? { preventScroll: true, focusVisible: true } : { focusVisible: true }])
          // Held on past it, the repeats reach the chart, and pick nothing there: a close never ends with a drill-down
          // opening
          for (let i = 0; i < 3; i++) act(() => void fireEvent.keyDown(document.activeElement ?? document.body, { key, code, repeat: true }))
          await nothingToLand()
          await moment(250)
          expect(drillPanel()).toBeNull()
          expect(search().get('drill')).toBeNull()
          expect(errorsChart()).toHaveFocus()
        },
      )

      // Enter held down on Close with nothing on its way: the close puts focus straight on the chart, and the key's
      // repeats reach it there. They pick nothing: a close never ends with a drill-down opening
      it.each(viewports)('Enter held down on Close (%s): focus on the chart, and the repeats there open no drill-down', async (_, width) => {
        viewport = width
        renderWithChat('/slos/slo-1', { slow: true })
        const { close } = await openPanel()
        act(() => close.focus())
        act(() => {
          fireEvent.keyDown(close, { key: 'Enter', code: 'Enter' })
          close.click()
        })
        expect(drillPanel()).toBeNull()
        await moment(50)
        expect(errorsChart()).toHaveFocus()
        for (let i = 0; i < 3; i++) act(() => void fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Enter', code: 'Enter', repeat: true }))
        await landed()
        await moment(250)
        expect(drillPanel()).toBeNull()
        expect(search().get('drill')).toBeNull()
        expect(errorsChart()).toHaveFocus()
      })

      // Zoom page to this pressed by Enter, which owes the chart focus as a close does, and
      // Enter held down after it
      it.each(viewports)('Zoom page to this, then Enter held down, its repeats, before the new range is in (%s): paid, focus on the chart', async (_, width) => {
        viewport = width
        vi.useFakeTimers({ now: AS_OF, toFake: ['Date'] })
        renderWithChat('/slos/slo-1', { slow: true })
        const { zoom } = await openPanel()
        seriesWire.held = utc(local(15))
        act(() => zoom.click())
        expect(drillPanel()).toBeNull()
        await nothingToLand()
        expect(document.activeElement).toBe(document.body)
        const focus = vi.spyOn(HTMLElement.prototype, 'focus')
        for (let i = 0; i < 3; i++) act(() => void fireEvent.keyDown(document.body, { key: 'Enter', code: 'Enter', repeat: true }))
        act(() => letSeriesIn())
        await moment(250)
        expect(errorsChart()).toHaveFocus()
        expect(chartTold(focus)).toEqual([[]])
        // Held on past it, the repeats reach the chart, and pick nothing on the new range
        for (let i = 0; i < 3; i++) act(() => void fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Enter', code: 'Enter', repeat: true }))
        await nothingToLand()
        await moment(250)
        expect(drillPanel()).toBeNull()
        expect(search().get('drill')).toBeNull()
        expect(errorsChart()).toHaveFocus()
      })

      it.each(rows)(
        'the panel held back after the top bar’s range with focus fallen to the page, Escape, then %s before the figures are in (%s): %s',
        async (_, __, ___, width, input, paid) => {
          viewport = width
          renderWithChat('/slos/slo-1', { slow: true })
          pickWithKeys(4)
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          seriesWire.held = 'now-12h'
          act(() => setRange('now-12h', 'now'))
          expect(drillPanel()).toBeNull()
          await waitFor(() => expect(document.activeElement).toBe(document.body))
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          act(() => esc())
          expect(search().get('drill')).toBeNull()
          act(() => input())
          act(() => letSeriesIn())
          await moment(250)
          expect(errorsChart()).toBeInTheDocument()
          if (paid) {
            expect(errorsChart()).toHaveFocus()
            expect(chartTold(focus)).toEqual([[{ focusVisible: true }]])
          } else {
            expect(document.activeElement).toBe(document.body)
            expect(chartTold(focus)).toEqual([])
          }
        },
      )

      it.each([['Later'], ['Earlier']])(
        'the top bar’s range, then %s, then Esc before either is drawn: the move and the close both land on the range’s entry, so the panel goes for good with the new range kept, and Back goes to the panel where it opened, on the range before',
        async how => {
          renderWithChat('/slos/slo-1', { slow: true })
          const { earlier, later } = await openPanel()
          act(() => {
            setRange('now-12h', 'now')
            ;(how === 'Later' ? later : earlier).click()
            esc()
          })
          expect(drillPanel()).toBeNull()
          expect(search().get('from')).toBe('now-12h')
          expect(search().get('drill')).toBeNull()
          // Nothing was gone back, so nothing lands
          await nothingToLand()
          await moment(250)
          expect(drillPanel()).toBeNull()
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('from')).toBe('now-12h')
          expect(search().get('to')).toBe('now')
          expect(search().get('drill')).toBeNull()
          expect(errorsChart()).toHaveFocus()
          // The entry before the range's is the panel's own, on the bucket it opened on and the page's range before
          await act(async () => goBack())
          await landed()
          expect(search().get('from')).toBeNull()
          expect(search().get('drill')).toBe('errors')
          expect(Date.parse(search().get('dfrom') as string)).toBe(local(15))
          expect(drillPanel()).not.toBeNull()
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('drill')).toBeNull()
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos')
        },
      )

      it.each([['Esc'], ['Close'], ['the sidebar’s Ask Agent'], ['the command palette’s Open Chat'], ['Ctrl+Shift+C']])(
        '%s, then the top bar’s range before the close is drawn: the range waits for Back to land and goes on the page without the panel, which never comes back; Back goes to the page on the range before',
        async how => {
          const user = userEvent.setup()
          renderWithChat('/slos/slo-1', { slow: true })
          const { close } = await openPanel()
          const opener = chatOpeners[how]
          await opener?.ready?.(user)
          const chart = errorsChart()
          moves = []
          act(() => {
            if (how === 'Esc') esc()
            else if (how === 'Close') close.click()
            else opener?.now()
            setRange('now-12h', 'now')
          })
          const chat = opener != null
          expect(drillPanel()).toBeNull()
          expect(chatOpen()).toBe(chat)
          // Nothing written over the panel's entry as Back leaves it, where Back would take it off again as it landed
          expect(search().get('drill')).toBe('errors')
          expect(search().get('from')).toBeNull()
          await landed()
          await moment(250)
          expect(drillPanel()).toBeNull()
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('from')).toBe('now-12h')
          expect(search().get('to')).toBe('now')
          expect(search().get('drill')).toBeNull()
          expect(chatOpen()).toBe(chat)
          expect(localStorage.getItem('agenttel_chat_open')).toBe(String(chat))
          // Close and Esc put focus on the chart, the chat in its box, and the range leaves it there
          expect(chat ? question() : errorsChart()).toHaveFocus()
          expect(moves).toEqual(chat ? straightToTheBox(how) : [chart])
          // The panel's entry is gone: the one before the range's is the page before it opened, on the range before
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('from')).toBeNull()
          expect(search().get('drill')).toBeNull()
          expect(drillPanel()).toBeNull()
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos')
        },
      )

      it.each([['Esc'], ['Ctrl+Shift+C']])(
        'a link to the panel, then %s, then the top bar’s range before the close is drawn: the range goes on the link’s entry without the panel, which never comes back; Back goes to the link without it',
        async how => {
          renderWithChat(drillUrl(local(15), local(15, 15)), { slow: true })
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          act(() => {
            if (how === 'Esc') esc()
            else ctrlShiftC()
            setRange('now-12h', 'now')
          })
          expect(drillPanel()).toBeNull()
          expect(search().get('from')).toBe('now-12h')
          expect(search().get('drill')).toBeNull()
          await nothingToLand()
          expect(drillPanel()).toBeNull()
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('from')).toBe('now-12h')
          expect(search().get('drill')).toBeNull()
          expect(chatOpen()).toBe(how === 'Ctrl+Shift+C')
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('from')).toBeNull()
          expect(search().get('drill')).toBeNull()
          expect(drillPanel()).toBeNull()
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos')
        },
      )
    })

    describe('and the panel held back while its chart’s figures are on their way', () => {
      // The page draws the panel once its chart has the figures it's on: after the top bar's range has moved, or as a
      // link to it loads. drill= is in the URL all the while, and the chat opened meanwhile takes it out, as it would
      // over the panel drawn: the panel coming in later would close the chat again, and take its focus
      const opened = Object.keys(chatOpeners).map(how => [how])

      /** The chat opened by `how`, at once, and where focus went from there: the panel is to have gone with it. */
      async function openChat(how: string, user: ReturnType<typeof userEvent.setup>) {
        const { ready, now } = chatOpeners[how]!
        await ready?.(user)
        moves = []
        act(() => now())
        expect(chatOpen()).toBe(true)
        expect(search().get('drill')).toBeNull()
      }
      /** The chart's figures come in: no panel comes with them, and the chat keeps itself and its focus. */
      function figuresIn(how: string) {
        act(() => letSeriesIn())
        expect(drillPanel()).toBeNull()
        expect(chatOpen()).toBe(true)
        expect(localStorage.getItem('agenttel_chat_open')).toBe('true')
        expect(question()).toHaveFocus()
        expect(moves).toEqual(straightToTheBox(how))
      }

      it.each(opened)(
        'the top bar’s range drawn, then %s: drill= leaves the range’s entry in place, the panel never comes back over the chat, and Back goes to the panel on the range before',
        async how => {
          const user = userEvent.setup()
          renderWithChat('/slos/slo-1', { slow: true })
          pickWithKeys(4)
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          seriesWire.held = 'now-12h'
          act(() => setRange('now-12h', 'now'))
          // Drawn: the panel waits for the chart's figures on the new range, still in the URL
          expect(search().get('from')).toBe('now-12h')
          expect(search().get('drill')).toBe('errors')
          expect(drillPanel()).toBeNull()
          await openChat(how, user)
          await nothingToLand()
          await moment(250)
          figuresIn(how)
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('from')).toBe('now-12h')
          expect(search().get('drill')).toBeNull()
          // The entry before the range's is the panel's own: open there, on its bucket and the range before
          await act(async () => goBack())
          await landed()
          expect(search().get('from')).toBeNull()
          expect(Date.parse(search().get('dfrom') as string)).toBe(local(15))
          expect(drillPanel()).not.toBeNull()
          expect(chatOpen()).toBe(false)
        },
      )

      it.each(opened)(
        'a link to the panel, its chart’s figures on their way as the page loads, then %s: drill= leaves the link’s entry in place, the panel never shows over the chat, and Back leaves the page',
        async how => {
          const user = userEvent.setup()
          // The SLO's own 30 days, the range the page opens on
          seriesWire.held = 'now-30d'
          renderWithChat(drillUrl(local(15), local(15, 15)), { slow: true })
          expect(search().get('drill')).toBe('errors')
          expect(drillPanel()).toBeNull()
          await openChat(how, user)
          await nothingToLand()
          await moment(250)
          figuresIn(how)
          expect(path()).toBe('/slos/slo-1')
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos')
        },
      )

      // Drawn again once the figures are in, the panel isn't opening: it takes focus back only if it had it as it went
      // and focus is still on the page, where it fell then. A control outside it stands in for the top bar's range
      // control the range was picked with, which has focus once the pick is made
      const elsewhere = () => screen.getByRole('link', { name: 'Services' })

      it('the top bar’s range drawn with focus outside the panel: the panel comes back on its bucket and leaves focus there', async () => {
        renderWithChat('/slos/slo-1', { slow: true })
        pickWithKeys(4)
        await waitFor(() => expect(drillHeading()).toHaveFocus())
        act(() => elsewhere().focus())
        seriesWire.held = 'now-12h'
        act(() => setRange('now-12h', 'now'))
        expect(drillPanel()).toBeNull()
        expect(search().get('drill')).toBe('errors')
        moves = []
        act(() => letSeriesIn())
        expect(drillPanel()).not.toBeNull()
        expect(elsewhere()).toHaveFocus()
        await moment(250)
        expect(elsewhere()).toHaveFocus()
        expect(moves).toEqual([])
      })

      it('the top bar’s range drawn with focus in the panel, then put outside it before the figures are in: the panel comes back and leaves focus there', async () => {
        renderWithChat('/slos/slo-1', { slow: true })
        pickWithKeys(4)
        await waitFor(() => expect(drillHeading()).toHaveFocus())
        seriesWire.held = 'now-12h'
        act(() => setRange('now-12h', 'now'))
        expect(drillPanel()).toBeNull()
        expect(document.activeElement).toBe(document.body)
        act(() => elsewhere().focus())
        moves = []
        act(() => letSeriesIn())
        expect(drillPanel()).not.toBeNull()
        expect(elsewhere()).toHaveFocus()
        expect(moves).toEqual([])
      })

      it('the top bar’s range drawn with focus in the panel, nothing taking it since: the panel comes back with focus on its heading', async () => {
        renderWithChat('/slos/slo-1', { slow: true })
        pickWithKeys(4)
        await waitFor(() => expect(drillHeading()).toHaveFocus())
        seriesWire.held = 'now-12h'
        act(() => setRange('now-12h', 'now'))
        expect(drillPanel()).toBeNull()
        expect(document.activeElement).toBe(document.body)
        act(() => letSeriesIn())
        expect(drillHeading()).toHaveFocus()
        // Closed, in place on the range's entry, and opened again by Back on its own: an open, focus on its heading
        // wherever focus was
        act(() => esc())
        expect(drillPanel()).toBeNull()
        await nothingToLand()
        act(() => elsewhere().focus())
        await act(async () => goBack())
        await landed()
        expect(search().get('from')).toBeNull()
        expect(drillPanel()).not.toBeNull()
        expect(drillHeading()).toHaveFocus()
      })

      // The let-go rule, kept for any move that waits: drawn again, the panel takes focus back and the
      // page keeps its card in view, moves that wait for the figures. The person moving on meanwhile (the wheel, a touch, a
      // pointer pressed on the page, a key) means neither is made: focus stays on the page, and nothing scrolls, as the
      // panel comes and as the page makes room for it. A held key's repeat isn't moving on (the repeat rule), and with no
      // input it's as before: focus on its heading, its card kept in view
      const meanwhile: [string, string, () => void, boolean][] = [
        ['the wheel', 'focus stays on the page, and nothing scrolls', () => fireEvent.wheel(document.body, { deltaY: -120 }), true],
        ['a touch', 'focus stays on the page, and nothing scrolls', () => fireEvent.touchStart(document.body), true],
        [
          'a pointer pressed on the page',
          'focus stays on the page, and nothing scrolls',
          () => fireEvent.pointerDown(document.body, { pointerType: 'mouse', button: 0 }),
          true,
        ],
        ['a key', 'focus stays on the page, and nothing scrolls', () => fireEvent.keyDown(document.body, { key: 'ArrowUp', code: 'ArrowUp' }), true],
        [
          'a held key’s repeat',
          'focus back on its heading, its card kept in view',
          () => fireEvent.keyDown(document.body, { key: 'ArrowUp', code: 'ArrowUp', repeat: true }),
          false,
        ],
        ['nothing', 'focus back on its heading, its card kept in view', () => {}, false],
      ]
      it.each(meanwhile)(
        'the top bar’s range drawn with focus in the panel, nothing taking it since, then %s before the figures are in: the panel comes back, %s',
        async (_, __, input, movedOn) => {
          // The page in the app's DockProvider, as App.tsx has it: the docked panel's width is set as it's drawn, and the
          // page draws again with room made for it
          renderWithChat('/slos/slo-1', { slow: true, page: <DockProvider inset={0}><SloDetail /></DockProvider> })
          pickWithKeys(4)
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          await moment(50)
          seriesWire.held = 'now-12h'
          act(() => setRange('now-12h', 'now'))
          expect(drillPanel()).toBeNull()
          expect(document.activeElement).toBe(document.body)
          act(() => input())
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          const scrolled = vi.spyOn(Element.prototype, 'scrollIntoView')
          act(() => letSeriesIn())
          expect(drillPanel()).not.toBeNull()
          await moment(250)
          const card = errorsChart().closest('.rounded-token')
          if (movedOn) {
            expect(document.activeElement).toBe(document.body)
            expect(focus.mock.contexts).toEqual([])
            expect(scrolled).not.toHaveBeenCalled()
          } else {
            expect(drillHeading()).toHaveFocus()
            expect(focus.mock.contexts).toEqual([drillHeading()])
            expect(scrolled.mock.contexts).toEqual([card])
          }
          // Done with as it's drawn: closed, and opened again, the panel keeps its card in view, as an open does
          act(() => esc())
          expect(drillPanel()).toBeNull()
          await nothingToLand()
          scrolled.mockClear()
          pickWithKeys(4)
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          await waitFor(() => expect(scrolled).toHaveBeenCalled())
          expect(scrolled.mock.contexts.at(-1)).toBe(card)
        },
      )

      // The sheet is a dialog: drawn again, it takes focus on its heading whatever the person did meanwhile, or focus would
      // sit behind a page the dialog makes inert. Only Escape meanwhile changes anything for it
      it.each([
        ['the wheel', () => fireEvent.wheel(document.body, { deltaY: -120 })],
        ['a pointer pressed on the page', () => fireEvent.pointerDown(document.body, { pointerType: 'mouse', button: 0 })],
        ['a key', () => fireEvent.keyDown(document.body, { key: 'ArrowUp', code: 'ArrowUp' })],
      ] as [string, () => void][])(
        'the top bar’s range drawn with the sheet open, then %s before the figures are in: the sheet comes back with focus on its heading',
        async (_, input) => {
          viewport = 900
          renderWithChat('/slos/slo-1', { slow: true })
          pickWithKeys(4)
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          seriesWire.held = 'now-12h'
          act(() => setRange('now-12h', 'now'))
          expect(drillPanel()).toBeNull()
          act(() => input())
          act(() => letSeriesIn())
          await waitFor(() => expect(screen.getByRole('dialog', { name: /^Errors, / })).toBeInTheDocument())
          await waitFor(() => expect(drillHeading()).toHaveFocus())
        },
      )

      // Escape while the panel is held back closes it as its X does: drill= out of the URL, so the panel never comes back
      const widths = [
        ['docked beside the page', 1440],
        ['a sheet', 900],
      ] as [string, number][]

      it.each(widths)(
        'the top bar’s range drawn, then Escape (%s): drill= leaves the range’s entry in place, the range kept, no panel comes once the figures are in, and Back goes to the panel on the range before',
        async (_, width) => {
          viewport = width
          renderWithChat('/slos/slo-1', { slow: true })
          pickWithKeys(4)
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          seriesWire.held = 'now-12h'
          act(() => setRange('now-12h', 'now'))
          expect(search().get('drill')).toBe('errors')
          expect(drillPanel()).toBeNull()
          act(() => esc())
          expect(search().get('drill')).toBeNull()
          expect(search().get('dfrom')).toBeNull()
          expect(search().get('from')).toBe('now-12h')
          expect(action()).toBe('REPLACE')
          act(() => letSeriesIn())
          await moment(250)
          expect(drillPanel()).toBeNull()
          expect(chatOpen()).toBe(false)
          expect(search().get('drill')).toBeNull()
          await act(async () => goBack())
          await landed()
          expect(search().get('from')).toBeNull()
          expect(Date.parse(search().get('dfrom') as string)).toBe(local(15))
          expect(drillPanel()).not.toBeNull()
        },
      )

      it.each(widths)(
        'a link to the panel, its chart’s figures on their way as the page loads, then Escape (%s): drill= leaves the link’s entry in place, no panel comes once they’re in, and Back leaves the page',
        async (_, width) => {
          viewport = width
          seriesWire.held = 'now-30d'
          renderWithChat(drillUrl(local(15), local(15, 15)), { slow: true })
          expect(search().get('drill')).toBe('errors')
          act(() => esc())
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('drill')).toBeNull()
          expect(action()).toBe('REPLACE')
          act(() => letSeriesIn())
          await moment(250)
          expect(drillPanel()).toBeNull()
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos')
        },
      )

      // Escape with the panel held back, focus fallen to the page as it hid, sends focus to the
      // chart as its X sends it, with the ring: a key's close. The chart is its placeholder until its figures are in
      /** Each focus() the chart had, by what it was told: focusVisible, or nothing. */
      const chartFocus = (spy: { mock: { calls: unknown[][]; contexts: unknown[] } }) =>
        spy.mock.calls.filter((_, i) => spy.mock.contexts[i] === errorsChart())

      it.each(widths)(
        'the top bar’s range drawn with focus in the panel, nothing taking it since, then Escape (%s): drill= out in place, and focus on the chart once its figures are in, with the ring',
        async (_, width) => {
          viewport = width
          renderWithChat('/slos/slo-1', { slow: true })
          pickWithKeys(4)
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          seriesWire.held = 'now-12h'
          act(() => setRange('now-12h', 'now'))
          expect(drillPanel()).toBeNull()
          await waitFor(() => expect(document.activeElement).toBe(document.body))
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          act(() => esc())
          expect(search().get('drill')).toBeNull()
          expect(action()).toBe('REPLACE')
          // Nothing to go to before the chart is in
          expect(document.activeElement).toBe(document.body)
          act(() => letSeriesIn())
          await waitFor(() => expect(errorsChart()).toHaveFocus())
          expect(chartFocus(focus)).toEqual([[{ focusVisible: true }]])
          await moment(250)
          expect(drillPanel()).toBeNull()
          expect(errorsChart()).toHaveFocus()
        },
      )

      // As the panel drawn again would read it: the person moved on before the key (the wheel, a pointer pressed on the
      // page, another key), so the panel's focus as it went is let go, and Escape closes it with no focus sent anywhere
      // (the let-go rule, kept for any move that waits)
      it.each(
        widths.flatMap(([where, width]) =>
          (
            [
              ['the wheel', () => fireEvent.wheel(document.body, { deltaY: -120 })],
              ['a pointer pressed on the page', () => fireEvent.pointerDown(document.body, { pointerType: 'mouse', button: 0 })],
              ['another key', () => fireEvent.keyDown(document.body, { key: 'ArrowUp', code: 'ArrowUp' })],
            ] as [string, () => void][]
          ).map(([how, input]) => [how, where, width, input] as const),
        ),
      )(
        'the top bar’s range drawn with focus in the panel, then %s, then Escape (%s): drill= out in place, and focus stays on the page once the figures are in',
        async (_, __, width, input) => {
          viewport = width
          renderWithChat('/slos/slo-1', { slow: true })
          pickWithKeys(4)
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          seriesWire.held = 'now-12h'
          act(() => setRange('now-12h', 'now'))
          expect(drillPanel()).toBeNull()
          await waitFor(() => expect(document.activeElement).toBe(document.body))
          act(() => input())
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          act(() => esc())
          expect(search().get('drill')).toBeNull()
          expect(action()).toBe('REPLACE')
          act(() => letSeriesIn())
          await moment(250)
          expect(drillPanel()).toBeNull()
          expect(errorsChart()).toBeInTheDocument()
          expect(document.activeElement).toBe(document.body)
          expect(chartFocus(focus)).toEqual([])
        },
      )

      it.each([
        ['focus outside the panel as the range moved', 'docked beside the page', 1440, true],
        ['focus in the panel, put outside it since', 'docked beside the page', 1440, false],
        ['focus in the panel, put outside it since', 'a sheet', 900, false],
      ] as [string, string, number, boolean][])(
        'the top bar’s range drawn with %s, then Escape (%s): drill= out in place, and focus stays where it was put',
        async (_, __, width, before) => {
          viewport = width
          renderWithChat('/slos/slo-1', { slow: true })
          pickWithKeys(4)
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          if (before) act(() => elsewhere().focus())
          seriesWire.held = 'now-12h'
          act(() => setRange('now-12h', 'now'))
          expect(drillPanel()).toBeNull()
          if (!before) {
            await waitFor(() => expect(document.activeElement).toBe(document.body))
            act(() => elsewhere().focus())
          }
          act(() => esc())
          expect(search().get('drill')).toBeNull()
          act(() => letSeriesIn())
          await moment(250)
          expect(drillPanel()).toBeNull()
          expect(elsewhere()).toHaveFocus()
        },
      )

      it.each(widths)(
        'a link to the panel, its chart’s figures on their way as the page loads, then Escape (%s): no panel ever had focus, so focus stays on the page once they’re in',
        async (_, width) => {
          viewport = width
          seriesWire.held = 'now-30d'
          renderWithChat(drillUrl(local(15), local(15, 15)), { slow: true })
          expect(document.activeElement).toBe(document.body)
          act(() => esc())
          expect(search().get('drill')).toBeNull()
          act(() => letSeriesIn())
          await moment(250)
          expect(drillPanel()).toBeNull()
          expect(document.activeElement).toBe(document.body)
        },
      )

      // The page listens for the person moving on only while it holds back a panel that went (SloDetail's holding guard,
      // heldBack set as it went). A link to the panel loading is an open, not a panel held back: input from the person
      // while it loads changes nothing, and it opens with focus on its heading and its card kept in view, as an open does
      it.each([
        ['the wheel', () => fireEvent.wheel(document.body, { deltaY: -120 })],
        ['a key', () => fireEvent.keyDown(document.body, { key: 'ArrowUp', code: 'ArrowUp' })],
      ] as [string, () => void][])(
        'a link to the panel, its chart’s figures on their way as the page loads, then %s: it opens with focus on its heading and its card kept in view',
        async (_, input) => {
          seriesWire.held = 'now-30d'
          renderWithChat(drillUrl(local(15), local(15, 15)), { slow: true, page: <DockProvider inset={0}><SloDetail /></DockProvider> })
          expect(drillPanel()).toBeNull()
          act(() => input())
          const scrolled = vi.spyOn(Element.prototype, 'scrollIntoView')
          act(() => letSeriesIn())
          await waitFor(() => expect(drillPanel()).not.toBeNull())
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          await waitFor(() => expect(scrolled).toHaveBeenCalled())
          expect(scrolled.mock.contexts.at(-1)).toBe(errorsChart().closest('.rounded-token'))
        },
      )

      // As for the X, the page waits for the chart only while its figures are on their way: its read failed, before the
      // key or after it, the chart a later read brings in (the chart's own refresh, or Try again clicked) comes with no
      // close of its own, maybe long after, so the close sends no focus to the chart, with no ring and no scroll. Focus
      // a click put on a card's Try again is that card's own, which it hands to its chart as it comes in (the charts
      // nobody picks on too)
      it.each(
        widths.flatMap(([where, width]) => [
          ['Escape, then the chart’s read fails, then its own refresh brings it in', where, width, false],
          ['the chart’s read fails, then Escape, then a mouse click on Try again brings it in', where, width, true],
        ]) as [string, string, number, boolean][],
      )(
        'the top bar’s range drawn with focus in the panel, nothing taking it since, then %s (%s): drill= out in place, and focus stays on the page',
        async (_, __, width, failFirst) => {
          viewport = width
          const user = userEvent.setup()
          renderWithChat('/slos/slo-1', { slow: true })
          pickWithKeys(4)
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          seriesWire.held = 'now-12h'
          act(() => setRange('now-12h', 'now'))
          expect(drillPanel()).toBeNull()
          await waitFor(() => expect(document.activeElement).toBe(document.body))
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          const fails = () =>
            act(() => {
              seriesWire.failing = true
              seriesAgain()
            })
          if (failFirst) fails()
          act(() => esc())
          expect(search().get('drill')).toBeNull()
          expect(search().get('from')).toBe('now-12h')
          expect(action()).toBe('REPLACE')
          if (!failFirst) fails()
          const again = screen.getAllByRole('button', { name: 'Try again' })[0]!
          const againCard = again.closest('.rounded-token') as HTMLElement
          seriesWire.failing = false
          // The click puts focus on Try again, which its card hands to its own chart as that comes in
          if (failFirst) await user.click(again)
          act(() => letSeriesIn())
          await moment(250)
          expect(drillPanel()).toBeNull()
          expect(errorsChart()).toBeInTheDocument()
          if (failFirst) {
            const own = within(againCard).getByRole('img', { name: /^SLI of / })
            expect(own).toHaveFocus()
            expect(errorsChart().closest('.rounded-token')).not.toBe(againCard)
          } else expect(document.activeElement).toBe(document.body)
          expect(chartFocus(focus)).toEqual([])
        },
      )

      it('the top bar’s range drawn, the page’s More actions menu open, then Escape: the menu takes it and closes, drill= stays; the next Escape takes drill= out', async () => {
        const user = userEvent.setup()
        renderWithChat('/slos/slo-1', { slow: true })
        pickWithKeys(4)
        await waitFor(() => expect(drillHeading()).toHaveFocus())
        seriesWire.held = 'now-12h'
        act(() => setRange('now-12h', 'now'))
        act(() => screen.getByRole('button', { name: 'More actions' }).focus())
        await user.keyboard('{Enter}')
        expect(await screen.findByRole('menu')).toBeInTheDocument()
        await user.keyboard('{Escape}')
        expect(screen.queryByRole('menu')).not.toBeInTheDocument()
        expect(search().get('drill')).toBe('errors')
        await user.keyboard('{Escape}')
        expect(search().get('drill')).toBeNull()
        expect(search().get('from')).toBe('now-12h')
        act(() => letSeriesIn())
        expect(drillPanel()).toBeNull()
      })
    })

    describe('and the page itself on its way, the panel’s state not in yet', () => {
      // drill= is in the URL before the SLO page can have the panel at all: as a link to it loads, with the page's code
      // or the SLO's own read still on the wire, or Back to one with the router still drawing the page before. The app
      // holds the edge from the URL meanwhile, so the chat opened then closes the drill as its Close would, and the page
      // coming in has no panel to open over the chat
      const link = `${drillUrl(local(15), local(15, 15))}&from=now-24h&to=now`
      const ways = Object.keys(chatOpeners).flatMap(how => [
        [how, 'docked beside the page', 1440],
        [how, 'a sheet', 900],
      ]) as [string, string, number][]

      /** The SLO page as App.tsx has it, lazy: its code comes in when the test lets it. */
      function lazySloPage() {
        let letIn = () => {}
        const Page = lazy(
          () =>
            new Promise<{ default: typeof SloDetail }>(resolve => {
              letIn = () => resolve({ default: SloDetail })
            }),
        )
        return { Page, codeIn: () => act(async () => letIn()) }
      }
      /** The chat opened by `how`, at once, and where focus went from there; `seen` from then on. */
      async function openChat(how: string, user: ReturnType<typeof userEvent.setup>, seen: boolean[]) {
        const { ready, now } = chatOpeners[how]!
        await ready?.(user)
        moves = []
        act(() => now())
        expect(chatOpen()).toBe(true)
        expect(localStorage.getItem('agenttel_chat_open')).toBe('true')
        expect(question()).toHaveFocus()
        expect(moves).toEqual(straightToTheBox(how))
        seen.length = 0
      }
      /** The page is in: no panel, and the chat, open all the while, keeps its focus past its own 200 ms. */
      async function pageIn(how: string, seen: boolean[]) {
        expect(screen.queryByLabelText('Loading the SLO')).not.toBeInTheDocument()
        expect(errorsChart()).toBeInTheDocument()
        await moment(250)
        expect(drillPanel()).toBeNull()
        expect(chatOpen()).toBe(true)
        expect(seen).not.toContain(false)
        expect(localStorage.getItem('agenttel_chat_open')).toBe('true')
        expect(question()).toHaveFocus()
        expect(moves).toEqual(straightToTheBox(how))
      }
      /** drill= out of the link's entry in place, the rest of it kept: no entry pushed, none gone back. */
      function takenOutInPlace() {
        expect(path()).toBe('/slos/slo-1')
        expect(search().get('drill')).toBeNull()
        expect(search().get('dfrom')).toBeNull()
        expect(search().get('dto')).toBeNull()
        expect(search().get('from')).toBe('now-24h')
        expect(search().get('to')).toBe('now')
        expect(action()).toBe('REPLACE')
      }

      it.each(ways)(
        'the SLO’s own read on its way as a link to the panel loads, then %s: drill= leaves the link’s entry in place, and the page comes in %s with no panel, the chat open with focus in its box; Back leaves the page',
        async (how, _, width) => {
          viewport = width
          const user = userEvent.setup()
          const seen: boolean[] = []
          budgetWire.held = true
          renderWithChat(link, { slow: true, seen })
          expect(screen.getByLabelText('Loading the SLO')).toBeInTheDocument()
          expect(search().get('drill')).toBe('errors')
          await openChat(how, user, seen)
          takenOutInPlace()
          act(() => letBudgetIn())
          await pageIn(how, seen)
          takenOutInPlace()
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos')
        },
      )

      it.each(ways)(
        'the page’s code on its way as a link to the panel loads, then %s: drill= leaves the link’s entry in place, and the page comes in %s with no panel, the chat open with focus in its box; Back leaves the page',
        async (how, _, width) => {
          viewport = width
          const user = userEvent.setup()
          const seen: boolean[] = []
          const { Page, codeIn } = lazySloPage()
          renderWithChat(link, {
            slow: true,
            seen,
            page: (
              <Suspense fallback={<span>Loading...</span>}>
                <Page />
              </Suspense>
            ),
          })
          expect(screen.getByText('Loading...')).toBeInTheDocument()
          expect(search().get('drill')).toBe('errors')
          await openChat(how, user, seen)
          takenOutInPlace()
          await codeIn()
          await pageIn(how, seen)
          takenOutInPlace()
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos')
        },
      )

      it.each(ways)(
        'Back from the SLO list to a link’s entry, the page’s code still on its way so the router draws the list, then %s: drill= leaves that entry in place, and the page comes in %s with no panel; Back and Forward go where they went',
        async (how, _, width) => {
          viewport = width
          const user = userEvent.setup()
          const seen: boolean[] = []
          const { Page, codeIn } = lazySloPage()
          renderWithChat(link, {
            slow: true,
            seen,
            page: <Page />,
            entries: ['/slos', link, '/slos'],
            fallback: <span>Loading...</span>,
          })
          await act(async () => goBack())
          await landed()
          // The browser is on the link's entry; the router draws the list until the page's code is in
          expect(path()).toBe('/slos')
          await openChat(how, user, seen)
          await codeIn()
          takenOutInPlace()
          await pageIn(how, seen)
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos')
          await act(async () => goForward())
          await landed()
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('drill')).toBeNull()
          expect(drillPanel()).toBeNull()
          await act(async () => goForward())
          await landed()
          expect(path()).toBe('/slos')
        },
      )

      it('Back to a link’s entry, the page’s code in and its SLO’s read on its way, then Ctrl+Shift+C: drill= leaves that entry in place, and Forward and Back keep it out', async () => {
        const user = userEvent.setup()
        const seen: boolean[] = []
        budgetWire.held = true
        renderWithChat(link, { slow: true, seen, entries: ['/slos', link, '/slos'] })
        await act(async () => goBack())
        await landed()
        expect(screen.getByLabelText('Loading the SLO')).toBeInTheDocument()
        expect(search().get('drill')).toBe('errors')
        await openChat('Ctrl+Shift+C', user, seen)
        takenOutInPlace()
        act(() => letBudgetIn())
        await pageIn('Ctrl+Shift+C', seen)
        await act(async () => goForward())
        await landed()
        expect(path()).toBe('/slos')
        await act(async () => goBack())
        await landed()
        expect(path()).toBe('/slos/slo-1')
        expect(search().get('drill')).toBeNull()
        expect(search().get('from')).toBe('now-24h')
        expect(drillPanel()).toBeNull()
      })

      it.each(Object.keys(chatOpeners))(
        'a reload of the panel’s own entry, the SLO’s read on its way, then %s: back to the entry before, as its Close goes, the chat staying open; Forward opens the panel again',
        async how => {
          const user = userEvent.setup()
          const seen: boolean[] = []
          budgetWire.held = true
          const own: InitialEntry = { pathname: '/slos/slo-1', search: new URL(link, 'http://x').search, state: { [OPENED]: true } }
          renderWithChat(own, { slow: true, seen, entries: ['/slos', '/slos/slo-1?from=now-24h&to=now', own] })
          expect(search().get('drill')).toBe('errors')
          await openChat(how, user, seen)
          await landed()
          expect(action()).toBe('POP')
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('drill')).toBeNull()
          expect(search().get('from')).toBe('now-24h')
          act(() => letBudgetIn())
          await pageIn(how, seen)
          // The entry is there still, with the panel: Forward opens it, as after its own Close
          await act(async () => goForward())
          await landed()
          expect(search().get('drill')).toBe('errors')
          expect(drillPanel()).not.toBeNull()
          expect(chatOpen()).toBe(false)
          await act(async () => goBack())
          await landed()
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos')
        },
      )

      describe('and the page coming in before the router has drawn the chat’s close', () => {
        // The chat closes the drill on the entry the browser is on, and the router draws that a moment later: Back lands
        // a moment after it's asked for, and the drill taken out in place, or an entry Forward has landed on, is drawn in a
        // transition. The page coming in meanwhile (its SLO's own read, its code) draws on the location the router has,
        // drill= and all: the drill is shut there, so the page opens no panel over the chat
        const own = (): InitialEntry => ({ pathname: '/slos/slo-1', search: new URL(link, 'http://x').search, state: { [OPENED]: true } })
        /** The panel's own entry, as a reload of it has it, after the page it opened on and the SLO list. */
        const reloaded = () => ['/slos', '/slos/slo-1?from=now-24h&to=now', own()]
        /** No panel, and the chat as its opener left it: open, stored open, focus in its box, never closed since. */
        function chatKept(how: string, seen: boolean[]) {
          expect(drillPanel()).toBeNull()
          expect(chatOpen()).toBe(true)
          expect(seen).not.toContain(false)
          expect(localStorage.getItem('agenttel_chat_open')).toBe('true')
          expect(question()).toHaveFocus()
          expect(moves).toEqual(straightToTheBox(how))
        }
        /**
         * Back lands on the page the panel opened on (on the range `from`), as its Close goes; Forward to the panel's entry
         * opens it again.
         */
        async function backThenForward(how: string, seen: boolean[], from: string | null = 'now-24h') {
          await landed()
          expect(action()).toBe('POP')
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('drill')).toBeNull()
          expect(search().get('from')).toBe(from)
          await moment(250)
          chatKept(how, seen)
          await act(async () => goForward())
          await landed()
          expect(search().get('drill')).toBe('errors')
          expect(drillPanel()).not.toBeNull()
          expect(chatOpen()).toBe(false)
        }

        it.each(ways)(
          'a reload of the panel’s own entry, the SLO’s read on its way, then %s, and the read in before Back lands: the page comes in %s with no panel, the chat open with focus in its box; Back lands as its Close goes, and Forward opens the panel again',
          async (how, _, width) => {
            viewport = width
            const user = userEvent.setup()
            const seen: boolean[] = []
            budgetWire.held = true
            renderWithChat(own(), { slow: true, seen, entries: reloaded() })
            await openChat(how, user, seen)
            act(() => letBudgetIn())
            // In, on the panel's entry, Back still on its way
            expect(errorsChart()).toBeInTheDocument()
            expect(search().get('drill')).toBe('errors')
            chatKept(how, seen)
            await backThenForward(how, seen)
          },
        )

        it.each(ways)(
          'a reload of the panel’s own entry, the page’s code on its way, then %s, and the code in before Back lands: the page comes in %s with no panel, the chat open with focus in its box; Back lands as its Close goes, and Forward opens the panel again',
          async (how, _, width) => {
            viewport = width
            const user = userEvent.setup()
            const seen: boolean[] = []
            const { Page, codeIn } = lazySloPage()
            renderWithChat(own(), {
              slow: true,
              seen,
              entries: reloaded(),
              page: (
                <Suspense fallback={<span>Loading...</span>}>
                  <Page />
                </Suspense>
              ),
            })
            expect(screen.getByText('Loading...')).toBeInTheDocument()
            await openChat(how, user, seen)
            await codeIn()
            expect(errorsChart()).toBeInTheDocument()
            expect(search().get('drill')).toBe('errors')
            chatKept(how, seen)
            await backThenForward(how, seen)
          },
        )

        it.each(ways)(
          'a link to the panel, the SLO’s read on its way, then %s with the read in within the same task, before the router draws drill= taken out: the page comes in %s with no panel, drill= leaves the link’s entry in place, and Back leaves the page',
          async (how, _, width) => {
            viewport = width
            const user = userEvent.setup()
            const seen: boolean[] = []
            budgetWire.held = true
            renderWithChat(link, { slow: true, seen })
            const { ready, now } = chatOpeners[how]!
            await ready?.(user)
            moves = []
            seen.length = 0
            act(() => {
              now()
              letBudgetIn()
            })
            takenOutInPlace()
            chatKept(how, seen)
            await pageIn(how, seen)
            takenOutInPlace()
            await act(async () => goBack())
            await landed()
            expect(path()).toBe('/slos')
          },
        )

        it.each(ways)(
          'Forward from the SLO list to the panel’s own entry, the page’s code on its way so the router draws the list, then %s, and the code in before Back lands: the page comes in %s with no panel; Back lands on the list, and Forward opens the panel again',
          async (how, _, width) => {
            viewport = width
            const user = userEvent.setup()
            const seen: boolean[] = []
            const { Page, codeIn } = lazySloPage()
            renderWithChat(own(), {
              slow: true,
              seen,
              page: <Page />,
              entries: ['/slos', own()],
              index: 0,
              fallback: <span>Loading...</span>,
            })
            await act(async () => goForward())
            await landed()
            // The browser is on the panel's entry; the router draws the list until the page's code is in
            expect(path()).toBe('/slos')
            await openChat(how, user, seen)
            await codeIn()
            expect(path()).toBe('/slos/slo-1')
            expect(search().get('drill')).toBe('errors')
            expect(errorsChart()).toBeInTheDocument()
            chatKept(how, seen)
            await landed()
            expect(path()).toBe('/slos')
            await moment(250)
            chatKept(how, seen)
            await act(async () => goForward())
            await landed()
            expect(search().get('drill')).toBe('errors')
            expect(drillPanel()).not.toBeNull()
            expect(chatOpen()).toBe(false)
          },
        )

        it.each(ways)(
          'the panel closed by Back, then Forward to its entry and %s once Forward has landed, before the router draws it: the page draws it %s with no panel; Back lands as its Close goes, and Forward opens the panel again',
          async (how, _, width) => {
            viewport = width
            const user = userEvent.setup()
            const seen: boolean[] = []
            renderWithChat('/slos/slo-1', { slow: true, seen })
            pickWithKeys(4)
            await waitFor(() => expect(drillHeading()).toHaveFocus())
            await act(async () => goBack())
            await landed()
            expect(drillPanel()).toBeNull()
            // Gone as its Close goes: focus back on the chart (the sheet's own return comes a task later)
            await waitFor(() => expect(errorsChart()).toHaveFocus())
            const { ready, now } = chatOpeners[how]!
            await ready?.(user)
            moves = []
            await act(async () => {
              goForward()
              // Landed: the browser is on the panel's entry, which the router draws once this act lets it
              await land()
              seen.length = 0
              now()
            })
            expect(search().get('drill')).toBe('errors')
            chatKept(how, seen)
            await backThenForward(how, seen, null)
          },
        )

        describe('and Back landing before the router has drawn that entry at all', () => {
          // Back lands in milliseconds, and the router may not have drawn the entry it leaves by then: the page's code
          // still on its way, or Forward's own draw still to come. It hands back the location it had drawn, as it was,
          // and nothing renders. The close is over all the same: Forward to that entry later opens the panel, and a move
          // made there is made at once, on it
          /** Forward from the SLO list to the panel's own entry, the page's code held, and `how` there: Back lands first. */
          async function closedUndrawn(how: string, user: ReturnType<typeof userEvent.setup>, seen: boolean[]) {
            const { Page, codeIn } = lazySloPage()
            renderWithChat(own(), { slow: true, seen, page: <Page />, entries: ['/slos', own()], index: 0, fallback: <span>Loading...</span> })
            await act(async () => goForward())
            await landed()
            expect(path()).toBe('/slos')
            await openChat(how, user, seen)
            await landed()
            // Back on the list, which the router has drawn all the while
            expect(path()).toBe('/slos')
            await codeIn()
            await moment(250)
            expect(path()).toBe('/slos')
            chatKept(how, seen)
          }

          it.each(ways)(
            'Forward from the SLO list to the panel’s own entry, the page’s code on its way, then %s, and Back lands before the code is in: the chat stays open %s, and Forward later opens the panel and closes it',
            async (how, _, width) => {
              viewport = width
              const user = userEvent.setup()
              const seen: boolean[] = []
              await closedUndrawn(how, user, seen)
              await act(async () => goForward())
              await landed()
              expect(path()).toBe('/slos/slo-1')
              expect(search().get('drill')).toBe('errors')
              expect(drillPanel()).not.toBeNull()
              expect(chatOpen()).toBe(false)
              expect(localStorage.getItem('agenttel_chat_open')).toBe('false')
            },
          )

          it.each(ways)(
            'the panel closed by Back, then Forward to its entry and %s once Forward has landed, and Back landing before the router draws either: no panel %s, and Forward later opens it',
            async (how, _, width) => {
              viewport = width
              const user = userEvent.setup()
              const seen: boolean[] = []
              renderWithChat('/slos/slo-1', { slow: true, seen })
              pickWithKeys(4)
              await waitFor(() => expect(drillHeading()).toHaveFocus())
              await act(async () => goBack())
              await landed()
              expect(drillPanel()).toBeNull()
              await waitFor(() => expect(errorsChart()).toHaveFocus())
              const { ready, now } = chatOpeners[how]!
              await ready?.(user)
              moves = []
              // In one act, the router draws neither Forward nor Back
              await act(async () => {
                goForward()
                await land()
                seen.length = 0
                now()
                await land()
              })
              expect(path()).toBe('/slos/slo-1')
              expect(search().get('drill')).toBeNull()
              await moment(250)
              chatKept(how, seen)
              await act(async () => goForward())
              await landed()
              expect(search().get('drill')).toBe('errors')
              expect(drillPanel()).not.toBeNull()
              expect(chatOpen()).toBe(false)
            },
          )

          it.each([
            ['docked beside the page', 1440],
            ['a sheet', 900],
          ])(
            'after that, Forward to the panel’s entry, %s: the top bar’s range goes on that entry at once, and Back goes to the panel on the range before, then to the list as it was',
            async (_, width) => {
              viewport = width as number
              const user = userEvent.setup()
              const seen: boolean[] = []
              await closedUndrawn('Ctrl+Shift+C', user, seen)
              await act(async () => goForward())
              await landed()
              expect(drillPanel()).not.toBeNull()
              act(() => setRange('now-12h', 'now'))
              expect(path()).toBe('/slos/slo-1')
              expect(search().get('from')).toBe('now-12h')
              expect(search().get('drill')).toBe('errors')
              await act(async () => goBack())
              await landed()
              expect(path()).toBe('/slos/slo-1')
              expect(search().get('from')).toBe('now-24h')
              expect(search().get('drill')).toBe('errors')
              expect(drillPanel()).not.toBeNull()
              await act(async () => goBack())
              await landed()
              expect(path()).toBe('/slos')
              expect(search().toString()).toBe('')
            },
          )
        })
      })

      it.each([
        ['the sidebar’s Ask Agent', 'docked beside the page', 1440],
        ['the command palette’s Open Chat', 'docked beside the page', 1440],
        ['Ctrl+Shift+C', 'docked beside the page', 1440],
        ['the command palette’s Open Chat', 'a sheet', 900],
        ['Ctrl+Shift+C', 'a sheet', 900],
      ])(
        'the panel open, the browser on to another SLO’s link to its panel, the router still to draw it, then %s: the panel %s goes with its page, drill= leaves the new entry in place, and the chat stays open with focus in its box',
        async (how, _, width) => {
          viewport = width
          const user = userEvent.setup()
          const seen: boolean[] = []
          renderWithChat('/slos/slo-1', { slow: true, seen })
          pickWithKeys(4)
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          const { ready, now } = chatOpeners[how]!
          await ready?.(user)
          moves = []
          const there = link.replace('/slos/slo-1?', '/slos/slo-2?')
          act(() => {
            goTo(there)
            now()
          })
          seen.length = 0
          expect(drillPanel()).toBeNull()
          expect(chatOpen()).toBe(true)
          expect(path()).toBe('/slos/slo-2')
          expect(search().get('drill')).toBeNull()
          expect(search().get('from')).toBe('now-24h')
          expect(action()).toBe('REPLACE')
          await moment(250)
          expect(drillPanel()).toBeNull()
          expect(seen).not.toContain(false)
          expect(localStorage.getItem('agenttel_chat_open')).toBe('true')
          expect(question()).toHaveFocus()
          expect(moves).toEqual(straightToTheBox(how))
          // The entry before is the first SLO's, its panel's own: Back opens that panel, as Back to it always does
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('drill')).toBe('errors')
          expect(drillPanel()).not.toBeNull()
        },
      )

      // The URL says what's on screen. On an SLO page that can't show the drill-down a link names,
      // the chat's ways take drill= out too, and as the X takes it out of a link's entry: in place, a replace, so Back
      // never lands on that link again
      it.each(
        Object.keys(chatOpeners).flatMap(how => [
          [how, 'a chart the page doesn’t have', `${drillUrl(local(15), local(15, 15), 'slow')}&from=now-24h&to=now`],
          [how, 'a drill= it can’t read', '/slos/slo-1?drill=errors&dfrom=soon&from=now-24h&to=now'],
        ]),
      )(
        'a link to a drill-down the page can’t show, then %s (%s): drill= leaves the link’s entry in place, no entry pushed, and Back and Forward never land on that link again',
        async (how, _, dead) => {
          const user = userEvent.setup()
          const seen: boolean[] = []
          renderWithChat(dead, { slow: true, seen })
          expect(errorsChart()).toBeInTheDocument()
          await moment(250)
          expect(drillPanel()).toBeNull()
          expect(search().get('drill')).not.toBeNull()
          await openChat(how, user, seen)
          takenOutInPlace()
          expect(chatOpen()).toBe(true)
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos')
          await act(async () => goForward())
          await landed()
          expect(path()).toBe('/slos/slo-1')
          expect(search().get('drill')).toBeNull()
          expect(search().get('from')).toBe('now-24h')
          expect(drillPanel()).toBeNull()
        },
      )

      describe('and Escape there', () => {
        // Escape closes the drill as its X does, as the chat's ways do: drill= out of the link's entry in place (one
        // replace, the rest kept), or back one entry from the panel's own, and the page coming in has no panel to open.
        // Unless something nearer takes the key first
        const widths = [
          ['docked beside the page', 1440],
          ['a sheet', 900],
        ] as [string, number][]
        /** The page is in, with no panel, and the chat as it was: closed. */
        async function inWithNoPanel() {
          expect(errorsChart()).toBeInTheDocument()
          await moment(250)
          expect(drillPanel()).toBeNull()
          expect(chatOpen()).toBe(false)
        }

        it.each(widths)(
          'the SLO’s own read on its way as a link to the panel loads (%s): drill= leaves the link’s entry in place, the page comes in with no panel, and Back leaves the page',
          async (_, width) => {
            viewport = width
            budgetWire.held = true
            renderWithChat(link, { slow: true })
            expect(screen.getByLabelText('Loading the SLO')).toBeInTheDocument()
            act(() => esc())
            takenOutInPlace()
            act(() => letBudgetIn())
            await inWithNoPanel()
            takenOutInPlace()
            await act(async () => goBack())
            await landed()
            expect(path()).toBe('/slos')
          },
        )

        it.each(widths)(
          'the page’s code on its way as a link to the panel loads (%s): drill= leaves the link’s entry in place, the page comes in with no panel, and Back leaves the page',
          async (_, width) => {
            viewport = width
            const { Page, codeIn } = lazySloPage()
            renderWithChat(link, {
              slow: true,
              page: (
                <Suspense fallback={<span>Loading...</span>}>
                  <Page />
                </Suspense>
              ),
            })
            expect(screen.getByText('Loading...')).toBeInTheDocument()
            act(() => esc())
            takenOutInPlace()
            await codeIn()
            await inWithNoPanel()
            takenOutInPlace()
            await act(async () => goBack())
            await landed()
            expect(path()).toBe('/slos')
          },
        )

        it.each(widths)(
          'a reload of the panel’s own entry, the SLO’s read on its way (%s): back to the entry before, as its Close goes, a second Escape going back no second entry; Forward opens the panel again',
          async (_, width) => {
            viewport = width
            budgetWire.held = true
            const own: InitialEntry = { pathname: '/slos/slo-1', search: new URL(link, 'http://x').search, state: { [OPENED]: true } }
            renderWithChat(own, { slow: true, entries: ['/slos', '/slos/slo-1?from=now-24h&to=now', own] })
            act(() => esc())
            act(() => esc())
            await landed()
            expect(action()).toBe('POP')
            expect(path()).toBe('/slos/slo-1')
            expect(search().get('drill')).toBeNull()
            expect(search().get('from')).toBe('now-24h')
            act(() => letBudgetIn())
            await inWithNoPanel()
            await act(async () => goForward())
            await landed()
            expect(search().get('drill')).toBe('errors')
            expect(drillPanel()).not.toBeNull()
            await act(async () => goBack())
            await landed()
            await act(async () => goBack())
            await landed()
            expect(path()).toBe('/slos')
          },
        )

        it.each(widths)(
          'Back from the SLO list to a link’s entry, the page’s code on its way so the router draws the list (%s): drill= leaves that entry in place, the page comes in with no panel; Back and Forward go where they went',
          async (_, width) => {
            viewport = width
            const { Page, codeIn } = lazySloPage()
            renderWithChat(link, { slow: true, page: <Page />, entries: ['/slos', link, '/slos'], fallback: <span>Loading...</span> })
            await act(async () => goBack())
            await landed()
            expect(path()).toBe('/slos')
            act(() => esc())
            await codeIn()
            takenOutInPlace()
            await inWithNoPanel()
            await act(async () => goBack())
            await landed()
            expect(path()).toBe('/slos')
            await act(async () => goForward())
            await landed()
            expect(path()).toBe('/slos/slo-1')
            expect(search().get('drill')).toBeNull()
            expect(drillPanel()).toBeNull()
          },
        )

        it.each(widths)(
          'Forward from the SLO list to the panel’s own entry, the page’s code on its way so the router draws the list (%s): back to the list, as its Close goes, and Forward later opens the panel',
          async (_, width) => {
            viewport = width
            const { Page, codeIn } = lazySloPage()
            const own: InitialEntry = { pathname: '/slos/slo-1', search: new URL(link, 'http://x').search, state: { [OPENED]: true } }
            renderWithChat(own, { slow: true, page: <Page />, entries: ['/slos', own], index: 0, fallback: <span>Loading...</span> })
            await act(async () => goForward())
            await landed()
            expect(path()).toBe('/slos')
            act(() => esc())
            await landed()
            await codeIn()
            await moment(250)
            expect(path()).toBe('/slos')
            await act(async () => goForward())
            await landed()
            expect(search().get('drill')).toBe('errors')
            expect(drillPanel()).not.toBeNull()
          },
        )

        // Where no panel was ever drawn on the page, Escape leaves focus where it is, and the
        // page doesn't scroll: no focus() on the chart once the page is in. Focus on the sidebar's Services stands for
        // wherever the person has put it; on the page, nothing focused, is where a link loading leaves it, where a chart
        // owed focus would take it
        const noPanelYet: [string, (width: number) => Promise<void> | void][] = [
          [
            'a link to the panel loading, the SLO’s own read on its way',
            () => {
              budgetWire.held = true
              renderWithChat(link, { slow: true })
            },
          ],
          [
            'a link to the panel loading, the SLO in and its chart’s figures on their way',
            () => {
              seriesWire.held = 'now-24h'
              renderWithChat(link, { slow: true })
            },
          ],
          [
            'a reload of the panel’s own entry, the SLO’s read on its way',
            () => {
              budgetWire.held = true
              const own: InitialEntry = { pathname: '/slos/slo-1', search: new URL(link, 'http://x').search, state: { [OPENED]: true } }
              renderWithChat(own, { slow: true, entries: ['/slos', '/slos/slo-1?from=now-24h&to=now', own] })
            },
          ],
          [
            'Back from the SLO list to a link’s entry, the page’s code on its way',
            async () => {
              const { Page, codeIn } = lazySloPage()
              renderWithChat(link, { slow: true, page: <Page />, entries: ['/slos', link, '/slos'], fallback: <span>Loading...</span> })
              await act(async () => goBack())
              await landed()
              pendingCode = codeIn
            },
          ],
        ]
        let pendingCode: (() => Promise<void>) | null = null
        const focusedOn: [string, boolean][] = [
          ['focus on the sidebar’s Services', true],
          ['nothing focused', false],
        ]
        it.each(noPanelYet.flatMap(([how, start]) => focusedOn.flatMap(([on, services]) => widths.map(([where, width]) => [how, on, where, width, start, services] as const))))(
          '%s, %s, then Escape (%s): no panel ever drawn there, so focus stays where it is and no chart is told focus once the page is in',
          async (how, __, ___, width, start, onServices) => {
            viewport = width
            pendingCode = null
            await start(width)
            const services = screen.getByRole('link', { name: 'Services' })
            if (onServices) act(() => services.focus())
            else act(() => (document.activeElement as HTMLElement | null)?.blur())
            const focused = document.activeElement
            const focus = vi.spyOn(HTMLElement.prototype, 'focus')
            act(() => esc())
            // Back from the panel's own entry; a link's is changed in place
            await (how.startsWith('a reload') ? landed() : nothingToLand())
            expect(search().get('drill')).toBeNull()
            if (pendingCode) await pendingCode()
            act(() => letBudgetIn())
            act(() => letSeriesIn())
            await moment(250)
            expect(errorsChart()).toBeInTheDocument()
            expect(drillPanel()).toBeNull()
            expect(document.activeElement).toBe(focused)
            if (onServices) expect(services).toHaveFocus()
            expect(focus.mock.calls.filter((_c, i) => (focus.mock.contexts[i] as Element).matches('[role="application"]'))).toEqual([])
          },
        )

        // A reload of the panel's own entry whose chart's read fails: Escape goes back one
        // entry, as its X does, because the entry's history.state says it's the panel's own, and that survives a reload.
        // A link's entry, with no such mark, is taken out in place (below)
        it.each(widths)(
          'a reload of the panel’s own entry, its chart’s read failing, the page in (%s): Escape goes back one entry, and the chart read again opens no panel',
          async (_, width) => {
            viewport = width
            seriesWire.failing = true
            const own: InitialEntry = { pathname: '/slos/slo-1', search: new URL(link, 'http://x').search, state: { [OPENED]: true } }
            renderWithChat(own, { slow: true, entries: ['/slos', '/slos/slo-1?from=now-24h&to=now', own] })
            expect(screen.getAllByRole('button', { name: 'Try again' })[0]).toBeInTheDocument()
            await moment(250)
            expect(drillPanel()).toBeNull()
            expect(search().get('drill')).toBe('errors')
            act(() => esc())
            await landed()
            expect(action()).toBe('POP')
            expect(path()).toBe('/slos/slo-1')
            expect(search().get('drill')).toBeNull()
            expect(search().get('from')).toBe('now-24h')
            seriesWire.failing = false
            act(() => seriesAgain())
            await moment(250)
            expect(drillPanel()).toBeNull()
          },
        )

        it.each(widths)(
          'a link whose chart’s read failed, the page in (%s): Escape takes drill= out of the link’s entry in place',
          async (_, width) => {
            viewport = width
            seriesWire.failing = true
            renderWithChat(link, { slow: true })
            expect(screen.getAllByRole('button', { name: 'Try again' })[0]).toBeInTheDocument()
            await moment(250)
            act(() => esc())
            takenOutInPlace()
          },
        )

        // Escape means no drill-down once the page settles. With the panel drawn and the browser
        // gone on to another SLO's drill-down the router has still to draw, the panel takes the key and goes with its page,
        // and the drill that entry names closes too, as its X will close it once drawn: the chat's ways close it there
        const theirs = link.replace('/slos/slo-1?', '/slos/slo-2?')

        it.each(widths)(
          'the panel open, the browser on to another SLO’s link to its panel, the router still to draw it (%s): the panel goes with its page, drill= leaves the new entry in place, and that page comes in with no panel; Back opens the first one again',
          async (_, width) => {
            viewport = width
            renderWithChat('/slos/slo-1', { slow: true })
            pickWithKeys(4)
            await waitFor(() => expect(drillHeading()).toHaveFocus())
            act(() => {
              goTo(theirs)
              esc()
            })
            expect(path()).toBe('/slos/slo-2')
            expect(search().get('drill')).toBeNull()
            expect(search().get('from')).toBe('now-24h')
            expect(action()).toBe('REPLACE')
            await moment(250)
            expect(drillPanel()).toBeNull()
            expect(chatOpen()).toBe(false)
            // The entry before is the first SLO's, its panel's own: Back opens that panel, as Back to it always does
            await act(async () => goBack())
            await landed()
            expect(path()).toBe('/slos/slo-1')
            expect(search().get('drill')).toBe('errors')
            expect(drillPanel()).not.toBeNull()
          },
        )

        // Close, the X, does the same there, by a pointer or by a key: a close never ends with a
        // drill-down opening. Focus goes back to the chart as its X sends it, the ring as the close came; the page keeps
        // its charts' section for that SLO (its budget read), so that page's chart has it once in
        it.each(
          widths.flatMap(([where, width]) => [
            ['a mouse click on Close', where, width, false],
            ['Enter or Space on Close, a click with no pointer', where, width, true],
          ]) as [string, string, number, boolean][],
        )(
          'the panel open, the browser on to another SLO’s link to its panel, the router still to draw it, then %s (%s): drill= leaves the new entry in place, that page comes in with no panel, and focus on its chart, the ring as the close came',
          async (how, _, width, ring) => {
            viewport = width
            renderWithChat('/slos/slo-1', { slow: true })
            pickWithKeys(4)
            await waitFor(() => expect(drillHeading()).toHaveFocus())
            const close = within(drillPanel() as HTMLElement).getByRole('button', { name: 'Close' })
            const focus = vi.spyOn(HTMLElement.prototype, 'focus')
            act(() => {
              goTo(theirs)
              if (how === 'a mouse click on Close') fireEvent.click(close, { detail: 1 })
              else close.click()
            })
            expect(path()).toBe('/slos/slo-2')
            expect(search().get('drill')).toBeNull()
            expect(search().get('from')).toBe('now-24h')
            expect(action()).toBe('REPLACE')
            await moment(250)
            expect(drillPanel()).toBeNull()
            expect(chatOpen()).toBe(false)
            expect(path()).toBe('/slos/slo-2')
            expect(search().get('drill')).toBeNull()
            expect(errorsChart()).toHaveFocus()
            const told = focus.mock.calls.filter((_c, i) => (focus.mock.contexts[i] as Element).matches('[role="application"]'))
            expect(told).toEqual([[{ focusVisible: ring }]])
          },
        )

        // Focus was in the first SLO's panel as it closed, so it goes to the chart of the page that
        // settles, with the ring for a key's close, whether the page keeps its charts' section for that SLO (its budget
        // read, above) or draws it anew once that SLO's own read is in (here: that SLO never read in this page)
        it.each(
          widths.flatMap(([where, width]) => [
            ['Escape', where, width, true],
            ['Enter or Space on Close, a click with no pointer', where, width, true],
            ['a mouse click on Close', where, width, false],
          ]) as [string, string, number, boolean][],
        )(
          'the panel open, the browser on to another SLO’s link to its panel, its page to come in after that SLO’s own read, then %s (%s): drill= leaves the new entry in place, and focus on that page’s chart once it’s in, the ring as the close came',
          async (how, _, width, ring) => {
            viewport = width
            renderWithChat('/slos/slo-1', { slow: true })
            pickWithKeys(4)
            await waitFor(() => expect(drillHeading()).toHaveFocus())
            const close = within(drillPanel() as HTMLElement).getByRole('button', { name: 'Close' })
            budgetWire.heldId = 'slo-2'
            const focus = vi.spyOn(HTMLElement.prototype, 'focus')
            act(() => {
              goTo(theirs)
              if (how === 'Escape') esc()
              else if (how === 'a mouse click on Close') fireEvent.click(close, { detail: 1 })
              else close.click()
            })
            expect(path()).toBe('/slos/slo-2')
            expect(search().get('drill')).toBeNull()
            expect(action()).toBe('REPLACE')
            await moment(250)
            // Its page not in yet: nothing to give focus to
            expect(screen.getByLabelText('Loading the SLO')).toBeInTheDocument()
            expect(document.activeElement).toBe(document.body)
            act(() => letBudgetIn())
            await waitFor(() => expect(errorsChart()).toHaveFocus())
            expect(drillPanel()).toBeNull()
            expect(focus.mock.calls.filter((_c, i) => focus.mock.contexts[i] === errorsChart())).toEqual([[{ focusVisible: ring }]])
          },
        )

        // What stays: focus put somewhere else before the docked panel's close is left there, its page come in or not
        it('the panel open, the browser on to another SLO’s link, its page to come in after its own read, then a mouse click on Close, and focus put somewhere else before that page is in: it stays there', async () => {
          renderWithChat('/slos/slo-1', { slow: true })
          pickWithKeys(4)
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          budgetWire.heldId = 'slo-2'
          act(() => {
            goTo(theirs)
            fireEvent.click(within(drillPanel() as HTMLElement).getByRole('button', { name: 'Close' }), { detail: 1 })
          })
          await moment(250)
          const elsewhere = screen.getByRole('link', { name: 'Services' })
          act(() => elsewhere.focus())
          act(() => letBudgetIn())
          await moment(250)
          expect(errorsChart()).toBeInTheDocument()
          expect(elsewhere).toHaveFocus()
        })

        // And the panel held back after the top bar's range (its chart's figures on their way), the page's Escape the one
        // the URL's hold calls: it closes that entry's drill too, as the drawn panel's Escape does
        it.each(widths)(
          'the panel held back after the top bar’s range, the browser on to another SLO’s link to its panel, the router still to draw it, then Escape (%s): drill= leaves the new entry in place, and that page comes in with no panel',
          async (_, width) => {
            viewport = width
            renderWithChat('/slos/slo-1', { slow: true })
            pickWithKeys(4)
            await waitFor(() => expect(drillHeading()).toHaveFocus())
            seriesWire.held = 'now-12h'
            act(() => setRange('now-12h', 'now'))
            expect(drillPanel()).toBeNull()
            expect(search().get('drill')).toBe('errors')
            act(() => {
              goTo(theirs)
              esc()
            })
            expect(path()).toBe('/slos/slo-2')
            expect(search().get('drill')).toBeNull()
            expect(search().get('from')).toBe('now-24h')
            expect(action()).toBe('REPLACE')
            act(() => letSeriesIn())
            await moment(250)
            expect(drillPanel()).toBeNull()
            expect(chatOpen()).toBe(false)
          },
        )

        // An Escape that closes nothing moves no focus (a close moves focus only when focus was in a panel
        // that closed). The panel held back with focus fallen to the page, and Back to another SLO's entry with no drill=
        // in it, its budget already read so the page keeps its charts' section for it: Escape there has nothing to close,
        // and that page coming in gives its chart no focus, as with no Escape at all
        const plain = '/slos/slo-2?from=now-24h&to=now'
        /** The first SLO's panel held back after the top bar's range, focus fallen to the page, the other SLO's plain entry two back. */
        async function heldBackAfterPlain() {
          renderWithChat('/slos/slo-1', { slow: true, entries: ['/slos', plain, '/slos/slo-1'], index: 2 })
          pickWithKeys(4)
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          seriesWire.held = 'now-12h'
          act(() => setRange('now-12h', 'now'))
          expect(drillPanel()).toBeNull()
          await waitFor(() => expect(document.activeElement).toBe(document.body))
        }
        /** Each focus() a chart had, by what it was told. */
        const chartsTold = (spy: { mock: { calls: unknown[][]; contexts: unknown[] } }) =>
          spy.mock.calls.filter((_, i) => (spy.mock.contexts[i] as Element).matches('[role="application"]'))

        it.each(widths)(
          'the panel held back after the top bar’s range, focus fallen to the page, Back to another SLO’s entry with no drill= in it, the router still to draw it, then Escape (%s): nothing closed, the key not taken, and no chart given focus once that page is in',
          async (_, width) => {
            viewport = width
            await heldBackAfterPlain()
            const focus = vi.spyOn(HTMLElement.prototype, 'focus')
            let taken: boolean | null = null
            const escOnLanding = () => {
              window.removeEventListener('popstate', escOnLanding)
              taken = !esc()
            }
            window.addEventListener('popstate', escOnLanding)
            await act(async () => goBy(-3))
            await landed()
            await nothingToLand()
            act(() => letSeriesIn())
            await moment(250)
            expect(path()).toBe('/slos/slo-2')
            expect(search().get('drill')).toBeNull()
            expect(taken).toBe(false)
            expect(chartsTold(focus)).toEqual([])
            expect(document.activeElement).toBe(document.body)
          },
        )

        // What stays: with no Escape, that page coming in gives its chart no focus either
        it.each(widths)(
          'the panel held back after the top bar’s range, focus fallen to the page, then Back to another SLO’s entry with no drill= in it (%s): no chart given focus once that page is in',
          async (_, width) => {
            viewport = width
            await heldBackAfterPlain()
            const focus = vi.spyOn(HTMLElement.prototype, 'focus')
            await act(async () => goBy(-3))
            await landed()
            await nothingToLand()
            act(() => letSeriesIn())
            await moment(250)
            expect(path()).toBe('/slos/slo-2')
            expect(chartsTold(focus)).toEqual([])
            expect(document.activeElement).toBe(document.body)
          },
        )

        it.each(widths)(
          'the panel open on a link, Back to another SLO’s panel’s own entry, and Escape as Back lands, the router still to draw it (%s): back one entry from there, as its Close will go, and that page comes in with no panel; Forward later opens it',
          async (_, width) => {
            viewport = width
            const theirOwn: InitialEntry = { pathname: '/slos/slo-2', search: new URL(theirs, 'http://x').search, state: { [OPENED]: true } }
            renderWithChat(link, { slow: true, entries: ['/slos/slo-2?from=now-24h&to=now', theirOwn, link] })
            await waitFor(() => expect(drillPanel()).not.toBeNull())
            // The key comes as the browser lands, before the router draws where it landed
            const escOnLanding = () => {
              window.removeEventListener('popstate', escOnLanding)
              esc()
            }
            window.addEventListener('popstate', escOnLanding)
            await act(async () => goBack())
            await landed()
            // And the close's own Back
            await landed()
            expect(path()).toBe('/slos/slo-2')
            expect(search().get('drill')).toBeNull()
            expect(search().get('from')).toBe('now-24h')
            expect(action()).toBe('POP')
            await moment(250)
            expect(drillPanel()).toBeNull()
            await act(async () => goForward())
            await landed()
            expect(search().get('drill')).toBe('errors')
            expect(drillPanel()).not.toBeNull()
          },
        )

        it.each(widths)(
          'the panel open on a link, Back to another SLO’s panel’s own entry, and a mouse click on Close as Back lands, the router still to draw it (%s): back one entry from there, as its Close will go, and that page comes in with no panel',
          async (_, width) => {
            viewport = width
            const theirOwn: InitialEntry = { pathname: '/slos/slo-2', search: new URL(theirs, 'http://x').search, state: { [OPENED]: true } }
            renderWithChat(link, { slow: true, entries: ['/slos/slo-2?from=now-24h&to=now', theirOwn, link] })
            await waitFor(() => expect(drillPanel()).not.toBeNull())
            const close = within(drillPanel() as HTMLElement).getByRole('button', { name: 'Close' })
            const clickOnLanding = () => {
              window.removeEventListener('popstate', clickOnLanding)
              fireEvent.click(close, { detail: 1 })
            }
            window.addEventListener('popstate', clickOnLanding)
            await act(async () => goBack())
            await landed()
            await landed()
            expect(path()).toBe('/slos/slo-2')
            expect(search().get('drill')).toBeNull()
            expect(search().get('from')).toBe('now-24h')
            expect(action()).toBe('POP')
            await moment(250)
            expect(drillPanel()).toBeNull()
          },
        )

        // The page in, with no panel it can show for the link: Escape takes drill= out all the same, as the chat's ways
        // do (the URL says what's on screen), in place, so Back never lands on that link again
        it.each([
          ['a chart the page doesn’t have', `${drillUrl(local(15), local(15, 15), 'slow')}&from=now-24h&to=now`],
          ['a drill= it can’t read', '/slos/slo-1?drill=errors&dfrom=soon&from=now-24h&to=now'],
        ])(
          'a link to a drill-down the page can’t show (%s), the page in: drill= leaves the link’s entry in place, the key taken, and Back and Forward never land on that link again',
          async (_, dead) => {
            renderWithChat(dead, { slow: true })
            expect(errorsChart()).toBeInTheDocument()
            await moment(250)
            expect(drillPanel()).toBeNull()
            expect(search().get('drill')).not.toBeNull()
            let taken = false
            act(() => {
              taken = !esc()
            })
            expect(taken).toBe(true)
            takenOutInPlace()
            expect(chatOpen()).toBe(false)
            await act(async () => goBack())
            await landed()
            expect(path()).toBe('/slos')
            await act(async () => goForward())
            await landed()
            expect(path()).toBe('/slos/slo-1')
            expect(search().get('drill')).toBeNull()
            expect(search().get('from')).toBe('now-24h')
            expect(drillPanel()).toBeNull()
          },
        )

        it('a link whose chart’s read failed, the page in: drill= leaves the link’s entry in place, and the chart read again opens no panel', async () => {
          seriesWire.failing = true
          renderWithChat(link, { slow: true })
          const again = () => screen.getAllByRole('button', { name: 'Try again' })[0]!
          expect(again()).toBeInTheDocument()
          await moment(250)
          expect(drillPanel()).toBeNull()
          expect(search().get('drill')).toBe('errors')
          act(() => esc())
          takenOutInPlace()
          // Try again, and the read comes in
          fireEvent.click(again())
          expect(seriesRefetch).toHaveBeenCalled()
          seriesWire.failing = false
          act(() => seriesAgain())
          await inWithNoPanel()
          takenOutInPlace()
        })

        // What's nearer takes the key first, and the drill is left as it is: the next Escape, with nothing nearer, closes it
        /** A link to the panel loading, its SLO's own read on its way. */
        function loading(options: { more?: ReactNode } = {}) {
          budgetWire.held = true
          renderWithChat(link, { slow: true, ...options })
          expect(screen.getByLabelText('Loading the SLO')).toBeInTheDocument()
        }
        /** The next Escape closes the drill, and the page comes in with no panel. */
        async function nextEscapeCloses(user: ReturnType<typeof userEvent.setup>) {
          expect(search().get('drill')).toBe('errors')
          await user.keyboard('{Escape}')
          takenOutInPlace()
          act(() => letBudgetIn())
          await inWithNoPanel()
        }

        it('the command palette open: it takes Escape and closes, drill= stays', async () => {
          const user = userEvent.setup()
          loading()
          await user.keyboard('{Control>}k{/Control}')
          expect(paletteInput()).toHaveFocus()
          await user.keyboard('{Escape}')
          expect(screen.queryByPlaceholderText('Search pages, agents, services and SLOs…')).not.toBeInTheDocument()
          await nextEscapeCloses(user)
        })

        it('the top bar’s time control open: its popover takes Escape and closes, drill= stays', async () => {
          const user = userEvent.setup()
          loading({ more: <TimeControl /> })
          await user.click(screen.getByRole('button', { name: /^Time range: / }))
          expect(await screen.findByRole('group', { name: 'Presets' })).toBeInTheDocument()
          await user.keyboard('{Escape}')
          expect(screen.queryByRole('group', { name: 'Presets' })).not.toBeInTheDocument()
          await nextEscapeCloses(user)
        })

        it('focus in the toasts: they take Escape, drill= stays', async () => {
          const user = userEvent.setup()
          loading({ more: <Toasts /> })
          act(() => {
            toast('Link copied')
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
          expect(list).not.toHaveFocus()
          await nextEscapeCloses(user)
          act(() => {
            toast.dismiss()
          })
        })

        it('the chat open with focus in it, Back to a link’s entry with the page’s code on its way: the chat’s own Escape takes the key and closes it, drill= stays, and the page comes in with the panel', async () => {
          const user = userEvent.setup()
          const { Page, codeIn } = lazySloPage()
          renderWithChat(link, { slow: true, page: <Page />, entries: ['/slos', link, '/slos'], fallback: <span>Loading...</span>, chatEscape: true })
          await user.click(askAgent())
          await waitFor(() => expect(question()).toHaveFocus())
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos')
          expect(question()).toHaveFocus()
          act(() => esc())
          expect(chatOpen()).toBe(false)
          await codeIn()
          expect(search().get('drill')).toBe('errors')
          await waitFor(() => expect(drillPanel()).not.toBeNull())
        })

        it('the chat open with focus in it, Back to a link’s entry with its SLO’s read on its way: an Escape that ends an IME’s composition is the IME’s, the chat’s own Escape takes the next, drill= staying through both; the next Escape takes drill= out of that entry in place, and the page comes in with no panel', async () => {
          const user = userEvent.setup()
          budgetWire.held = true
          renderWithChat(link, { slow: true, entries: ['/slos', link, '/slos'], chatEscape: true })
          await user.click(askAgent())
          await waitFor(() => expect(question()).toHaveFocus())
          await act(async () => goBack())
          await landed()
          expect(screen.getByLabelText('Loading the SLO')).toBeInTheDocument()
          expect(search().get('drill')).toBe('errors')
          expect(chatOpen()).toBe(true)
          expect(question()).toHaveFocus()
          // WebKit's: the composition already ended as the key comes, only its keyCode says it was the IME's
          act(() => void key({ key: 'Escape', code: 'Escape', keyCode: 229 }))
          expect(chatOpen()).toBe(true)
          expect(search().get('drill')).toBe('errors')
          act(() => esc())
          expect(chatOpen()).toBe(false)
          expect(search().get('drill')).toBe('errors')
          expect(action()).toBe('POP')
          act(() => esc())
          takenOutInPlace()
          act(() => letBudgetIn())
          await inWithNoPanel()
          await act(async () => goBack())
          await landed()
          expect(path()).toBe('/slos')
        })
      })

      it('a page that keeps no drill-down, drill= in its URL all the same: the chat opens as it always has, and the URL stays as it is', async () => {
        const user = userEvent.setup()
        const list = `/slos?${new URLSearchParams({ drill: 'errors', dfrom: new Date(local(15)).toISOString(), dto: new Date(local(15, 15)).toISOString() })}`
        renderWithChat(list, { slow: true, entries: [list] })
        await user.click(askAgent())
        expect(chatOpen()).toBe(true)
        await waitFor(() => expect(question()).toHaveFocus())
        expect(path()).toBe('/slos')
        expect(search().get('drill')).toBe('errors')
        expect(action()).toBe('POP')
      })
    })

    // A close moves focus only when focus was in a panel that closed, with no exception. The docked
    // panel's Escape with focus anywhere else on the page closes it and leaves focus where it is, its ring as it was, with
    // no scroll: no focus() on anything, the chart told nothing. Focus already on the chart stays there. However the panel
    // came to be drawn: a link to it opened, a pick on the chart, or Back to its entry
    describe('the docked panel, and Escape with focus outside it', () => {
      const link = `${drillUrl(local(15), local(15, 15))}&from=now-24h&to=now`
      const drawn: [string, () => Promise<void>][] = [
        [
          'a link to it opened',
          async () => {
            renderWithChat(link, { slow: true })
            await waitFor(() => expect(drillHeading()).toHaveFocus())
          },
        ],
        [
          'picked on the chart',
          async () => {
            renderWithChat('/slos/slo-1', { slow: true })
            pickWithKeys(4)
            await waitFor(() => expect(drillHeading()).toHaveFocus())
          },
        ],
        [
          'Back to its entry',
          async () => {
            renderWithChat(link, { slow: true, entries: ['/slos', link, '/slos'] })
            await act(async () => goBack())
            await landed()
            await waitFor(() => expect(drillHeading()).toHaveFocus())
          },
        ],
      ]
      const outside: [string, () => HTMLElement | null][] = [
        ['the sidebar’s Services', () => screen.getByRole('link', { name: 'Services' })],
        ['the chart itself', () => errorsChart()],
        ['nothing, the page itself', () => null],
      ]
      /** Focus on `where`, outside the panel: the element, or the page with nothing focused. */
      const focusOn = (where: () => HTMLElement | null) => {
        const el = where()
        act(() => (el ? el.focus() : (document.activeElement as HTMLElement | null)?.blur()))
        expect(drillPanel()?.contains(document.activeElement)).toBe(false)
        return document.activeElement
      }
      const toldFocus = (spy: { mock: { contexts: unknown[] } }) => spy.mock.contexts as Element[]
      /** Back, as Escape closes the panel on its own entry; on a link's, drill= is out in place and nothing lands. */
      const escLands = (how: string) => (how === 'picked on the chart' ? landed() : nothingToLand())

      it.each(drawn.flatMap(([how, draw]) => outside.map(([on, where]) => [how, on, draw, where] as const)))(
        'the panel %s, focus on %s: Escape closes it, and focus stays where it is with no focus() and no scroll',
        async (how, _, draw, where) => {
          viewport = 1440
          await draw()
          expect(drillPanel()).toHaveAttribute('aria-label', expect.stringMatching(/^Errors, /))
          expect(screen.queryByRole('dialog', { name: /^Errors, / })).toBeNull()
          const focused = focusOn(where)
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          const scrolled = vi.spyOn(Element.prototype, 'scrollIntoView')
          const scrollTo = vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
          act(() => esc())
          expect(drillPanel()).toBeNull()
          await escLands(how)
          await moment(250)
          expect(search().get('drill')).toBeNull()
          expect(drillPanel()).toBeNull()
          expect(document.activeElement).toBe(focused)
          expect(toldFocus(focus)).toEqual([])
          expect(scrolled).not.toHaveBeenCalled()
          expect(scrollTo).not.toHaveBeenCalled()
        },
      )

      // Nor does it owe the chart focus for when it comes back: with the top bar's range on its way as Escape closes the
      // panel, the chart gives way to its placeholder and comes in on the new range, and focus is left where it was: the
      // close moved none, so it pays none. Focus on the chart itself stays with it as it reloads, on its placeholder and
      // then on the new chart, where an earlier version had it fall to the page
      it.each(outside.map(([on, where]) => [on, where] as const))(
        'the panel picked on the chart, focus on %s, the top bar’s range on its way as Escape closes it: once the chart is in, focus is where it was, on the chart kept across its reload',
        async (on, where) => {
          viewport = 1440
          renderWithChat('/slos/slo-1', { slow: true })
          pickWithKeys(4)
          await waitFor(() => expect(drillHeading()).toHaveFocus())
          const focused = focusOn(where)
          seriesWire.held = 'now-12h'
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          act(() => {
            setRange('now-12h', 'now')
            esc()
          })
          expect(drillPanel()).toBeNull()
          const standIn = document.querySelector('[role="img"][aria-busy="true"]')
          act(() => letSeriesIn())
          await nothingToLand()
          await moment(250)
          expect(errorsChart()).toBeInTheDocument()
          expect(search().get('from')).toBe('now-12h')
          expect(search().get('drill')).toBeNull()
          if (on === 'the chart itself') {
            // The chart gave way to its placeholder as the new range was read: that took focus, and gave it to the new chart
            expect(toldFocus(focus)).toEqual([standIn, errorsChart()])
            expect(focus.mock.calls.at(-1)).toEqual([{ preventScroll: true, focusVisible: true }])
            expect(errorsChart()).toHaveFocus()
          } else {
            expect(toldFocus(focus)).toEqual([])
            expect(document.activeElement).toBe(focused)
          }
        },
      )

      it('what stays: Escape with focus in the panel puts focus back on the chart, with the ring', async () => {
        viewport = 1440
        renderWithChat('/slos/slo-1', { slow: true })
        pickWithKeys(4)
        await waitFor(() => expect(drillHeading()).toHaveFocus())
        const focus = vi.spyOn(HTMLElement.prototype, 'focus')
        act(() => esc())
        expect(drillPanel()).toBeNull()
        expect(errorsChart()).toHaveFocus()
        expect(focus.mock.calls.filter((_c, i) => (focus.mock.contexts[i] as Element).matches('[role="application"]'))).toEqual([[{ focusVisible: true }]])
        await landed()
        expect(errorsChart()).toHaveFocus()
      })

      // A click on the panel's plain text, on no control, puts focus in the panel: on the panel itself,
      // or, for a click in its sections, on their scroller, so the keys that scroll move them, not the page behind it.
      // Escape then counts as from the panel: focus on the chart with the ring, a key's close. Before, the click left
      // focus on the page, and Escape moved none
      const clickedOn: [string, (panel: HTMLElement) => { text: HTMLElement; focused: HTMLElement }][] = [
        ['its eyebrow, the panel itself', panel => ({ text: within(panel).getByText(/^Errors · /), focused: panel })],
        [
          'its sections’ text, their scroller',
          panel => {
            const scroller = panel.querySelector<HTMLElement>('.overflow-y-auto') as HTMLElement
            // Words in the sections on no control and on nothing else that takes focus (a section's heading would)
            const text = [...scroller.querySelectorAll<HTMLElement>('p, span, li')].find(
              el => !!el.textContent?.trim() && el.closest('[tabindex], a, button, input') === scroller,
            ) as HTMLElement
            return { text, focused: scroller }
          },
        ],
      ]
      it.each(drawn.flatMap(([how, draw]) => clickedOn.map(([on, where]) => [how, on, draw, where] as const)))('the panel %s, a click on %s, then Escape: focus on the chart, with the ring', async (how, _, draw, where) => {
        viewport = 1440
        const user = userEvent.setup()
        await draw()
        const panel = drillPanel() as HTMLElement
        const { text, focused } = await waitFor(() => {
          const found = where(panel)
          expect(found.text).toBeTruthy()
          return found
        })
        await user.click(text)
        expect(focused).toHaveFocus()
        expect(focused).toHaveAttribute('tabindex', '-1')
        const focus = vi.spyOn(HTMLElement.prototype, 'focus')
        await user.keyboard('{Escape}')
        expect(drillPanel()).toBeNull()
        await escLands(how)
        await moment(250)
        expect(search().get('drill')).toBeNull()
        expect(errorsChart()).toHaveFocus()
        expect(focus.mock.calls.filter((_c, i) => (focus.mock.contexts[i] as Element).matches('[role="application"]'))).toEqual([[{ focusVisible: true }]])
      })
    })

    // The chart keeps focus across its own reload. With focus on it as the top bar's range moves, its
    // placeholder takes focus, with the new chart's name and aria-busy, and hands it on, with no scroll, to whatever takes
    // its place: the chart on the new range, or the failed state's Try again; the ring afterwards only if it showed
    // before. Focus moved elsewhere meanwhile stays there
    describe('the chart’s focus across its own reload', () => {
      /** The Errors chart focused by a key, or by the mouse (a press, then focus): the ring as a browser decides it. */
      function focusChart(by: 'a key' | 'the mouse') {
        modelFocusVisible()
        if (by === 'a key') fireEvent.keyDown(document.body, { key: 'Tab', code: 'Tab' })
        else fireEvent.mouseDown(document.body)
        act(() => errorsChart().focus())
        expect(errorsChart()).toHaveFocus()
        return { chart: errorsChart(), ring: by === 'a key' }
      }
      const standIn = () => document.querySelector<HTMLElement>('[role="img"][aria-busy="true"]')

      it.each(['a key', 'the mouse'] as const)(
        'the chart focused by %s, then the top bar’s range: its placeholder holds focus with the new chart’s name, then the chart on the new range takes it, the ring as it was',
        async by => {
          renderWithChat('/slos/slo-1', { slow: true })
          const { chart, ring } = focusChart(by)
          seriesWire.held = 'now-12h'
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          act(() => setRange('now-12h', 'now'))
          const held = standIn() as HTMLElement
          expect(held).toHaveFocus()
          // The name of the chart that's coming, on the new range, not the old chart's
          expect(held).toHaveAccessibleName(/^Errors of POST \/checkout availability, Last 12 hours\. /)
          const heldName = held.getAttribute('aria-label')
          expect(heldName).not.toBe(chart.getAttribute('aria-label'))
          expect(held).toHaveAttribute('aria-busy', 'true')
          expect(held).toHaveAttribute('tabindex', '-1')
          expect(held.matches(':focus-visible')).toBe(ring)
          act(() => letSeriesIn())
          await nothingToLand()
          await moment(250)
          expect(errorsChart()).toHaveFocus()
          expect(errorsChart()).not.toBe(chart)
          expect(errorsChart()).toHaveAttribute('aria-label', heldName)
          expect(errorsChart().matches(':focus-visible')).toBe(ring)
          expect(focus.mock.contexts).toEqual([held, errorsChart()])
          expect(focus.mock.calls).toEqual([
            [{ preventScroll: true, focusVisible: ring }],
            [{ preventScroll: true, focusVisible: ring }],
          ])
          expect(search().get('from')).toBe('now-12h')
        },
      )

      it.each(['a key', 'the mouse'] as const)(
        'the chart focused by %s, then the top bar’s range, and its read fails: Try again takes focus from the placeholder, the ring as it was',
        async by => {
          renderWithChat('/slos/slo-1', { slow: true })
          const { ring } = focusChart(by)
          seriesWire.held = 'now-12h'
          act(() => setRange('now-12h', 'now'))
          expect(standIn()).toHaveFocus()
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          act(() => {
            seriesWire.failing = true
            seriesAgain()
          })
          const errors = screen.getByRole('heading', { name: 'Errors' }).closest('.rounded-token') as HTMLElement
          const retry = within(errors).getByRole('button', { name: 'Try again' })
          expect(retry).toHaveFocus()
          expect(retry.matches(':focus-visible')).toBe(ring)
          expect(focus.mock.contexts).toEqual([retry])
          expect(focus.mock.calls).toEqual([[{ preventScroll: true, focusVisible: ring }]])
        },
      )

      // The card keeps focus across all its own states. (a) A chart whose read fails with no placeholder
      // between (here its refresh) hands focus to Try again; (b) Try again, pressed by Enter, Space or a click, hands it
      // through the placeholder to the chart a read brings in, or back to Try again when the read fails again
      const errorsRetry = () =>
        within(screen.getByRole('heading', { name: 'Errors' }).closest('.rounded-token') as HTMLElement).getByRole('button', { name: 'Try again' })
      /** The chart on the 12 hours, focused, then its refresh failing, so its card says so with Try again. */
      async function failsStraight(by: 'a key' | 'the mouse') {
        renderWithChat('/slos/slo-1', { slow: true })
        act(() => setRange('now-12h', 'now'))
        await nothingToLand()
        const { ring } = focusChart(by)
        const focus = vi.spyOn(HTMLElement.prototype, 'focus')
        act(() => {
          seriesWire.failing = true
          seriesAgain()
        })
        return { ring, focus }
      }

      it.each(['a key', 'the mouse'] as const)(
        '(a) the chart focused by %s, its read failing with no placeholder between: Try again takes focus, the ring as it was',
        async by => {
          const { ring, focus } = await failsStraight(by)
          expect(standIn()).toBeNull()
          expect(errorsRetry()).toHaveFocus()
          expect(errorsRetry().matches(':focus-visible')).toBe(ring)
          expect(focus.mock.contexts).toEqual([errorsRetry()])
          expect(focus.mock.calls).toEqual([[{ preventScroll: true, focusVisible: ring }]])
        },
      )

      const presses = [
        ['Enter', 'a key', (user: ReturnType<typeof userEvent.setup>) => user.keyboard('{Enter}')],
        ['Space', 'a key', (user: ReturnType<typeof userEvent.setup>) => user.keyboard(' ')],
        ['a click', 'the mouse', (user: ReturnType<typeof userEvent.setup>) => user.click(errorsRetry())],
      ] as const
      /** Try again's read: on the wire (the placeholder) until the test lets it in, or fails again. */
      const retryReads = () =>
        seriesRefetch.mockImplementationOnce(() => {
          seriesWire.failing = false
          seriesRead('now-12h')
        })

      it.each(presses)(
        '(b) Try again pressed by %s: its placeholder holds focus, then the chart a read brings in takes it, the ring as it was',
        async (_, by, press) => {
          const user = userEvent.setup()
          const { ring, focus } = await failsStraight(by)
          retryReads()
          // focus()'s calls from the press on
          focus.mockClear()
          await press(user)
          const held = standIn() as HTMLElement
          expect(held).toHaveFocus()
          expect(held).toHaveAccessibleName(/^Errors of POST \/checkout availability, Last 12 hours\. /)
          expect(held.matches(':focus-visible')).toBe(ring)
          act(() => letSeriesIn())
          expect(errorsChart()).toHaveFocus()
          expect(errorsChart().matches(':focus-visible')).toBe(ring)
          const card = focus.mock.calls.flatMap((call, i) => ((focus.mock.contexts[i] as Element).matches('button') ? [] : [[focus.mock.contexts[i], ...call]]))
          expect(card).toEqual([
            [held, { preventScroll: true, focusVisible: ring }],
            [errorsChart(), { preventScroll: true, focusVisible: ring }],
          ])
        },
      )

      it.each(presses)('(b) Try again pressed by %s, the read failing again: Try again takes focus back from the placeholder, the ring as it was', async (_, by, press) => {
        const user = userEvent.setup()
        const { ring, focus } = await failsStraight(by)
        retryReads()
        await press(user)
        expect(standIn()).toHaveFocus()
        // focus()'s calls from the read failing again on
        focus.mockClear()
        act(() => {
          seriesWire.failing = true
          seriesAgain()
        })
        expect(errorsRetry()).toHaveFocus()
        expect(errorsRetry().matches(':focus-visible')).toBe(ring)
        expect(focus.mock.contexts).toEqual([errorsRetry()])
        expect(focus.mock.calls).toEqual([[{ preventScroll: true, focusVisible: ring }]])
      })

      it('(b) Try again pressed, then focus moved to the sidebar’s Services before the chart is in: nothing moves', async () => {
        const user = userEvent.setup()
        const { focus } = await failsStraight('a key')
        retryReads()
        await user.keyboard('{Enter}')
        expect(standIn()).toHaveFocus()
        const services = screen.getByRole('link', { name: 'Services' })
        act(() => services.focus())
        // focus()'s calls from the chart's read on
        focus.mockClear()
        act(() => letSeriesIn())
        await moment(250)
        expect(errorsChart()).toBeInTheDocument()
        expect(services).toHaveFocus()
        expect(focus).not.toHaveBeenCalled()
      })

      it('has the design system’s ring on Try again', async () => {
        await failsStraight('a key')
        expect(errorsRetry()).toHaveClass('focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:outline-offset-2', 'focus-visible:outline-accent')
      })

      it.each([
        ['to the sidebar’s Services', () => screen.getByRole('link', { name: 'Services' }).focus()],
        ['to the page, a click on no control', () => (document.activeElement as HTMLElement).blur()],
      ])('the chart focused, then the top bar’s range, then focus moved %s before the chart is in: nothing moves', async (_, move) => {
        renderWithChat('/slos/slo-1', { slow: true })
        focusChart('a key')
        seriesWire.held = 'now-12h'
        act(() => setRange('now-12h', 'now'))
        expect(standIn()).toHaveFocus()
        act(() => move())
        const was = document.activeElement
        const focus = vi.spyOn(HTMLElement.prototype, 'focus')
        act(() => letSeriesIn())
        await nothingToLand()
        await moment(250)
        expect(errorsChart()).toBeInTheDocument()
        expect(document.activeElement).toBe(was)
        expect(focus).not.toHaveBeenCalled()
      })

      it('the top bar’s range with focus elsewhere: the placeholder takes none, and focus stays', async () => {
        renderWithChat('/slos/slo-1', { slow: true })
        const services = screen.getByRole('link', { name: 'Services' })
        act(() => services.focus())
        seriesWire.held = 'now-12h'
        const focus = vi.spyOn(HTMLElement.prototype, 'focus')
        act(() => setRange('now-12h', 'now'))
        expect(standIn()).toBeNull()
        act(() => letSeriesIn())
        await nothingToLand()
        await moment(250)
        expect(services).toHaveFocus()
        expect(focus).not.toHaveBeenCalled()
      })

      // A refresh nobody asked for keeps the failed state and Try again on screen, so a card whose read
      // keeps failing doesn't blink to loading every 30 s, and focus on Try again stays there: the page's own refetch, with
      // nobody touching anything, moves no focus. If it succeeds, the chart takes Try again's place and its focus, in place,
      // the ring as it was. The page's real read of its series (useSloSeries, its 30 s refetch), from api.getSloSeries
      describe('the page’s 30 s refetch, nobody touching anything', () => {
        /** The page on its series' real read, each read waiting on the wire until the test answers it. */
        async function failingPage() {
          vi.useFakeTimers({ now: AS_OF, toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
          seriesWire.real = true
          const answers: { fail: () => void; ok: () => void }[] = []
          const getSeries = vi.spyOn(api, 'getSloSeries').mockImplementation(
            () => new Promise((resolve, reject) => answers.push({ fail: () => reject(new Error('Server error')), ok: () => resolve(series) })),
          )
          renderPage()
          const answer = async (how: 'fail' | 'ok') => {
            await act(() => vi.advanceTimersByTimeAsync(10))
            const next = answers.shift()
            expect(next).toBeDefined()
            await act(async () => {
              if (how === 'fail') next!.fail()
              else next!.ok()
              await vi.advanceTimersByTimeAsync(10)
            })
          }
          await answer('fail')
          return { getSeries, answer }
        }
        const cardOf = (title: string) => screen.getByRole('heading', { name: title }).closest('.rounded-token') as HTMLElement
        // The placeholders in the cards on the series' read
        const busy = () => ['Availability (SLI)', 'Burn rate', 'Errors'].filter(title => cardOf(title).querySelector('[aria-busy="true"]')).length

        it.each([['Errors'], ['Availability (SLI)']])(
          'its read failing, focus on the %s card’s Try again: each refetch keeps the failed state and Try again, and no focus() is called',
          async title => {
            const { getSeries, answer } = await failingPage()
            const retry = within(cardOf(title)).getByRole('button', { name: 'Try again' })
            act(() => retry.focus())
            const focus = vi.spyOn(HTMLElement.prototype, 'focus')
            for (let i = 1; i <= 3; i++) {
              // The refetch on its way: still failed, the same Try again, with focus
              await act(() => vi.advanceTimersByTimeAsync(30_000))
              expect(getSeries).toHaveBeenCalledTimes(1 + i)
              expect(busy()).toBe(0)
              expect(within(cardOf(title)).getByRole('button', { name: 'Try again' })).toBe(retry)
              expect(retry).toHaveFocus()
              // And failing again
              await answer('fail')
              expect(busy()).toBe(0)
              expect(retry).toHaveFocus()
            }
            expect(focus).not.toHaveBeenCalled()
          },
        )

        it.each([
          ['Errors', /^Errors of /, 'application'],
          ['Availability (SLI)', /^SLI of /, 'img'],
        ] as const)('its read failing, focus on the %s card’s Try again by a key, then a refetch brings the chart in: it takes Try again’s focus, in place, with the ring', async (title, name, role) => {
          const { answer } = await failingPage()
          modelFocusVisible()
          fireEvent.keyDown(document.body, { key: 'Tab', code: 'Tab' })
          act(() => within(cardOf(title)).getByRole('button', { name: 'Try again' }).focus())
          await act(() => vi.advanceTimersByTimeAsync(30_000))
          expect(busy()).toBe(0)
          const focus = vi.spyOn(HTMLElement.prototype, 'focus')
          await answer('ok')
          const chart = within(cardOf(title)).getByRole(role, { name })
          expect(chart).toHaveFocus()
          expect(chart.matches(':focus-visible')).toBe(true)
          expect(focus.mock.contexts).toEqual([chart])
          expect(focus.mock.calls).toEqual([[{ preventScroll: true, focusVisible: true }]])
        })
      })

      // On the four cards whose chart nobody picks on (the SLI, Burn rate, p99 and Error budget left),
      // the chart takes focus from a script for the card's hand-off: Try again, pressed by a key or a click, hands focus
      // through the placeholder to the chart, with no scroll, the ring as it was. tabIndex -1, its own name, never a Tab
      // stop. A half hand-off (the placeholder announced, then focus lost to the page as the chart comes in) no longer
      // happens on any card. The Errors (or Slow requests) card is as it was (above)
      describe('on the cards whose chart nobody picks on', () => {
        type Card = { title: string; name: RegExp; latency: boolean; fail: () => void; retryReads: () => void; letIn: () => void }
        const series = (title: string, name: RegExp, latency = false): Card => ({
          title,
          name,
          latency,
          fail: () => {
            seriesWire.failing = true
          },
          // Try again's read on the wire (the placeholder) until the test lets it in
          retryReads: () =>
            seriesRefetch.mockImplementationOnce(() => {
              seriesWire.failing = false
              seriesRead('now-30d')
            }),
          letIn: () => letSeriesIn(),
        })
        const cards: Card[] = [
          series('Availability (SLI)', /^SLI of POST \/checkout availability, /),
          series('Burn rate', /^Burn rate of POST \/checkout availability, /),
          series('p99 latency', /^p99 of POST \/checkout latency, /, true),
          {
            title: 'Error budget left',
            name: /^Error budget left of POST \/checkout availability, 30-day window$/,
            latency: false,
            fail: () => {
              burnDownWire.failing = true
            },
            retryReads: () =>
              burnDownRefetch.mockImplementationOnce(() => {
                burnDownWire.failing = false
                burnDownWire.held = true
                burnDownRead()
              }),
            letIn: () => {
              burnDownWire.held = false
              burnDownRead()
            },
          },
        ]
        const cardOf = (title: string) => screen.getByRole('heading', { name: title }).closest('.rounded-token') as HTMLElement
        const presses = [
          ['Enter', true],
          ['a click', false],
        ] as const

        it.each(cards.flatMap(card => presses.map(([press, ring]) => [card.title, press, card, ring] as const)))(
          '%s: Try again pressed by %s hands focus through its placeholder to the chart, the ring as it was',
          async (_, press, card, ring) => {
            if (card.latency) budget = { ...budget, data: { ...budget.data, slo: latencySlo } }
            card.fail()
            const user = userEvent.setup()
            modelFocusVisible()
            renderWithChat('/slos/slo-1', { slow: true })
            const retry = within(cardOf(card.title)).getByRole('button', { name: 'Try again' })
            card.retryReads()
            const focus = vi.spyOn(HTMLElement.prototype, 'focus')
            if (press === 'Enter') {
              fireEvent.keyDown(document.body, { key: 'Tab', code: 'Tab' })
              act(() => retry.focus())
              await user.keyboard('{Enter}')
            } else await user.click(retry)
            const held = cardOf(card.title).querySelector<HTMLElement>('[role="img"][aria-busy="true"]') as HTMLElement
            expect(held).toHaveFocus()
            expect(held).toHaveAccessibleName(card.name)
            expect(held.matches(':focus-visible')).toBe(ring)
            act(() => card.letIn())
            const chart = within(cardOf(card.title)).getByRole('img', { name: card.name })
            expect(chart).toHaveFocus()
            expect(chart.matches(':focus-visible')).toBe(ring)
            // Its own name, outside the Tab order
            expect(chart).toHaveAttribute('tabindex', '-1')
            expect(chart).not.toHaveAttribute('aria-busy')
            const told = focus.mock.calls.flatMap((call, i) => ((focus.mock.contexts[i] as Element).matches('button') ? [] : [[focus.mock.contexts[i], ...call]]))
            expect(told).toEqual([
              [held, { preventScroll: true, focusVisible: ring }],
              [chart, { preventScroll: true, focusVisible: ring }],
            ])
          },
        )

        it.each([
          ['an SLO of availability', false],
          ['an SLO of latency', true],
        ] as const)('%s: the Tab walk through the page never stops on those charts, and still stops on the one a reader picks on', async (_, latency) => {
          if (latency) budget = { ...budget, data: { ...budget.data, slo: latencySlo } }
          const user = userEvent.setup()
          renderWithChat('/slos/slo-1', { slow: true })
          const others = (latency ? [/^SLI of /, /^p99 of /] : [/^SLI of /, /^Burn rate of /]).concat([/^Error budget left of /]).map(name => screen.getByRole('img', { name }))
          for (const chart of others) {
            expect(chart).toHaveAttribute('tabindex', '-1')
            expect(chart).toHaveClass('focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:outline-offset-2', 'focus-visible:outline-accent')
          }
          const seen = new Set<Element | null>()
          for (let i = 0; i < 60; i++) {
            await user.tab()
            seen.add(document.activeElement)
          }
          for (const chart of others) expect(seen.has(chart)).toBe(false)
          expect(seen.has(screen.getByRole('application', { name: latency ? /^Slow requests of / : /^Errors of / }))).toBe(true)
        })
      })
    })
  })
})
