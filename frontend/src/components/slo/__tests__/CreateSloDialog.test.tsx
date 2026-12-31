import { lazy, Suspense, useState, type ComponentType, type ReactNode } from 'react'
import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { api, type OperationInfo, type SloInfo, type SloPreview } from '@/api/client'
import { formatWhen } from '@/lib/format'

// Create SLO offers the operations an SLO can be set on, as the server marks them (is_entry):
// never the service's calls out or its database queries.

const op = (name: string, is_entry: boolean): OperationInfo => ({
  name,
  service_name: 'checkout',
  latency_p50_ms: 10,
  latency_p99_ms: 50,
  error_rate: 0,
  throughput_rpm: 60,
  is_entry,
})

// Each service's detail as useService answers it: checkout has entry operations among the rest, mailer has only calls
// out and queries, fresh has no operations yet, and flaky's detail didn't load
const OPERATIONS: Record<string, OperationInfo[]> = {
  checkout: [
    op('POST /checkout', true),
    op('GET /me', false),
    op('POST /v1/charges', false),
    op('SELECT orders', false),
    op('orders.created process', true),
  ],
  mailer: [op('POST /v1/send', false), op('SELECT outbox', false)],
  fresh: [],
}

// The lists still loading, for a test that sets them: the service list, and the services whose detail hasn't come in;
// and the service list failing to load
let servicesLoading = false
let detailsLoading: string[] = []
let servicesFailed = false

vi.mock('@/hooks/useServices', () => ({
  useServices: () =>
    servicesLoading
      ? { data: undefined, isLoading: true }
      : servicesFailed
        ? { data: undefined, isLoading: false, isError: true, error: new Error('API error: 503') }
        : { data: ['checkout', 'mailer', 'fresh', 'flaky'].map(name => ({ name, tier: 'critical', first_seen: null, last_seen: null })) },
  useService: (name: string) =>
    !name
      ? { data: undefined, isLoading: false, isSuccess: false, isError: false }
      : detailsLoading.includes(name)
        ? { data: undefined, isLoading: true, isSuccess: false, isError: false }
        : name === 'flaky'
        ? { data: undefined, isLoading: false, isSuccess: false, isError: true, error: new Error('API error: 503') }
        : { data: { name, operations: OPERATIONS[name] }, isLoading: false, isSuccess: true, isError: false },
}))
vi.mock('@/hooks/useAgentInsights', () => ({ useBenchmarks: () => ({ data: undefined }) }))

import { CreateSloDialog } from '../CreateSloDialog'

function renderDialog(initial?: { service?: string; operation?: string }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const tree = () => (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <CreateSloDialog open onClose={() => {}} initial={initial} />
      </MemoryRouter>
    </QueryClientProvider>
  )
  const view = render(tree())
  /** Renders it again, as a list that has come in would */
  return { ...view, reload: () => view.rerender(tree()) }
}

beforeEach(() => {
  servicesLoading = false
  detailsLoading = []
  servicesFailed = false
})

const offered = () =>
  within(screen.getByLabelText('Operation'))
    .getAllByRole('option')
    .map(o => o.textContent)

const NONE_SEEN = 'No operations seen for this service yet.'
const NONE_SERVING = 'No operations that serve requests seen for this service yet.'

