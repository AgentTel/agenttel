import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { TimeRangeProvider } from '@/contexts/TimeRangeContext'
import { TimeControl } from '@/ui/TimeControl'
import { tracePollMs } from '@/hooks/useTraces'
import { DAY, HOUR } from '@/lib/time-range'
import { Traces } from '../Traces'
import { tracesLink } from '../Services'

// The page against the real hooks and API client: only fetch is stubbed, so these read
// the requests the server would get.

const span = (traceId: string, service: string) => ({
  id: `${traceId}-span`,
  span_id: `${traceId}-span`,
  trace_id: traceId,
  service_name: service,
  operation_name: 'GET /x',
  status_code: 2,
  is_error: true,
  duration_ms: 1500,
  start_time: '2026-10-29T14:00:00Z',
})

const SPANS = [span('checkouttrace', 'checkout'), span('accountstrace', 'accounts')]

let requests: URL[]
let refuse: string | null
let noSpans: boolean
let down: boolean
let traceRows: unknown[]

function answer(url: URL) {
  if (url.pathname === '/api/services') return [{ name: 'checkout' }, { name: 'accounts' }]
  if (url.pathname === '/api/traces') return traceRows
  if (noSpans) return []
  const service = url.searchParams.get('service_name')
  return SPANS.filter(s => !service || s.service_name === service)
}

function Where() {
  const { pathname, search } = useLocation()
  return <output data-testid="where">{pathname + search}</output>
}

function renderAt(url: string) {
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter initialEntries={[url]}>
        <TimeRangeProvider>
          <TimeControl />
          <Traces />
          <Where />
        </TimeRangeProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const where = () => screen.getByTestId('where').textContent
const trigger = () => screen.getByRole('button', { name: /^Time range:/ })
const tab = (name: RegExp) => screen.getByRole('tab', { name })
const lastRequest = (path: string) => requests.filter(u => u.pathname === path).at(-1)

/** Waits for the page to have asked `path` for this, and returns all it asked. */
async function asked(path: string, params: Record<string, string>) {
  await waitFor(() => {
    const seen = lastRequest(path)
    expect(seen, path).toBeDefined()
    expect(Object.fromEntries(seen!.searchParams)).toMatchObject(params)
  })
  return Object.fromEntries(lastRequest(path)!.searchParams)
}

beforeEach(() => {
  requests = []
  refuse = null
  noSpans = false
  down = false
  traceRows = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: string) => {
      const url = new URL(input, 'http://test')
      requests.push(url)
      if (refuse && url.pathname.startsWith('/api/traces')) {
        return { ok: false, status: 422, json: async () => (refuse?.startsWith('Query') ? { data: null, error: refuse } : { detail: refuse }) }
      }
      if (down && url.pathname.startsWith('/api/traces')) {
        return { ok: false, status: 503, json: async () => ({ data: null, error: 'down' }) }
      }
      return { ok: true, status: 200, json: async () => ({ data: answer(url), error: null }) }
    }),
  )
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('Traces time range', () => {
  it('opens at the last hour on every tab, with a clean URL', async () => {
    renderAt('/traces')
    expect(trigger()).toHaveAccessibleName('Time range: Last 1 hour, live')
    const range = { from: 'now-1h', to: 'now' }
    await asked('/api/traces', range)
    await asked('/api/traces/slow', range)
    await asked('/api/traces/errors', range)
    expect(where()).toBe('/traces')
  })

  it('keeps a chosen range in the URL and asks for it', async () => {
    renderAt('/traces')
    await userEvent.click(trigger())
    await userEvent.click(screen.getByRole('button', { name: /Last 24 hours/ }))
    const range = { from: 'now-24h', to: 'now' }
    await asked('/api/traces', range)
    await asked('/api/traces/slow', range)
    await asked('/api/traces/errors', range)
    expect(where()).toBe('/traces?from=now-24h&to=now')
  })

  it('reads the range from a reload or a shared link, and the page keeps it as filters change', async () => {
    renderAt('/traces?from=now-6h&to=now&tab=errors&service=accounts')
    expect(trigger()).toHaveAccessibleName('Time range: Last 6 hours, live')
    await asked('/api/traces/errors', { from: 'now-6h', to: 'now', service_name: 'accounts' })
    await userEvent.click(tab(/All Traces/))
    await userEvent.selectOptions(await screen.findByRole('combobox'), 'All services')
    await waitFor(() => expect(where()).toBe('/traces?from=now-6h&to=now'))
    expect(trigger()).toHaveAccessibleName('Time range: Last 6 hours, live')
  })

  it('keeps a paused range as it is', async () => {
    const from = '2026-10-29T10:00:00.000Z'
    const to = '2026-10-29T11:00:00.000Z'
    renderAt(`/traces?from=${from}&to=${to}`)
    await asked('/api/traces/slow', { from, to })
    expect(new URLSearchParams(where()!.split('?')[1]).get('from')).toBe(from)
  })

  it('offers only ranges the server can look up', async () => {
    renderAt('/traces')
    await userEvent.click(trigger())
    expect(screen.getByRole('button', { name: /Last 7 days/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Last 30 days/ })).toBeNull()
    expect(screen.queryByRole('button', { name: /Last 90 days/ })).toBeNull()
  })

  it('says why a typed range over 7 days has no answer', async () => {
    refuse = 'Traces can be listed over at most 7 days.'
    renderAt('/traces?from=now-30d&to=now')
    expect(await screen.findByText('Failed to load traces')).toBeInTheDocument()
    expect(screen.getByText('Traces can be listed over at most 7 days.')).toBeInTheDocument()
  })

  it('names the range when it has nothing to show, rather than implying no data was ever sent', async () => {
    noSpans = true
    renderAt('/traces')
    expect(await screen.findByText(/Nothing in this range: Last 1 hour\. Try a longer range\./)).toBeInTheDocument()
    await userEvent.click(tab(/Slow Traces/))
    expect(await screen.findByText(/Nothing over 1 s in this range: Last 1 hour\./)).toBeInTheDocument()
    await userEvent.click(tab(/Error Traces/))
    expect(await screen.findByText(/No error spans in this range: Last 1 hour\./)).toBeInTheDocument()
  })
})

