import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, useLocation } from 'react-router-dom'
import { TimeRangeProvider } from '@/contexts/TimeRangeContext'
import { TimeControl } from '@/ui/TimeControl'
import { Traces } from '../Traces'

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

function answer(url: URL) {
  if (url.pathname === '/api/services') return [{ name: 'checkout' }, { name: 'accounts' }]
  if (url.pathname === '/api/traces') return []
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
  vi.stubGlobal(
    'fetch',
    vi.fn(async (input: string) => {
      const url = new URL(input, 'http://test')
      requests.push(url)
      if (refuse && url.pathname.startsWith('/api/traces')) {
        return { ok: false, status: 422, json: async () => ({ detail: refuse }) }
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
    expect(await screen.findByText(/Nothing over 1000ms in this range: Last 1 hour\./)).toBeInTheDocument()
    await userEvent.click(tab(/Error Traces/))
    expect(await screen.findByText(/No error spans in this range: Last 1 hour\./)).toBeInTheDocument()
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