describe('CreateSloDialog', () => {
  it('offers only the operations requests come into', async () => {
    renderDialog()
    await userEvent.selectOptions(screen.getByLabelText('Service'), 'checkout')

    expect(offered()).toEqual(['Choose an operation', 'POST /checkout', 'orders.created process'])
    expect(screen.getByLabelText('Operation')).toBeEnabled()
    expect(screen.queryByText(/^No operations/)).not.toBeInTheDocument()
  })

  // One hint for a service with none at all, one for a service whose operations are all calls out or inner work,
  // and none when its detail didn't load, as nothing can be said about what was seen
  it.each([
    ['has no operations at all', 'fresh', NONE_SEEN],
    ['has operations, none of them where requests come in', 'mailer', NONE_SERVING],
    ["didn't load", 'flaky', null],
  ])('for a service that %s, says so in its hint, offering nothing to choose', async (_case, service, hint) => {
    renderDialog()
    await userEvent.selectOptions(screen.getByLabelText('Service'), service)

    expect(offered()).toEqual(['Choose an operation'])
    expect(screen.getByLabelText('Operation')).toBeDisabled()
    for (const words of [NONE_SEEN, NONE_SERVING]) {
      if (words === hint) expect(screen.getByText(words)).toBeInTheDocument()
      else expect(screen.queryByText(words)).not.toBeInTheDocument()
    }
  })

  // It goes to the new SLO's page as it saves, so the button it opened from has gone with the page: nothing is focused
  // in its place, and nothing fails for want of it
  it('focuses nothing after it saves, as the page it opened from has gone', async () => {
    vi.spyOn(api, 'createSlo').mockResolvedValue({ id: 'slo-new' } as SloInfo)
    renderPages(<p>The new SLO</p>)
    await openAndSave()

    expect(await screen.findByText('The new SLO')).toBeInTheDocument()
    await closed()
    expect(screen.queryByRole('button', { name: 'New SLO' })).not.toBeInTheDocument()
    expect(document.activeElement).toBe(document.body)
  })

  // The SLO page is lazy (routes.tsx), and React Router moves to it in a transition: until its code is in, the SLOs
  // page stays on screen, with the button it opened from. The save has left that page, so focus doesn't go back to it.
  it("focuses nothing after it saves while the next page's code loads, though the button it opened from is on screen", async () => {
    vi.spyOn(api, 'createSlo').mockResolvedValue({ id: 'slo-new' } as SloInfo)
    let arrive: (() => void) | undefined
    const NewSlo = lazy(
      () =>
        new Promise<{ default: ComponentType }>(resolve => {
          arrive = () => resolve({ default: () => <p>The new SLO</p> })
        }),
    )
    renderPages(<NewSlo />)
    const opener = await openAndSave()

    await closed()
    expect(arrive).toBeDefined()
    expect(opener).toBeInTheDocument()
    expect(screen.queryByText('The new SLO')).not.toBeInTheDocument()
    expect(document.activeElement).toBe(document.body)

    await act(async () => arrive?.())
    expect(await screen.findByText('The new SLO')).toBeInTheDocument()
    expect(document.activeElement).toBe(document.body)
  })

  // A save that fails leaves the dialog open on this page: closing it then gives focus back as any close does
  it('gives focus back to the button it opened from when it closes after a save that failed', async () => {
    vi.spyOn(api, 'createSlo').mockRejectedValue(new Error('API error: 500'))
    renderPages(<p>The new SLO</p>)
    const opener = await openAndSave()

    await waitFor(() => expect(within(screen.getByRole('dialog')).getByRole('button', { name: 'Create SLO' })).toBeEnabled())
    await userEvent.keyboard('{Escape}')
    await closed()
    expect(opener).toHaveFocus()
  })

  // On the SLO page the dialog isn't part of what the route changes, so it can outlive a save. Opened again, it gives
  // focus back on close: leaving the page was that one save's
  it('gives focus back again when it is opened after a save and closed', async () => {
    vi.spyOn(api, 'createSlo').mockResolvedValue({ id: 'slo-new' } as SloInfo)
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={['/slos/slo-old']}>
          <SloList />
          <Routes>
            <Route path="/slos/:id" element={<p>An SLO</p>} />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    )
    const opener = await openAndSave()
    await closed()
    expect(document.activeElement).toBe(document.body)

    await userEvent.click(opener)
    expect(screen.getByRole('dialog', { name: 'Create SLO' })).toBeInTheDocument()
    await userEvent.keyboard('{Escape}')
    await closed()
    expect(opener).toHaveFocus()
  })
})

