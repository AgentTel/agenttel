import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { TimeRangeProvider } from '@/contexts/TimeRangeContext'
import { TimeControl } from '@/ui/TimeControl'
import { tracePollMs } from '@/hooks/useTraces'
import { DAY, HOUR } from '@/lib/time-range'
import { timeAgo } from '@/utils'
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

// jsdom has no layout: a min-width query matches as a window this wide would (test/setup.ts's rule), so a test
// picks the side of Tailwind's sm (640 px) it reads the page from.
function atWidth(px: number) {
  beforeEach(() => {
    vi.spyOn(window, 'matchMedia').mockImplementation((query: string) => {
      const minWidth = /^\(min-width: (\d+)px\)$/.exec(query)
      return {
        matches: minWidth != null && Number(minWidth[1]) <= px,
        media: query,
        onchange: null,
        addEventListener: () => {},
        removeEventListener: () => {},
        addListener: () => {},
        removeListener: () => {},
        dispatchEvent: () => false,
      } as unknown as MediaQueryList
    })
  })
  afterEach(() => {
    vi.mocked(window.matchMedia).mockRestore()
  })
}

const minutesAgo = (n: number) => new Date(Date.now() - n * 60_000).toISOString()
const OK_TRACE = {
  trace_id: '65d348246d507665a1b2c3d4e5f60718',
  start_time: minutesAgo(2),
  end_time: minutesAgo(2),
  span_count: 2,
  root_duration_ms: 42,
  services: ['storefront'],
  has_error: 0,
  call_chain: ['storefront'],
  root_cause_service: null,
}
const ERROR_TRACE = {
  trace_id: 'eac49aa925b58734f1e2d3c4b5a69788',
  start_time: minutesAgo(3),
  end_time: minutesAgo(3),
  span_count: 4,
  root_duration_ms: 1200,
  services: ['storefront', 'accounts'],
  has_error: 1,
  call_chain: ['storefront', 'accounts'],
  root_cause_service: 'accounts',
}

describe('Traces on a phone: under sm (640 px) each trace is a stacked row', () => {
  atWidth(390)
  beforeEach(() => {
    traceRows = [OK_TRACE, ERROR_TRACE]
  })

  /** The rows, each a list item holding one link. */
  const rowLinks = async () => {
    const list = await screen.findByRole('list')
    // Said outright too: Safari drops a list's semantics once its bullets are styled away
    expect(list).toHaveAttribute('role', 'list')
    const items = within(list).getAllByRole('listitem')
    return items.map(item => {
      const links = within(item).getAllByRole('link')
      expect(links).toHaveLength(1)
      return links[0]!
    })
  }
  const lines = (link: HTMLElement) => Array.from(link.children) as HTMLElement[]

  it('reads trace ID and duration, then the call chain, then status, root cause (errors only), spans and time', async () => {
    renderAt('/traces')
    const [ok, error] = await rowLinks()
    expect(lines(ok!)).toHaveLength(3)
    expect(lines(error!)).toHaveLength(3)

    // Line 1: the trace ID as its column has it, the duration on the right
    const [okId, okDuration] = Array.from(lines(ok!)[0]!.children)
    expect(okId).toHaveTextContent(/^65d348246d507665\.\.\.$/)
    expect(okDuration).toHaveTextContent(/^42 ms$/)
    expect(lines(error!)[0]).toHaveTextContent(/^eac49aa925b58734\.\.\.\s*1\.2 s$/)

    // Line 2: the call chain
    expect(lines(ok!)[1]).toHaveTextContent(/^storefront$/)
    expect(lines(error!)[1]).toHaveTextContent(/^storefront\s*accounts$/)

    // Line 3: status · root cause (errors only) · N spans · time ago
    const okAgo = timeAgo(OK_TRACE.start_time)
    const errorAgo = timeAgo(ERROR_TRACE.start_time)
    expect(okAgo).toMatch(/ago$/)
    expect(lines(ok!)[2]!.textContent).toBe(`OK · 2 spans · ${okAgo}`)
    expect(lines(error!)[2]!.textContent).toBe(`ERROR · accounts · 4 spans · ${errorAgo}`)
    // The dots aren't read out, and the words either side of one stay apart
    expect(ok).toHaveAccessibleName(new RegExp(`^65d348246d507665\\.\\.\\. 42 ms storefront .+ 2 spans ${okAgo}$`))
    expect(error).toHaveAccessibleName(new RegExp(` accounts 4 spans ${errorAgo}$`))
    // jsdom's name puts spaces between elements of its own, so look at the text itself: with the hidden dots taken
    // out, a space is still left either side of each one (a browser's name doesn't add them)
    const unread = (line: HTMLElement) => {
      const copy = line.cloneNode(true) as HTMLElement
      copy.querySelectorAll('[aria-hidden="true"]').forEach(el => el.remove())
      return copy.textContent
    }
    expect(unread(lines(ok!)[2]!)).toBe(`OK  2 spans  ${okAgo}`)
    expect(unread(lines(error!)[2]!)).toBe(`ERROR  accounts  4 spans  ${errorAgo}`)
  })

  it('keeps each fact on line 3 whole, with its dot, so a wrapped line breaks between facts', async () => {
    renderAt('/traces')
    const [ok, error] = await rowLinks()
    // Each dot and the fact after it are one inline block, side by side in line 3
    const facts = (line: HTMLElement) =>
      Array.from(line.querySelectorAll('[aria-hidden="true"]'))
        .filter(el => el.textContent === '·')
        .map(dot => {
          const fact = dot.parentElement!
          expect(fact.parentElement).toBe(line)
          expect(fact).toHaveClass('inline-block', 'max-w-full')
          return fact.textContent
        })
    expect(facts(lines(ok!)[2]!)).toEqual(['· 2 spans', `· ${timeAgo(OK_TRACE.start_time)}`])
    expect(facts(lines(error!)[2]!)).toEqual(['· accounts', '· 4 spans', `· ${timeAgo(ERROR_TRACE.start_time)}`])
  })

  it('has no column headers, and no table', async () => {
    renderAt('/traces')
    await rowLinks()
    expect(screen.queryByRole('table')).toBeNull()
    expect(screen.queryAllByRole('columnheader')).toHaveLength(0)
    for (const header of ['Trace ID', 'Call Chain', 'Spans', 'Duration', 'Status', 'Root Cause', 'Time']) {
      expect(screen.queryByText(header)).toBeNull()
    }
  })

  it('opens the trace from anywhere on the row', async () => {
    renderAt('/traces')
    const [ok, error] = await rowLinks()
    expect(ok).toHaveAttribute('href', `/traces/${OK_TRACE.trace_id}`)
    expect(error).toHaveAttribute('href', `/traces/${ERROR_TRACE.trace_id}`)
    await userEvent.click(within(ok!).getByText('storefront'))
    expect(where()).toBe(`/traces/${OK_TRACE.trace_id}`)
    await userEvent.click(within(error!).getByText(/4 spans/))
    expect(where()).toBe(`/traces/${ERROR_TRACE.trace_id}`)
  })

  it('is one Tab stop a row, and Enter opens the trace', async () => {
    renderAt('/traces')
    const [ok, error] = await rowLinks()
    // Nothing in a row takes focus of its own, and nothing around the rows does
    for (const link of [ok!, error!]) {
      expect(link.querySelectorAll('a, button, input, select, textarea, [tabindex]')).toHaveLength(0)
    }
    screen.getByRole('spinbutton').focus()
    await userEvent.tab()
    expect(ok).toHaveFocus()
    await userEvent.tab()
    expect(error).toHaveFocus()
    await userEvent.keyboard('{Enter}')
    expect(where()).toBe(`/traces/${ERROR_TRACE.trace_id}`)
  })

  it('keeps the search filter\'s words when nothing matches', async () => {
    renderAt('/traces?trace_id=nomatch')
    expect(await screen.findByText('No traces match the search filter.')).toBeInTheDocument()
    expect(screen.queryByRole('table')).toBeNull()
  })
})

