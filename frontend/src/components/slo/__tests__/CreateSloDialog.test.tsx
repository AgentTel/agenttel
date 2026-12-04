import { describe, it, expect, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import type { OperationInfo } from '@/api/client'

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
})
