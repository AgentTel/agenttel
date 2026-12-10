import { lazy, Suspense, useState, type ComponentType, type ReactNode } from 'react'
import { describe, it, expect, vi } from 'vitest'
import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { api, type OperationInfo, type SloInfo } from '@/api/client'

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

vi.mock('@/hooks/useServices', () => ({
  useServices: () => ({
    data: ['checkout', 'mailer', 'fresh', 'flaky'].map(name => ({ name, tier: 'critical', first_seen: null, last_seen: null })),
  }),
  useService: (name: string) =>
    !name
      ? { data: undefined, isLoading: false, isSuccess: false, isError: false }
      : name === 'flaky'
        ? { data: undefined, isLoading: false, isSuccess: false, isError: true, error: new Error('API error: 503') }
        : { data: { name, operations: OPERATIONS[name] }, isLoading: false, isSuccess: true, isError: false },
}))
vi.mock('@/hooks/useAgentInsights', () => ({ useBenchmarks: () => ({ data: undefined }) }))

import { CreateSloDialog } from '../CreateSloDialog'

function renderDialog() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <CreateSloDialog open onClose={() => {}} />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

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

  // UX's words (PR 452): one hint for a service with none at all, one for a service whose operations are all calls out
  // or inner work, and none when its detail didn't load, as nothing can be said about what was seen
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
