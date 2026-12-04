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

vi.mock('@/hooks/useServices', () => ({
  useServices: () => ({ data: [{ name: 'checkout', tier: 'critical', first_seen: null, last_seen: null }] }),
  useService: (name: string) => ({
    data: name
      ? {
          name,
          operations: [
            op('POST /checkout', true),
            op('GET /me', false),
            op('POST /v1/charges', false),
            op('SELECT orders', false),
            op('orders.created process', true),
          ],
        }
      : undefined,
    isLoading: false,
  }),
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

describe('CreateSloDialog', () => {
  it('offers only the operations requests come into', async () => {
    renderDialog()
    await userEvent.selectOptions(screen.getByLabelText('Service'), 'checkout')

    const offered = within(screen.getByLabelText('Operation'))
      .getAllByRole('option')
      .map(o => o.textContent)
    expect(offered).toEqual(['Choose an operation', 'POST /checkout', 'orders.created process'])
  })
})
