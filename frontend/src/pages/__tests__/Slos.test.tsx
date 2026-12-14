import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import type { SloInfo, SloProposalInfo } from '@/api/client'
import { WriteAccessProvider } from '@/ui'

// The SLO list: one DataTable, the API's status words, worst first, keyboard-driven,
// with the filters and sort in the URL.

const row = (over: Partial<SloInfo>): SloInfo => ({
  id: 'x',
  name: 'x',
  service_name: 'checkout',
  operation_name: 'POST /checkout',
  slo_type: 'availability',
  target: 0.999,
  objective: 0.999,
  threshold_ms: null,
  statement: '99.9% availability',
  statement_short: '99.9%',
  bad_noun: 'failed requests',
  window_days: 30,
  ...over,
})

const SLOS: SloInfo[] = [
  row({ id: 'healthy', operation_name: 'POST /checkout', budget_status: 'healthy', budget_remaining: 0.749, burn_rate: 0.17, budget_has_data: true }),
  row({ id: 'risk', operation_name: 'POST /payments', budget_status: 'at_risk', budget_remaining: 0.142, burn_rate: 6.4, budget_has_data: true }),
  row({ id: 'idle', service_name: 'inventory', operation_name: 'GET /stock', budget_status: 'no_data', budget_remaining: 1, burn_rate: 0, budget_has_data: false }),
  row({ id: 'lat', service_name: 'search', operation_name: 'GET /q', slo_type: 'latency', target: 300, objective: 0.99, threshold_ms: 300, statement: '99% of requests under 300 ms', statement_short: '99% under 300 ms', bad_noun: 'slow requests', budget_status: 'breached', budget_remaining: 0, burn_rate: 1.4 }),
]

let slosResult: { data?: SloInfo[]; isLoading: boolean; isError: boolean; error?: Error | null; refetch: () => void }
let proposals: SloProposalInfo[] = []

vi.mock('@/hooks/useSlos', () => ({
  useSlos: () => slosResult,
  useSloProposals: () => ({ data: proposals }),
}))
vi.mock('@/hooks/useServices', () => ({
  useServices: () => ({ data: [{ name: 'checkout', tier: 'critical', first_seen: null, last_seen: null }] }),
  useService: () => ({ data: undefined, isLoading: false }),
}))

import { Slos } from '../Slos'

function Where() {
  const { pathname, search } = useLocation()
  return <span data-testid="where">{pathname + search}</span>
}

function renderList({ url = '/slos', role = 'operator' }: { url?: string; role?: string } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <WriteAccessProvider readOnlyDemo={false} role={role}>
        <MemoryRouter initialEntries={[url]}>
          <Routes>
            <Route path="*" element={<><Slos /><Where /></>} />
          </Routes>
        </MemoryRouter>
      </WriteAccessProvider>
    </QueryClientProvider>,
  )
}

const bodyRows = () => within(screen.getByRole('table', { name: 'SLOs' })).getAllByRole('row').slice(1)

beforeEach(() => {
  slosResult = { data: SLOS, isLoading: false, isError: false, refetch: vi.fn() }
  proposals = []
})