// What Modify target says of a target, said as an SLO is made: how it compares with now, and what's there already
describe('CreateSloDialog, on the target against now', () => {
  const HOUR = 3_600_000
  const preview = (over: Partial<SloPreview> = {}): SloPreview => ({
    objective: 0.99, threshold_ms: null, statement: '', statement_short: '', has_data: true, budget_remaining: 0, status: 'breached',
    status_reason: 'budget_spent', warming_up: false, warming_up_until: null, low_traffic: false, sli: 0.9805, bad: 195, total: 10_000,
    allowed_bad: 100, burn_rate: 2, exhaustion_hours: 0, covered_from: null, firing_rows: [], ...over,
  })
  const existing = (over: Partial<SloInfo>) =>
    ({ id: 's', service_name: 'checkout', operation_name: 'POST /checkout', slo_type: 'availability', statement_short: '95.5%', ...over }) as SloInfo

  let previewSlo: ReturnType<typeof vi.spyOn>
  let listSlos: ReturnType<typeof vi.spyOn>
  beforeEach(() => {
    previewSlo = vi.spyOn(api, 'previewSlo').mockResolvedValue(preview())
    listSlos = vi.spyOn(api, 'listSlos').mockResolvedValue([])
  })
  afterEach(() => vi.restoreAllMocks())

  /** Chooses checkout's POST /checkout, and the target typed. */
  async function fill(target: string, latency = false) {
    renderDialog()
    await userEvent.selectOptions(screen.getByLabelText('Service'), 'checkout')
    await userEvent.selectOptions(screen.getByLabelText('Operation'), 'POST /checkout')
    if (latency) await userEvent.click(screen.getByLabelText('Latency'))
    const field = screen.getByLabelText(latency ? 'Threshold' : 'Availability target')
    await userEvent.clear(field)
    await userEvent.type(field, target)
    if (latency) {
      await userEvent.clear(screen.getByLabelText('Objective'))
      await userEvent.type(screen.getByLabelText('Objective'), '99')
    }
  }
  const text = () => screen.getByRole('dialog').textContent!.replace(/\s+/g, ' ')
  const says = (words: string) => waitFor(() => expect(text()).toContain(words))

  it('says an availability target over the current SLI would already have spent its budget', async () => {
    await fill('99')
    await says('99.00% allows about 7 h of full outage in 30 days. At the current SLI of 98.05%, the budget would already be spent: Breached')
    expect(previewSlo).toHaveBeenLastCalledWith({
      service_name: 'checkout', operation_name: 'POST /checkout', slo_type: 'availability', target: 0.99, window_days: 30,
    })
  })

  it('says the budget an availability target would leave', async () => {
    previewSlo.mockResolvedValue(preview({ sli: 0.996, bad: 40, budget_remaining: 0.6, status: 'healthy', status_reason: 'within_target' }))
    await fill('99')
    await says('At the current SLI of 99.60%, 60.0% of the budget would be left: Healthy')
  })

  it('says what would fire on a short history, and when warnings start', async () => {
    const until = new Date(Date.now() + 15 * HOUR).toISOString()
    previewSlo.mockResolvedValue(
      preview({
        status: 'at_risk', warming_up: true, warming_up_until: until, covered_from: new Date(Date.now() - 9 * HOUR).toISOString(),
        firing_rows: [{ long_window_hours: 1, short_window_minutes: 5, threshold: 14.4, severity: 'critical' } as SloPreview['firing_rows'][number]],
      }),
    )
    await fill('99')
    await says(
      `the budget would already be spent: At risk The 1 h / 5 min alert would fire. Budget warnings start ${formatWhen(until)}.Budget measured over the last 9 h.`,
    )
  })

  it('says when too few requests stand behind it, and when there are none', async () => {
    previewSlo.mockResolvedValue(preview({ status: 'at_risk', low_traffic: true }))
    await fill('99')
    await says('Too few requests to act on, so no warning or freeze follows.')

    previewSlo.mockResolvedValue(preview({ has_data: false, budget_remaining: null, status: null, sli: null }))
    await userEvent.clear(screen.getByLabelText('Availability target'))
    await userEvent.type(screen.getByLabelText('Availability target'), '98')
    await says('No requests in 30 days, so there is nothing to compare.')
  })

  it("says the same of a latency target, in latency's words", async () => {
    previewSlo.mockResolvedValue(preview({ threshold_ms: 250, sli: 0.978, bad: 220 }))
    await fill('250', true)
    await says(
      '99% of requests under 250 ms allows 1% of requests to be slower. Over the window, 97.80% were under 250 ms, so the budget would already be spent: Breached',
    )
  })

  it('stands on what the target allows when the server has no answer', async () => {
    previewSlo.mockRejectedValue(new Error('API error: 503'))
    await fill('99')
    await waitFor(() => expect(previewSlo).toHaveBeenCalled())
    expect(text()).toContain('99.00% allows about 7 h of full outage in 30 days.')
    expect(text()).not.toContain('current SLI')
  })

  it.each([
    ['one', [existing({})], false, 'POST /checkout already has an availability SLO at 95.5%. This one is added beside it.'],
    [
      'a latency one',
      [existing({ slo_type: 'latency', statement_short: '99% under 250 ms' })],
      true,
      'POST /checkout already has a latency SLO at 99% under 250 ms. This one is added beside it.',
    ],
    [
      'two',
      [existing({}), existing({ id: 't', statement_short: '99%' })],
      false,
      'POST /checkout already has 2 availability SLOs, at 95.5% and 99%. This one is added beside them.',
    ],
  ])('names what the operation has already: %s', async (_case, slos, latency, words) => {
    listSlos.mockResolvedValue(slos)
    await fill(latency ? '250' : '99', latency)
    await says(words)
    expect(screen.getByRole('button', { name: 'Create SLO' })).toBeEnabled()
  })

  it("names no SLO of another kind, operation or service", async () => {
    listSlos.mockResolvedValue([
      existing({ slo_type: 'latency' }),
      existing({ operation_name: 'orders.created process' }),
      existing({ operation_name: null }),
      existing({ service_name: 'mailer' }),
    ])
    await fill('99')
    await says('the budget would already be spent')
    expect(text()).not.toContain('already has')
  })
})

