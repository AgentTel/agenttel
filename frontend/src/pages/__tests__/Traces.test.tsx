import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { TimeRangeProvider } from '@/contexts/TimeRangeContext'
import { TimeControl } from '@/ui/TimeControl'
import { tracePollMs } from '@/hooks/useTraces'
import { DAY, HOUR, paramsError } from '@/lib/time-range'
import { timeAgo } from '@/utils'
import { tracesHref } from '@/lib/drill'
import type { DrillTracesLink } from '@/api/drill'
import tokensCss from '@/styles/tokens.css?raw'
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

/** The design tokens' colours as RGB, light and dark, from tokens.css. */
function themeTokens(selector: string): Record<string, number[]> {
  const start = tokensCss.indexOf(`${selector} {`)
  const body = tokensCss.slice(start, tokensCss.indexOf('\n}', start))
  return Object.fromEntries(
    [...body.matchAll(/--([\w-]+):\s*#([0-9a-fA-F]{6});/g)].map(m => [m[1], [0, 2, 4].map(i => parseInt(m[2]!.slice(i, i + 2), 16))]),
  )
}
const LIGHT_TOKENS = themeTokens(':root')
const DARK_TOKENS = { ...LIGHT_TOKENS, ...themeTokens('.dark') }
const luminance = (rgb: number[]) =>
  rgb
    .map(v => v / 255)
    .map(v => (v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4))
    .reduce((sum, v, i) => sum + v * ([0.2126, 0.7152, 0.0722][i] as number), 0)
const contrast = (a: number[], b: number[]) => {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x) as [number, number]
  return (hi + 0.05) / (lo + 0.05)
}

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
      // As the API answers it (api/traces.py): an operation is one service's
      if (url.pathname.startsWith('/api/traces') && url.searchParams.has('operation') && !url.searchParams.get('service_name')) {
        return { ok: false, status: 422, json: async () => ({ detail: 'give operation with its service_name' }) }
      }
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

  // At 320 px a root cause wider than the line left its dot alone at the end of the line above. Each dot and the part
  // after it are one group that never wraps, and the badge shrinks and wraps inside that group, so a wrapped line
  // starts with its dot and no dot stands alone.
  it('keeps each dot on line 3 in a group with the part after it that never wraps, so a wrapped line starts with its dot', async () => {
    renderAt('/traces')
    const [ok, error] = await rowLinks()
    const groups = (line: HTMLElement) =>
      Array.from(line.querySelectorAll('[aria-hidden="true"]'))
        .filter(el => el.textContent === '·')
        .map(dot => {
          const group = dot.parentElement!
          expect(group.parentElement).toBe(line)
          // One flex row that doesn't wrap, no wider than the line: the dot first, then the part
          expect(group).toHaveClass('inline-flex', 'max-w-full', 'whitespace-nowrap')
          expect(group).not.toHaveClass('flex-wrap')
          expect(group.firstElementChild).toBe(dot)
          // A flex row drops a bare space, so the space after the dot is an item of its own that keeps it
          const space = dot.nextElementSibling!
          expect(space.textContent).toBe(' ')
          expect(space).toHaveClass('whitespace-pre')
          return group.textContent
        })
    expect(groups(lines(ok!)[2]!)).toEqual(['· 2 spans', `· ${timeAgo(OK_TRACE.start_time)}`])
    expect(groups(lines(error!)[2]!)).toEqual(['· accounts', '· 4 spans', `· ${timeAgo(ERROR_TRACE.start_time)}`])
    // The root cause badge may shrink below its words' width in its group, and wraps inside itself
    const badge = within(lines(error!)[2]!).getByText('accounts')
    expect(badge.parentElement!.firstElementChild!.textContent).toBe('·')
    expect(badge).toHaveClass('min-w-0', 'whitespace-normal')
  })

  // An SVG may shrink as a flex item, so in a badge narrower than its name the warning icon was squeezed, down to
  // nothing for a name with no break point. Only the name gives way.
  it('keeps the root cause badge\'s icon at its 12 px however narrow the badge gets', async () => {
    renderAt('/traces')
    const [, error] = await rowLinks()
    const badge = within(lines(error!)[2]!).getByText('accounts')
    expect(badge).toHaveClass('min-w-0')
    const icon = badge.querySelector('svg')
    expect(icon).toHaveClass('w-3', 'h-3', 'shrink-0')
  })

  // At 320 px a root cause with no break point at all (no hyphen) still ran past the row.
  // The badge may break its name anywhere, so such a name wraps inside the badge; a hyphen still breaks first.
  it('lets the root cause badge break a name with no break point anywhere, so it wraps rather than running past the row', async () => {
    renderAt('/traces')
    const [, error] = await rowLinks()
    const badge = within(lines(error!)[2]!).getByText('accounts')
    expect(badge).toHaveClass('min-w-0', 'whitespace-normal', '[overflow-wrap:anywhere]')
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
    // The root cause badge in its own column, as it was: none of a stacked row's shrinking and wrapping
    const rootCause = within(body[1]!).getAllByRole('cell')[5]!.firstElementChild!
    expect(rootCause).toHaveTextContent(/^accounts$/)
    expect(rootCause).not.toHaveClass('min-w-0')
    expect(rootCause).not.toHaveClass('whitespace-normal')
    expect(rootCause).not.toHaveClass('[overflow-wrap:anywhere]')
    expect(rootCause.querySelector('svg')).toHaveClass('w-3', 'h-3')
    expect(rootCause.querySelector('svg')).not.toHaveClass('shrink-0')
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

describe('Open in Traces', () => {
  // The panel's errors for an availability SLO on POST /payments, one 15-minute bucket (traces_link)
  const ERRORS: DrillTracesLink = {
    service: 'checkout',
    operation: 'POST /payments',
    entry: 'served',
    tab: 'errors',
    min_duration: null,
    from: '2026-11-12T14:30:00Z',
    to: '2026-11-12T14:45:00Z',
  }
  const RANGE = 'from=2026-11-12T14%3A30%3A00Z&to=2026-11-12T14%3A45%3A00Z'
  const SERVED = 'Served requests only'
  const operationFilter = () => screen.queryByRole('group', { name: 'Operation' })

  it('lands on the errors tab with the list’s operation, served requests and range, and keeps its URL', async () => {
    const href = tracesHref(ERRORS)
    renderAt(href)
    expect(tab(/Error Traces/)).toHaveAttribute('aria-selected', 'true')
    const filters = { service_name: 'checkout', operation: 'POST /payments', entry: 'served', from: ERRORS.from, to: ERRORS.to }
    await asked('/api/traces/errors', filters)
    // The slow tab's badge counts from the same requests
    await asked('/api/traces/slow', filters)
    // All Traces lists whole traces: the range and service only
    const all = await asked('/api/traces', { service_name: 'checkout', from: ERRORS.from, to: ERRORS.to })
    expect(all).not.toHaveProperty('operation')
    expect(all).not.toHaveProperty('entry')
    expect(trigger()).toHaveAccessibleName(/, paused$/)
    expect(within(operationFilter()!).getByText('POST /payments')).toBeInTheDocument()
    expect(screen.getByText(SERVED)).toBeInTheDocument()
    expect(where()).toBe(href)
  })

  it('lands on the slow tab at the SLO’s own threshold, the number its user set', async () => {
    renderAt(tracesHref({ ...ERRORS, operation: null, tab: 'slow', min_duration: 800 }))
    const asks = await asked('/api/traces/slow', { min_duration_ms: '800', service_name: 'checkout', entry: 'served' })
    expect(asks).not.toHaveProperty('operation')
    expect(screen.getByText('Min Duration: 800 ms')).toBeInTheDocument()
    expect(operationFilter()).toBeNull()
    expect(screen.getByText(SERVED)).toBeInTheDocument()
    expect(where()).toBe(`/traces?${RANGE}&tab=slow&service=checkout&entry=served&min_duration=800`)
  })

  it('takes a bucket still filling up, whose list ends at the chart’s as_of, as the link gives it', async () => {
    const now = Date.now()
    // Read two minutes into the bucket, half a minute ago
    const link = { ...ERRORS, from: new Date(now - 150_000).toISOString(), to: new Date(now - 30_000).toISOString() }
    const href = tracesHref(link)
    expect(new URL(href, 'http://x').searchParams.get('to')).toBe(link.to)
    renderAt(href)
    await asked('/api/traces/errors', { from: link.from, to: link.to, operation: 'POST /payments' })
    expect(trigger()).toHaveAccessibleName(/, paused$/)
  })

  describe('a link that ends after this browser’s clock', () => {
    // A live bucket's list: its end is the chart's as_of, by the server's clock, here ahead of this browser's
    const NOW = Date.parse('2026-11-12T16:01:40Z')
    const from = '2026-11-12T16:00:00Z'

    beforeEach(() => {
      vi.useFakeTimers({ now: NOW, toFake: ['Date'] })
    })

    afterEach(() => {
      vi.useRealTimers()
    })

    it('inside the minute the page allows, is taken as the link gives it', async () => {
      // The as_of half a minute ahead of this clock, as when the browser runs a little behind the server
      const link = { ...ERRORS, from, to: '2026-11-12T16:02:10.418Z' }
      const href = tracesHref(link)
      expect(new URL(href, 'http://x').searchParams.get('to')).toBe(link.to)
      renderAt(href)
      await asked('/api/traces/errors', { from, to: link.to, operation: 'POST /payments' })
      expect(trigger()).toHaveAccessibleName(/, paused$/)
    })

    it('past that minute, ends at this browser’s now, so the page takes it rather than saying it ends in the future', async () => {
      // The as_of 33 s past the minute: a browser behind the server by more than the page allows
      const link = { ...ERRORS, from, to: '2026-11-12T16:03:13.418Z' }
      expect(paramsError(from, link.to, new Date(NOW))).toBe('That range ends in the future.')
      const href = tracesHref(link)
      expect(new URL(href, 'http://x').searchParams.get('to')).toBe('2026-11-12T16:01:40Z')
      renderAt(href)
      await asked('/api/traces/errors', { from, to: '2026-11-12T16:01:40Z', operation: 'POST /payments' })
      expect(trigger()).toHaveAccessibleName(/, paused$/)
    })
  })

  it('shows the filters only on the tabs they narrow, and the URL keeps them for those tabs', async () => {
    renderAt(tracesHref(ERRORS))
    await userEvent.click(tab(/All Traces/))
    expect(operationFilter()).toBeNull()
    expect(screen.queryByText(SERVED)).toBeNull()
    await waitFor(() => expect(where()).toBe(`/traces?${RANGE}&service=checkout`))
    await userEvent.click(tab(/Slow Traces/))
    expect(operationFilter()).toBeInTheDocument()
    await asked('/api/traces/slow', { operation: 'POST /payments', entry: 'served' })
    await userEvent.click(tab(/Error Traces/))
    await waitFor(() => expect(where()).toBe(tracesHref(ERRORS)))
  })

  it('names each filter’s × button on hover as screen readers name it', async () => {
    renderAt(tracesHref(ERRORS))
    for (const name of ['Clear the operation filter', 'Clear the served requests filter']) {
      expect(await screen.findByRole('button', { name })).toHaveAttribute('title', name)
    }
  })

  it('each filter’s × answers a hover on a fill a step stronger than its chip’s, at full opacity, its focus ring as it was', async () => {
    renderAt(tracesHref(ERRORS))
    for (const name of ['Clear the operation filter', 'Clear the served requests filter']) {
      const x = await screen.findByRole('button', { name })
      expect(x.parentElement).toHaveClass('bg-accent-soft')
      expect(x).toHaveClass('opacity-[.85]', 'hover:opacity-100', 'hover:bg-accent-soft-hover')
      expect(x).toHaveClass('focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:outline-accent')
    }
    // The fill against the chip, and the × on it, as tokens.css gives them in each theme: a visible step, the × clear on it
    for (const tokens of [LIGHT_TOKENS, DARK_TOKENS]) {
      const chip = tokens['accent-soft'] as number[]
      const hover = tokens['accent-soft-hover'] as number[]
      expect(contrast(hover, chip)).toBeGreaterThan(1.2)
      // Stronger: further from the surface than the chip's own fill, the way the theme's steps go
      expect(contrast(hover, tokens.surface as number[])).toBeGreaterThan(contrast(chip, tokens.surface as number[]))
      expect(contrast(tokens['accent-text'] as number[], hover)).toBeGreaterThanOrEqual(4.5)
    }
  })

  // With keyboard focus the × is at full opacity, as on hover, so its ring is never faded with it, and the ring is the
  // design system's: 2 px of accent, 2 px off the ×, over the chip's fill, which the chip's padding leaves room for
  it('each filter’s × with keyboard focus: at full opacity, its ring 2 px of accent 2 px off it, at least 3:1 on the chip in each theme', async () => {
    renderAt(tracesHref(ERRORS))
    for (const name of ['Clear the operation filter', 'Clear the served requests filter']) {
      const x = await screen.findByRole('button', { name })
      expect(x).toHaveClass('focus-visible:opacity-100')
      expect(x).toHaveClass('focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:outline-offset-2', 'focus-visible:outline-accent')
    }
    for (const tokens of [LIGHT_TOKENS, DARK_TOKENS]) {
      expect(contrast(tokens.accent as number[], tokens['accent-soft'] as number[])).toBeGreaterThanOrEqual(3)
      expect(contrast(tokens.accent as number[], tokens.surface as number[])).toBeGreaterThanOrEqual(3)
    }
  })

  it('takes each filter off with its own button, leaving focus on the service', async () => {
    renderAt(tracesHref(ERRORS))
    await asked('/api/traces/errors', { operation: 'POST /payments' })
    await userEvent.click(screen.getByRole('button', { name: 'Clear the operation filter' }))
    expect(operationFilter()).toBeNull()
    expect(screen.getByRole('combobox')).toHaveFocus()
    await waitFor(() => expect(lastRequest('/api/traces/errors')!.searchParams.has('operation')).toBe(false))
    expect(lastRequest('/api/traces/errors')!.searchParams.get('entry')).toBe('served')
    await userEvent.click(screen.getByRole('button', { name: 'Clear the served requests filter' }))
    expect(screen.queryByText(SERVED)).toBeNull()
    expect(screen.getByRole('combobox')).toHaveFocus()
    await waitFor(() => expect(lastRequest('/api/traces/errors')!.searchParams.has('entry')).toBe(false))
    expect(where()).toBe(`/traces?${RANGE}&tab=errors&service=checkout`)
  })

  it('leaves the operation behind for another service, and keeps the served requests', async () => {
    renderAt(tracesHref(ERRORS))
    await userEvent.selectOptions(screen.getByRole('combobox'), await screen.findByRole('option', { name: 'accounts' }))
    const asks = await asked('/api/traces/errors', { service_name: 'accounts', entry: 'served' })
    expect(asks).not.toHaveProperty('operation')
    expect(operationFilter()).toBeNull()
    expect(screen.getByText(SERVED)).toBeInTheDocument()
  })

  it('names the operation where nothing came from while its filter is on, and the service alone once it’s off', async () => {
    noSpans = true
    renderAt('/traces?tab=errors&service=checkout&operation=POST+%2Fpayments&entry=served')
    expect(await screen.findByText('No error spans from POST /payments on checkout in this range: Last 1 hour. Try a longer range.')).toBeInTheDocument()
    await userEvent.click(tab(/Slow Traces/))
    expect(
      await screen.findByText('Nothing over 1 s from POST /payments on checkout in this range: Last 1 hour. Try a longer range or a lower threshold.'),
    ).toBeInTheDocument()
    // All Traces doesn't filter by operation, so its line names the service alone
    await userEvent.click(tab(/All Traces/))
    expect(
      await screen.findByText('Nothing from checkout in this range: Last 1 hour. Try a longer range. Traces appear when your services send span data.'),
    ).toBeInTheDocument()
    await userEvent.click(tab(/Error Traces/))
    await userEvent.click(await screen.findByRole('button', { name: 'Clear the operation filter' }))
    expect(await screen.findByText('No error spans from checkout in this range: Last 1 hour. Try a longer range.')).toBeInTheDocument()
  })

  it('takes the operation off with another service, and the lines name that service alone', async () => {
    noSpans = true
    renderAt('/traces?tab=errors&service=checkout&operation=POST+%2Fpayments')
    expect(await screen.findByText('No error spans from POST /payments on checkout in this range: Last 1 hour. Try a longer range.')).toBeInTheDocument()
    expect(operationFilter()).toBeInTheDocument()
    await userEvent.selectOptions(screen.getByRole('combobox'), await screen.findByRole('option', { name: 'accounts' }))
    expect(operationFilter()).toBeNull()
    expect(await screen.findByText('No error spans from accounts in this range: Last 1 hour. Try a longer range.')).toBeInTheDocument()
    await waitFor(() => expect(where()).toBe('/traces?tab=errors&service=accounts'))
  })

  it('never names the operation on All Traces, which lists whole traces: the service alone, or neither', async () => {
    noSpans = true
    const allEmpty = 'Nothing from checkout in this range: Last 1 hour. Try a longer range. Traces appear when your services send span data.'
    // A link with an operation that opens on All Traces
    renderAt('/traces?service=checkout&operation=POST+%2Fpayments')
    expect(tab(/All Traces/)).toHaveAttribute('aria-selected', 'true')
    expect(await screen.findByText(allEmpty)).toBeInTheDocument()
    expect(screen.queryByText(/POST \/payments/)).toBeNull()
    // The errors tab names it while its filter is on; back on All Traces, the service alone again
    await userEvent.click(tab(/Error Traces/))
    expect(await screen.findByText('No error spans from POST /payments on checkout in this range: Last 1 hour. Try a longer range.')).toBeInTheDocument()
    await userEvent.click(tab(/All Traces/))
    expect(await screen.findByText(allEmpty)).toBeInTheDocument()
    expect(screen.queryByText(/POST \/payments/)).toBeNull()
  })

  it('never names the operation on All Traces with no service either', async () => {
    noSpans = true
    renderAt('/traces?operation=POST+%2Fpayments')
    expect(
      await screen.findByText('Nothing in this range: Last 1 hour. Try a longer range. Traces appear when your services send span data.'),
    ).toBeInTheDocument()
    expect(screen.queryByText(/POST \/payments/)).toBeNull()
  })

  it('takes no operation without its service: it neither asks for it nor shows it, so the lists load', async () => {
    // A link made by hand: the server lists an operation only of a service
    renderAt('/traces?tab=errors&operation=POST+%2Fpayments&entry=served')
    expect(await asked('/api/traces/errors', { entry: 'served' })).not.toHaveProperty('operation')
    expect(await asked('/api/traces/slow', { entry: 'served' })).not.toHaveProperty('operation')
    expect(await screen.findByText(/^checkouttrace/)).toBeInTheDocument()
    expect(screen.queryByText('Failed to load traces')).toBeNull()
    expect(operationFilter()).toBeNull()
    expect(screen.getByText(SERVED)).toBeInTheDocument()
    await waitFor(() => expect(where()).toBe('/traces?tab=errors&entry=served'))
    // Nor on the slow tab
    await userEvent.click(tab(/Slow Traces/))
    expect(await screen.findByText(/^checkouttrace/)).toBeInTheDocument()
    expect(screen.queryByText('Failed to load traces')).toBeNull()
    expect(operationFilter()).toBeNull()
  })

  it('filters nothing for a link without them, or with an entry it doesn’t know', async () => {
    renderAt('/traces?tab=errors&service=checkout&entry=all')
    const asks = await asked('/api/traces/errors', { service_name: 'checkout' })
    expect(asks).not.toHaveProperty('entry')
    expect(asks).not.toHaveProperty('operation')
    expect(screen.queryByText(SERVED)).toBeNull()
    await waitFor(() => expect(where()).toBe('/traces?tab=errors&service=checkout'))
  })
})

// jsdom lays nothing out, so this reads the classes: at 320 px the wider padding with counts of two digits is past the screen
describe('Traces tabs on a phone', () => {
  it('sit closer together, so the three fit with their counts', async () => {
    renderAt('/traces')
    const tabs = await screen.findAllByRole('tab')
    expect(tabs).toHaveLength(3)
    for (const t of tabs) {
      expect(t).toHaveClass('px-2', 'sm:px-4')
      expect(t).not.toHaveClass('px-4')
    }
  })
})
