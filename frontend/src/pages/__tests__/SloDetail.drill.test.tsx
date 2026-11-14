import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useEffect, useRef, type CSSProperties } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { api, type SloAgentInsights, type SloBudgetInfo, type SloInfo, type SloSeries } from '@/api/client'
import { WriteAccessProvider } from '@/ui'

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

vi.mock('@/hooks/useSlos', () => ({
  useSloBudget: () => budget,
  useSloStatusHistory: () => ({ data: undefined, isLoading: true, isError: false, refetch: vi.fn() }),
  useSloStatusHistoryInRange: () => ({ data: undefined, isLoading: true, isError: false, refetch: vi.fn() }),
  useSloSeries: (_id: string, _range: unknown, options?: { frozen?: boolean }) => {
    seriesAsked(options)
    return { data: series, isLoading: false, error: null, refetch: vi.fn(), dataUpdatedAt: AS_OF }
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
const { toastDone, toastFailed, copyText } = vi.hoisted(() => ({ toastDone: vi.fn(), toastFailed: vi.fn(), copyText: vi.fn() }))
vi.mock('@/ui/toast', async importOriginal => ({ ...(await importOriginal<typeof import('@/ui/toast')>()), toastDone, toastFailed }))
vi.mock('@/lib/clipboard', async importOriginal => ({ ...(await importOriginal<typeof import('@/lib/clipboard')>()), copyText }))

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

function Where() {
  const { search } = useLocation()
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
  toastDone.mockClear()
  toastFailed.mockClear()
  copyText.mockReset()
})
afterEach(() => {
  window.matchMedia = realMatchMedia
  vi.useRealTimers()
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
    const panel = screen.getByRole('complementary', { name: 'Errors, 12 Nov 15:00 – 15:15' })
    expect(within(panel).getByText('Errors · POST /checkout availability')).toBeInTheDocument()
    expect(within(panel).getByRole('heading', { level: 2, name: '12 Nov 15:00 – 15:15' })).toHaveFocus()
    expect(search().get('drill')).toBe('errors')
    expect(Date.parse(search().get('dfrom') as string)).toBe(local(15))
    expect(Date.parse(search().get('dto') as string)).toBe(local(15, 15))
    // The page narrows: its charts go to one column, and the chart holds still
    expect(container.querySelector('.grid.lg\\:grid-cols-2')).toBeNull()
    expect(seriesAsked).toHaveBeenLastCalledWith({ frozen: true })
  })

  it('draws the pick as a band on every chart that shares the time axis, never on Error budget left', () => {
    renderPage()
    pickWithKeys(4)
    for (const name of [/^SLI of /, /^Burn rate of /, /^Errors of /]) {
      expect(bandLeft(figure(name)), String(name)).toBe(xAt(local(15)))
    }
    expect(band(figure(/^Error budget left of /))).toBeNull()
  })

  it('the chart’s live region reads the bucket and its errors', () => {
    renderPage()
    const chart = errorsChart()
    act(() => chart.focus())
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
    expect(within(panel).getByRole('button', { name: 'Earlier' })).toBeDisabled()
  })

  it('the last bucket reads in progress, and Later is off on it', () => {
    renderPage()
    pickWithKeys(0)
    const panel = screen.getByRole('complementary', { name: 'Errors, 12 Nov 16:00 – 16:15 · in progress' })
    expect(within(panel).getByRole('heading', { level: 2 })).toHaveTextContent('12 Nov 16:00 – 16:15 · in progress')
    expect(within(panel).getByRole('button', { name: 'Later' })).toBeDisabled()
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
    expect(Date.parse(search().get('from') as string)).toBe(local(14, 15))
    expect(Date.parse(search().get('to') as string)).toBe(local(15))
    expect(search().get('drill')).toBeNull()
  })

  it('Copy link copies the page with its range pinned where the chart read it', async () => {
    const user = userEvent.setup()
    copyText.mockResolvedValue(true)
    renderPage('/slos/slo-1?from=now-2h')
    pickWithKeys(4)
    await user.click(screen.getByRole('button', { name: 'Copy link' }))
    await waitFor(() => expect(toastDone).toHaveBeenCalledWith('Link copied'))
    const link = new URL(copyText.mock.calls[0]?.[0] as string)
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
    const sheet = await screen.findByRole('dialog', { name: 'Errors, 12 Nov 15:00 – 15:15' })
    expect(within(sheet).getByRole('heading', { level: 2 })).toHaveFocus()
    expect(screen.queryByRole('complementary')).not.toBeInTheDocument()
    expect(container.querySelector('.grid.lg\\:grid-cols-2')).not.toBeNull()
    expect(seriesAsked).toHaveBeenLastCalledWith({ frozen: true })
  })

  it('a link opens the panel once the chart is in', () => {
    renderPage(drillUrl(local(14, 15), local(15)))
    expect(screen.getByRole('complementary', { name: 'Errors, 12 Nov 14:15 – 15:00 · 45 min' })).toBeInTheDocument()
    expect(bandLeft(figure(/^Burn rate of /))).toBe(xAt(local(14, 15)))
  })

  describe('a latency SLO', () => {
    beforeEach(() => {
      budget = { ...budget, data: { ...budget.data, slo: latencySlo } }
    })

    it('opens its Slow requests panel, with the band on p99 too', () => {
      renderPage(drillUrl(local(15), local(15, 15), 'slow'))
      expect(screen.getByRole('complementary', { name: 'Slow requests, 12 Nov 15:00 – 15:15' })).toBeInTheDocument()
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