// A link can open it with a service and operation filled in; each is kept only if its list offers it
describe('CreateSloDialog with initial values', () => {
  const service = () => screen.getByLabelText('Service')
  const operation = () => screen.getByLabelText('Operation')
  const createButton = () => within(screen.getByRole('dialog')).getByRole('button', { name: 'Create SLO' })
  afterEach(() => vi.restoreAllMocks())

  /** Chooses checkout's POST /checkout by hand, as someone would once a value was dropped, and finds it ready to save */
  async function chooseByHand() {
    await userEvent.selectOptions(service(), 'checkout')
    expect(operation()).toHaveValue('')
    await userEvent.selectOptions(operation(), 'POST /checkout')
    expect(createButton()).toBeEnabled()
  }

  /** An SLO already on the dropped operation, so a dialog that kept it out of sight would name it */
  function sloOn(service_name: string, operation_name: string) {
    vi.spyOn(api, 'listSlos').mockResolvedValue([
      { id: 's', service_name, operation_name, slo_type: 'availability', statement_short: '95.5%' } as SloInfo,
    ])
  }
  /** Lets the SLO list come in, as the sentence on SLOs already there waits for it */
  const settle = () => act(() => new Promise(resolve => setTimeout(resolve, 10)))

  it('opens with the service and operation filled in, ready to save, and the rest as it always opens', () => {
    renderDialog({ service: 'checkout', operation: 'POST /checkout' })

    expect(service()).toHaveValue('checkout')
    expect(operation()).toHaveValue('POST /checkout')
    expect(screen.getByRole('radio', { name: 'Availability' })).toBeChecked()
    expect(screen.getByLabelText('Availability target')).toHaveValue('99.9')
    expect(screen.getByLabelText('Window')).toHaveValue('30')
    expect(createButton()).toBeEnabled()
  })

  it('opens with only the service filled in when no operation is given', () => {
    renderDialog({ service: 'checkout' })

    expect(service()).toHaveValue('checkout')
    expect(operation()).toHaveValue('')
    expect(operation()).toBeEnabled()
    expect(createButton()).toBeDisabled()
  })

  it("drops a service the list doesn't offer, and its operation with it", async () => {
    renderDialog({ service: 'nowhere', operation: 'POST /checkout' })

    expect(service()).toHaveValue('')
    expect(service()).toHaveDisplayValue('Choose a service')
    expect(operation()).toHaveValue('')
    expect(operation()).toHaveDisplayValue('Choose a service first')
    expect(operation()).toBeDisabled()
    expect(createButton()).toBeDisabled()
    await chooseByHand()
  })

  it("drops both when the service list didn't load", () => {
    servicesFailed = true
    renderDialog({ service: 'checkout', operation: 'POST /checkout' })

    expect(service()).toHaveValue('')
    expect(service()).toHaveDisplayValue('Choose a service')
    expect(operation()).toHaveValue('')
    expect(operation()).toHaveDisplayValue('Choose a service first')
    expect(operation()).toBeDisabled()
    expect(createButton()).toBeDisabled()
  })

  it('drops an operation given without a service', async () => {
    renderDialog({ operation: 'POST /checkout' })

    expect(service()).toHaveValue('')
    expect(operation()).toHaveValue('')
    expect(operation()).toHaveDisplayValue('Choose a service first')
    expect(operation()).toBeDisabled()
    expect(createButton()).toBeDisabled()
    await chooseByHand()
  })

  it.each([
    ['the service has no such operation', 'checkout', 'GET /nowhere'],
    ['the operation is a call out, not where requests come in', 'checkout', 'POST /v1/charges'],
    ['the operation is inner work', 'checkout', 'SELECT orders'],
    ["the service's detail didn't load", 'flaky', 'POST /checkout'],
  ])("drops the operation when %s, keeping the service", async (_case, name, op) => {
    sloOn(name, op)
    renderDialog({ service: name, operation: op })
    await settle()

    expect(service()).toHaveValue(name)
    expect(operation()).toHaveValue('')
    expect(operation()).toHaveDisplayValue('Choose an operation')
    expect(screen.queryByText(/already has/)).not.toBeInTheDocument()
    expect(createButton()).toBeDisabled()
    await chooseByHand()
  })

  it('keeps both while their lists load, and fills them in once they have', () => {
    servicesLoading = true
    detailsLoading = ['checkout']
    const { reload } = renderDialog({ service: 'checkout', operation: 'orders.created process' })
    // Neither is on screen yet, so neither can be saved
    expect(createButton()).toBeDisabled()

    servicesLoading = false
    reload()
    expect(service()).toHaveValue('checkout')
    expect(operation()).toBeDisabled()
    expect(createButton()).toBeDisabled()

    detailsLoading = []
    reload()
    expect(service()).toHaveValue('checkout')
    expect(operation()).toHaveValue('orders.created process')
    expect(createButton()).toBeEnabled()
  })

  it("drops a service once the list loads without it", async () => {
    servicesLoading = true
    const { reload } = renderDialog({ service: 'nowhere', operation: 'POST /checkout' })
    servicesLoading = false
    reload()

    expect(service()).toHaveDisplayValue('Choose a service')
    expect(operation()).toHaveValue('')
    expect(operation()).toHaveDisplayValue('Choose a service first')
    expect(createButton()).toBeDisabled() // nothing it doesn't show is kept to save
    await chooseByHand()
  })

  it("drops an operation once the service's detail loads without it", async () => {
    sloOn('checkout', 'GET /nowhere')
    detailsLoading = ['checkout']
    const { reload } = renderDialog({ service: 'checkout', operation: 'GET /nowhere' })
    detailsLoading = []
    reload()
    await settle()

    expect(service()).toHaveValue('checkout')
    expect(operation()).toHaveValue('')
    expect(operation()).toHaveDisplayValue('Choose an operation')
    expect(operation()).toBeEnabled()
    expect(screen.queryByText(/already has/)).not.toBeInTheDocument()
    expect(createButton()).toBeDisabled()
    await chooseByHand()
  })

  it('saves what it was opened with', async () => {
    const create = vi.spyOn(api, 'createSlo').mockResolvedValue({ id: 'slo-new' } as SloInfo)
    renderDialog({ service: 'checkout', operation: 'POST /checkout' })
    await userEvent.click(createButton())

    expect(create).toHaveBeenCalledWith(
      expect.objectContaining({ service_name: 'checkout', operation_name: 'POST /checkout', slo_type: 'availability', window_days: 30 }),
    )
  })
})

