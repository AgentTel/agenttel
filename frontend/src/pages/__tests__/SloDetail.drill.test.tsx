import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useEffect, useRef, useSyncExternalStore, type CSSProperties } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { api, type SloAgentInsights, type SloBudgetInfo, type SloInfo, type SloSeries } from '@/api/client'
import { WriteAccessProvider } from '@/ui'
import { stubApi, type ApiStub } from '@/test/apiStub'
import { breakdown, newestErrors, requestPage, serveDrill } from '@/test/drillFixtures'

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
// placeholder until the test lets it in. Or have the series come in again, the same figures: the page draws again
const seriesWire = { held: null as string | null, reads: 0, listeners: new Set<() => void>() }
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

import { SloDetail } from '../SloDetail'

// The window: wide enough to dock the panel, or not; a mouse, or a touch screen
let viewport = 1440
let coarse = false
const realMatchMedia = window.matchMedia

// The browser's Back
let goBack = () => {}
function Where() {
  const { search } = useLocation()
  const navigate = useNavigate()
  goBack = () => navigate(-1)
  return <span data-testid="search">{search}</span>
}
const search = () => new URLSearchParams(screen.getByTestId('search').textContent ?? '')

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