describe('Traces reads', () => {
  const LISTS = ['/api/traces', '/api/traces/slow', '/api/traces/errors']
  const counts = () => LISTS.map(path => requests.filter(u => u.pathname === path).length)

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('reads every list once for its badge, then polls only the open tab', async () => {
    renderAt('/traces')
    await vi.advanceTimersByTimeAsync(0)
    expect(counts()).toEqual([1, 1, 1])
    await vi.advanceTimersByTimeAsync(45_000)
    expect(counts()).toEqual([4, 1, 1])
  })

  it('reads a tab again when it opens, then polls that one instead', async () => {
    renderAt('/traces')
    await vi.advanceTimersByTimeAsync(20_000)
    expect(counts()).toEqual([2, 1, 1])
    fireEvent.click(tab(/Error Traces/))
    await vi.advanceTimersByTimeAsync(0)
    expect(counts()).toEqual([2, 1, 2])
    await vi.advanceTimersByTimeAsync(30_000)
    expect(counts()).toEqual([2, 1, 4])
  })

  it('polls a range of a day or more once a minute', async () => {
    renderAt('/traces?from=now-7d&to=now')
    await vi.advanceTimersByTimeAsync(59_000)
    expect(counts()).toEqual([1, 1, 1])
    await vi.advanceTimersByTimeAsync(2_000)
    expect(counts()).toEqual([2, 1, 1])
  })

  it('never polls a paused range', async () => {
    const at = new Date(Date.now() - HOUR).toISOString()
    renderAt(`/traces?from=${at}&to=${new Date(Date.now() - 1000).toISOString()}`)
    await vi.advanceTimersByTimeAsync(120_000)
    expect(counts()).toEqual([1, 1, 1])
  })

  it("doesn't ask again for what the server refused, until Retry", async () => {
    refuse = 'Traces can be listed over at most 7 days.'
    renderAt('/traces?from=now-30d&to=now')
    await vi.advanceTimersByTimeAsync(0)
    expect(screen.getByText('Traces can be listed over at most 7 days.')).toBeInTheDocument()
    await vi.advanceTimersByTimeAsync(120_000)
    expect(counts()).toEqual([1, 1, 1])
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await vi.advanceTimersByTimeAsync(0)
    expect(counts()).toEqual([2, 1, 1])
  })

  it('keeps the rows when a poll is refused, says so, and keeps polling', async () => {
    renderAt('/traces?tab=errors')
    await vi.advanceTimersByTimeAsync(0)
    expect(screen.getByText(/^checkouttrace/)).toBeInTheDocument()
    refuse = 'Query too expensive for the telemetry store; narrow the time range or filters'
    await vi.advanceTimersByTimeAsync(16_000)
    expect(screen.getByText(`Couldn't refresh, showing the last list: ${refuse}`)).toBeInTheDocument()
    expect(screen.getByText(/^checkouttrace/)).toBeInTheDocument()
    expect(screen.queryByText('Failed to load traces')).toBeNull()
    refuse = null
    await vi.advanceTimersByTimeAsync(15_000)
    expect(screen.queryByText(/Couldn't refresh/)).toBeNull()
    expect(counts()[2]).toBe(3)
  })

  it('still retries an answer that may change', async () => {
    down = true
    renderAt('/traces')
    // The client's own retries of a 5xx, then the query's
    await vi.advanceTimersByTimeAsync(60_000)
    expect(counts()[0]).toBeGreaterThan(3)
  })

  it('knows how often to read', () => {
    expect(tracePollMs(HOUR, true)).toBe(15_000)
    expect(tracePollMs(DAY - 1, true)).toBe(15_000)
    expect(tracePollMs(DAY, true)).toBe(60_000)
    expect(tracePollMs(7 * DAY, true)).toBe(60_000)
    expect(tracePollMs(HOUR, false)).toBe(false)
  })
})

describe('A typed range on Traces', () => {
  const type = async (text: string) => {
    await userEvent.click(trigger())
    await userEvent.type(screen.getByRole('textbox', { name: 'Type a range' }), `${text}{Enter}`)
  }

  it('over 7 days is refused in the control, and never asked for', async () => {
    renderAt('/traces')
    await type('30d')
    expect(screen.getByRole('alert')).toHaveTextContent('This page covers at most 7 days.')
    expect(where()).toBe('/traces')
    expect(requests.some(u => u.searchParams.get('from') === 'now-30d')).toBe(false)
  })

  it('of exactly 7 days is taken', async () => {
    renderAt('/traces')
    await type('7d')
    expect(where()).toBe('/traces?from=now-7d&to=now')
  })
})

describe('A link to a service\'s traces', () => {
  const NOW_AT = new Date('2026-10-29T14:00:00Z')
  const link = (search: string) => {
    const [path, query] = tracesLink('a b', new URLSearchParams(search), NOW_AT).split('?')
    return { path, ...Object.fromEntries(new URLSearchParams(query)) }
  }

  it('with no range chosen looks as far back as Traces can', () => {
    expect(link('tab=traces')).toEqual({ path: '/traces', service: 'a b', from: 'now-7d', to: 'now' })
  })

  it('keeps a chosen range', () => {
    expect(link('from=now-24h&to=now')).toMatchObject({ from: 'now-24h', to: 'now' })
    expect(link('from=now-7d&to=now')).toMatchObject({ from: 'now-7d', to: 'now' })
  })

  it('cuts a longer range to the last 7 days of it', () => {
    expect(link('from=now-30d&to=now')).toMatchObject({ from: 'now-7d', to: 'now' })
    expect(link('from=now-30d&to=now-1d')).toMatchObject({ from: 'now-8d', to: 'now-1d' })
    const paused = link('from=2026-09-01T00:00:00Z&to=2026-10-01T00:00:00Z')
    expect(paused.to).toBe('2026-10-01T00:00:00Z')
    expect(new Date(paused.from!).toISOString()).toBe('2026-09-24T00:00:00.000Z')
  })

  it('treats a range it can\'t read as none', () => {
    expect(link('from=bogus')).toMatchObject({ from: 'now-7d', to: 'now' })
  })
})

describe('Traces service filter', () => {
  const chooseAccounts = async () =>
    userEvent.selectOptions(screen.getByRole('combobox'), await screen.findByRole('option', { name: 'accounts' }))

  it('applies to the Slow tab', async () => {
    renderAt('/traces?tab=slow')
    expect(await screen.findByText(/^checkouttrace/)).toBeInTheDocument()
    await chooseAccounts()
    await asked('/api/traces/slow', { service_name: 'accounts', min_duration_ms: '1000', from: 'now-1h', to: 'now' })
    expect(await screen.findByText(/^accountstrace/)).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByText(/^checkouttrace/)).toBeNull())
    expect(where()).toBe('/traces?tab=slow&service=accounts')
  })

  it('applies to the Error tab', async () => {
    renderAt('/traces?tab=errors')
    expect(await screen.findByText(/^checkouttrace/)).toBeInTheDocument()
    await chooseAccounts()
    await asked('/api/traces/errors', { service_name: 'accounts', from: 'now-1h', to: 'now' })
    expect(await screen.findByText(/^accountstrace/)).toBeInTheDocument()
    await waitFor(() => expect(screen.queryByText(/^checkouttrace/)).toBeNull())
  })

  it('still applies to All Traces, and clears on every tab', async () => {
    renderAt('/traces?service=accounts')
    await asked('/api/traces', { service_name: 'accounts' })
    await userEvent.selectOptions(await screen.findByRole('combobox'), 'All services')
    await waitFor(() => expect(lastRequest('/api/traces')!.searchParams.has('service_name')).toBe(false))
    await waitFor(() => expect(lastRequest('/api/traces/slow')!.searchParams.has('service_name')).toBe(false))
    await waitFor(() => expect(lastRequest('/api/traces/errors')!.searchParams.has('service_name')).toBe(false))
  })

  it('says which service came up empty', async () => {
    noSpans = true
    renderAt('/traces?tab=errors&service=accounts')
    expect(await screen.findByText(/No error spans from accounts in this range: Last 1 hour\./)).toBeInTheDocument()
  })
})