/** The SLOs page, cut down to its Create SLO button and dialog. */
function SloList() {
  const [open, setOpen] = useState(false)
  return (
    <>
      <button onClick={() => setOpen(true)}>New SLO</button>
      <CreateSloDialog open={open} onClose={() => setOpen(false)} />
    </>
  )
}

/** The SLOs page at /slos, and `newSlo` as the SLO page, under a Suspense boundary as App.tsx has. */
function renderPages(newSlo: ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={['/slos']}>
        <Suspense fallback={<p>Loading</p>}>
          <Routes>
            <Route path="/slos" element={<SloList />} />
            <Route path="/slos/:id" element={newSlo} />
          </Routes>
        </Suspense>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

/** Opens Create SLO from its button, fills it in for checkout and saves; gives back the button. */
async function openAndSave() {
  const opener = screen.getByRole('button', { name: 'New SLO' })
  await userEvent.click(opener)
  const dialog = screen.getByRole('dialog', { name: 'Create SLO' })
  await userEvent.selectOptions(within(dialog).getByLabelText('Service'), 'checkout')
  await userEvent.selectOptions(within(dialog).getByLabelText('Operation'), 'POST /checkout')
  await userEvent.click(within(dialog).getByRole('button', { name: 'Create SLO' }))
  return opener
}

/** Waits for the dialog to go, and for Radix's move of focus on close, which runs after a 0 ms timer. */
async function closed() {
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  await act(() => new Promise(resolve => setTimeout(resolve, 10)))
}