describe('SLO list', () => {
  it('answers first: how many SLOs and how many need you', () => {
    renderList()
    expect(screen.getByRole('heading', { level: 1, name: 'SLOs' })).toBeInTheDocument()
    expect(screen.getByText('4 SLOs')).toBeInTheDocument()
    expect(screen.getByText('1 breached')).toBeInTheDocument()
    expect(screen.getByText('1 at risk')).toBeInTheDocument()
    expect(screen.getByText('1 no data')).toBeInTheDocument()
  })

  it('lists worst first, with the status words the API serves', () => {
    renderList()
    const names = bodyRows().map(r => within(r).getAllByRole('cell')[0]!.textContent)
    expect(names).toEqual([
      'GET /q latencysearch',
      'POST /payments availabilitycheckout',
      'POST /checkout availabilitycheckout',
      'GET /stock availabilityinventory',
    ])
    expect(within(bodyRows()[0]!).getByText('Breached')).toBeInTheDocument()
    expect(screen.getByRole('columnheader', { name: /Status/ })).toHaveAttribute('aria-sort', 'descending')
  })

  it('never shows a full budget for no data, and gives latency a budget and burn like the rest', () => {
    renderList()
    const [lat, , , idle] = bodyRows()
    expect(within(idle!).getByText('no requests in the window')).toBeInTheDocument()
    expect(within(idle!).queryByText('100.0%')).not.toBeInTheDocument()
    expect(within(lat!).getByText('99% under 300 ms')).toBeInTheDocument()
    expect(within(lat!).getByText('· 30 d', { exact: false })).toBeInTheDocument()
    expect(within(lat!).getByText('0%')).toBeInTheDocument()
    expect(within(lat!).getByText('1.4×')).toBeInTheDocument()
  })

  // Every budget cell gives its span when that's shorter than the window, in short units, with the SLO page's explanation on it
  it.each([
    ['1.1 of 30 days', 26.4, 'measured over 1.1 of 30 d'],
    ['18 hours of 30 days', 18.2, 'measured over 18 h of 30 d'],
    ['the whole window', null, null],
  ])("says what each row's budget covers: %s", (_, hours, span) => {
    const coveredFrom = hours === null ? null : new Date(Date.now() - hours * 3_600_000).toISOString()
    slosResult = { ...slosResult, data: [row({ id: 'risk', budget_status: 'at_risk', budget_remaining: 0.142, burn_rate: 6.4, budget_has_data: true, budget_covered_from: coveredFrom })] }
    renderList()
    const [risk] = bodyRows()
    expect(within(risk!).getByText('14.2%')).toBeInTheDocument()
    if (span === null) {
      expect(within(risk!).getByText('of 30 d · at risk')).toBeInTheDocument()
      expect(risk).not.toHaveTextContent('measured over')
    } else {
      const text = within(risk!).getByText(span)
      expect(text).toHaveClass('cursor-help', 'border-dotted')
      expect(text).not.toHaveAttribute('tabindex') // not a Tab stop: the row keeps the ones it had
      expect(text).toHaveAttribute('title', expect.stringMatching(/^The telemetry store holds .+ of history for this SLO\. Older requests aren't counted\.$/))
      expect(risk).toHaveTextContent(new RegExp(`${span.replace('.', '\\.')}\\. .* · at risk`)) // the span, then its screen-reader text, then the status
    }
  })

  it('says a whole-service latency SLO needs an operation, under No data', () => {
    const wide = row({ id: 'wide', operation_name: null, name: 'search latency', slo_type: 'latency', budget_status: 'no_data', budget_remaining: null, unmeasurable_reason: 'needs_operation' })
    slosResult = { ...slosResult, data: [wide, ...SLOS] }
    renderList()
    const rows = bodyRows()
    const wideRow = rows.find(r => within(r).queryByText('search latency'))!
    expect(within(wideRow).getByText('needs an operation')).toBeInTheDocument()
    expect(within(wideRow).queryByText('no requests in the window')).not.toBeInTheDocument()
    // A row nothing called keeps its own words
    expect(rows.some(r => within(r).queryByText('no requests in the window'))).toBe(true)
  })

  it('says an operation that stopped serving served no requests, under No data', () => {
    // Its outgoing calls go on, so "no requests in the window" would be wrong beside its charts
    const stopped = row({ id: 'stopped', operation_name: 'POST /refund', budget_status: 'no_data', budget_remaining: null, budget_has_data: false, budget_status_reason: 'stopped_serving' })
    slosResult = { ...slosResult, data: [stopped, ...SLOS] }
    renderList()
    const rows = bodyRows()
    const stoppedRow = rows.find(r => within(r).getAllByRole('cell')[0]!.textContent?.startsWith('POST /refund'))!
    expect(within(stoppedRow).getAllByText('No data')).toHaveLength(2) // the status pill and the budget cell
    expect(within(stoppedRow).getByText('no requests served in the window')).toBeInTheDocument()
    expect(within(stoppedRow).queryByText('no requests in the window')).not.toBeInTheDocument()
    // A row nothing called keeps its own words
    expect(rows.some(r => within(r).queryByText('no requests in the window'))).toBe(true)
  })

  it('opens an SLO with the keyboard: j moves, Enter opens', async () => {
    renderList()
    const [first] = bodyRows()
    first!.focus()
    await userEvent.keyboard('j{Enter}')
    expect(screen.getByTestId('where')).toHaveTextContent('/slos/risk')
  })

  it('keeps filters and sort in the URL', async () => {
    renderList({ url: '/slos?service=inventory' })
    expect(bodyRows()).toHaveLength(1)
    await userEvent.type(screen.getByRole('searchbox', { name: /Filter SLOs/ }), 'zz')
    expect(screen.getByTestId('where')).toHaveTextContent('q=zz')
    expect(screen.getByText('No SLOs match these filters.')).toBeInTheDocument()
  })

  it('sorts by budget left when its header is clicked', async () => {
    renderList()
    await userEvent.click(screen.getByRole('button', { name: 'Budget left' }))
    expect(screen.getByTestId('where')).toHaveTextContent('sort=budget&order=asc')
  })

  it('points proposals to Decisions, the one queue', () => {
    proposals = [{ id: 'p1', status: 'pending' } as SloProposalInfo, { id: 'p2', status: 'pending' } as SloProposalInfo]
    renderList()
    expect(screen.getByRole('link', { name: /2 proposals waiting in Decisions/ })).toHaveAttribute('href', '/decisions')
  })

  it('asks for data when there are no SLOs', () => {
    slosResult = { data: [], isLoading: false, isError: false, refetch: vi.fn() }
    renderList()
    expect(screen.getByText('No SLOs yet')).toBeInTheDocument()
    expect(
      screen.getByText(
        'The SLO agent proposes an availability SLO for each of your entry operations once its requests show what target they support, and a latency SLO once it has 5 hours with requests. You can also create one by hand.',
      ),
    ).toBeInTheDocument()
  })

  it('shows loading and error states', () => {
    slosResult = { isLoading: true, isError: false, refetch: vi.fn() }
    const { unmount } = renderList()
    expect(screen.getByLabelText('Loading SLOs')).toHaveAttribute('aria-busy', 'true')
    unmount()
    slosResult = { isLoading: false, isError: true, error: new Error('API error: 503'), refetch: vi.fn() }
    renderList()
    expect(screen.getByText("Couldn't load SLOs")).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument()
  })

  it('opens Create SLO for an operator, and explains to a viewer', async () => {
    const { unmount } = renderList()
    await userEvent.click(screen.getByRole('button', { name: 'Create SLO' }))
    expect(screen.getByRole('dialog', { name: 'Create SLO' })).toBeInTheDocument()
    unmount()
    renderList({ role: 'viewer' })
    await userEvent.click(screen.getByRole('button', { name: 'Create SLO' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent("Create SLO isn't available.")
  })

  it('puts focus back on Create SLO when its dialog closes with Escape', async () => {
    renderList()
    const opener = screen.getByRole('button', { name: 'Create SLO' })
    await userEvent.click(opener)
    expect(screen.getByRole('dialog', { name: 'Create SLO' })).toBeInTheDocument()
    await userEvent.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await waitFor(() => expect(opener).toHaveFocus())
  })

  // A figure said with "about" rounds; only spans of data round down (formatDataSpan)
  it('says about how much full outage a target allows, rounded: 0.05% of 30 days is about 22 min', async () => {
    renderList()
    await userEvent.click(screen.getByRole('button', { name: 'Create SLO' }))
    const dialog = screen.getByRole('dialog', { name: 'Create SLO' })
    const field = within(dialog).getByLabelText('Availability target')
    await userEvent.clear(field)
    await userEvent.type(field, '99.95')
    // 21.6 min
    expect(dialog).toHaveTextContent('99.95% allows about 22 min of full outage in 30 days.')
  })
})