describe('Traces words and durations', () => {
  const trace = (traceId: string, ms: number | undefined, hasError = 0) => ({
    trace_id: traceId,
    start_time: '2026-10-29T14:00:00Z',
    end_time: '2026-10-29T14:00:01Z',
    span_count: 3,
    root_duration_ms: ms,
    services: ['storefront', 'checkout'],
    has_error: hasError,
    call_chain: ['storefront', 'checkout'],
    root_cause_service: hasError ? 'checkout' : null,
  })
  const row = (prefix: RegExp) => screen.getByText(prefix).closest('tr')!
  // Duration is the fourth column on every tab, so the whole cell is checked, not a substring
  const duration = (prefix: RegExp) => row(prefix).querySelectorAll('td')[3]!

  it('says where the traces come from, without the SDK name', async () => {
    noSpans = true
    renderAt('/traces')
    expect(screen.getByText('Distributed traces from your services')).toBeInTheDocument()
    expect(
      await screen.findByText(/Try a longer range\. Traces appear when your services send span data\.$/),
    ).toBeInTheDocument()
    expect(screen.queryByText(/AgentTel-instrumented/)).toBeNull()
  })

  it('reads a trace\'s duration as the rest of the app does', async () => {
    traceRows = [trace('slowtrace0000000', 1300, 1), trace('quicktrace000000', 8), trace('tinytrace0000000', 0.4), trace('nodurtrace000000', undefined)]
    renderAt('/traces')
    await screen.findByText(/^slowtrace/)
    expect(duration(/^slowtrace/)).toHaveTextContent(/^1\.3 s$/)
    expect(duration(/^quicktrace/)).toHaveTextContent(/^8 ms$/)
    expect(duration(/^tinytrace/)).toHaveTextContent(/^0\.4 ms$/)
    expect(duration(/^nodurtrace/)).toHaveTextContent(/^—$/)
    expect(row(/^slowtrace/)).not.toHaveTextContent('1.30s')
    // The words around them stay
    expect(row(/^slowtrace/)).toHaveTextContent('ERROR')
    expect(row(/^quicktrace/)).toHaveTextContent('OK')
  })

  it('reads a span\'s duration the same way on the Slow tab', async () => {
    renderAt('/traces?tab=slow')
    await screen.findByText(/^checkouttrace/)
    expect(duration(/^checkouttrace/)).toHaveTextContent(/^1\.5 s$/)
    expect(row(/^checkouttrace/)).not.toHaveTextContent('1.50s')
  })

  it('labels the threshold in the same form, its words unchanged', async () => {
    renderAt('/traces?tab=slow')
    expect(screen.getByText('Min Duration: 1 s')).toBeInTheDocument()
    const slider = screen.getByRole('slider')
    fireEvent.change(slider, { target: { value: '1300' } })
    expect(screen.getByText('Min Duration: 1.3 s')).toBeInTheDocument()
    fireEvent.change(slider, { target: { value: '500' } })
    expect(screen.getByText('Min Duration: 500 ms')).toBeInTheDocument()
    expect(screen.queryByText(/Min Duration: \d+ms/)).toBeNull()
  })

  it('keeps the error panel\'s words', async () => {
    refuse = 'Traces can be listed over at most 7 days.'
    renderAt('/traces?from=now-30d&to=now')
    expect(await screen.findByText('Failed to load traces')).toBeInTheDocument()
  })
})