describe('Traces just under sm (639 px)', () => {
  atWidth(639)

  it('stacks the rows', async () => {
    traceRows = [OK_TRACE]
    renderAt('/traces')
    expect(await screen.findByRole('link', { name: /^65d348246d507665/ })).toBeInTheDocument()
    expect(screen.queryByRole('table')).toBeNull()
  })
})

describe('Traces from sm (640 px) up: the table, as it was', () => {
  atWidth(640)
  beforeEach(() => {
    traceRows = [OK_TRACE, ERROR_TRACE]
  })

  it('keeps its seven column headers and its cells', async () => {
    renderAt('/traces')
    const table = await screen.findByRole('table')
    expect(within(table).getAllByRole('columnheader').map(h => h.textContent)).toEqual([
      'Trace ID', 'Call Chain', 'Spans', 'Duration', 'Status', 'Root Cause', 'Time',
    ])
    const [, ...body] = within(table).getAllByRole('row')
    expect(body.map(row => within(row).getAllByRole('cell').map(cell => cell.textContent))).toEqual([
      ['65d348246d507665...', 'storefront', '2', '42 ms', 'OK', '--', timeAgo(OK_TRACE.start_time)],
      ['eac49aa925b58734...', 'storefrontaccounts', '4', '1.2 s', 'ERROR', 'accounts', timeAgo(ERROR_TRACE.start_time)],
    ])
    expect(within(table).queryAllByRole('link')).toHaveLength(0)
    expect(screen.queryByRole('list')).toBeNull()
  })

  it('still opens a row from the table with the arrows and Enter, or a click', async () => {
    // jsdom has no scrolling: the arrows scroll the row they move to into view
    Element.prototype.scrollIntoView = vi.fn()
    onTestFinished(() => {
      Reflect.deleteProperty(Element.prototype, 'scrollIntoView')
    })
    renderAt('/traces')
    await screen.findByRole('table')
    const grid = screen.getByRole('grid')
    fireEvent.keyDown(grid, { key: 'ArrowDown' })
    fireEvent.keyDown(grid, { key: 'ArrowDown' })
    fireEvent.keyDown(grid, { key: 'Enter' })
    expect(where()).toBe(`/traces/${ERROR_TRACE.trace_id}`)
    await userEvent.click(screen.getByText('65d348246d507665...'))
    expect(where()).toBe(`/traces/${OK_TRACE.trace_id}`)
  })
})
