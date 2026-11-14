import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { renderHook, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { stubApi, type ApiStub } from '@/test/apiStub'
import { AS_OF, HOUR, OUTAGE_ACTIVITY, OUTAGE_CORRECTION, OUTAGE_DEPLOY, Q, at, iso, paymentsSlo, serveDrill } from '@/test/drillFixtures'
import { useDrillActivity, useDrillChanges, type DrillSubject, type PageDeploys } from '../useDrillContext'

// What any chart's panel shows beside its own figures, keyed by the service and the selection: on an SLO's
// chart this SLO's rows and corrections, on a service's chart every row of the service and its deploys.

const from = at(12, 14, 30)
const NO_PAGE_DEPLOYS: PageDeploys = { data: undefined, from: 0, to: 0, readAt: 0 }

let api: ApiStub

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>
}

function both(subject: DrillSubject) {
  return renderHook(() => ({ activity: useDrillActivity(subject), changes: useDrillChanges(subject, NO_PAGE_DEPLOYS) }), { wrapper })
}

beforeEach(() => {
  api = stubApi()
  serveDrill(api, { [from]: { activity: OUTAGE_ACTIVITY, deploys: [OUTAGE_DEPLOY], corrections: [OUTAGE_CORRECTION] } })
})
afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('useDrillActivity and useDrillChanges', () => {
  it('on an SLO’s chart: the rows that name this SLO or none, and its corrections', async () => {
    const { result } = both({ service: 'checkout', sloId: paymentsSlo.id, from, to: from + Q, readAt: iso(AS_OF) })
    await waitFor(() => expect(result.current.activity.pending || result.current.changes.pending).toBe(false))
    expect(result.current.activity.rows.map(r => r.id)).toEqual(['a-alert', 'a-correction'])
    expect(result.current.activity.to).toBe(from + Q + HOUR)
    expect(result.current.changes.rows.map(r => r.kind)).toEqual(['deploy', 'correction'])
    expect(api.callsTo('GET /api/audit').filter(c => c.query.get('action') === 'burn_rate_alert')).toHaveLength(1)
  })

  it('on a service’s chart: every row of the service and its deploys; no SLO’s alert or corrections are read', async () => {
    const { result } = both({ service: 'checkout', from, to: from + Q, readAt: iso(AS_OF) })
    await waitFor(() => expect(result.current.activity.pending || result.current.changes.pending).toBe(false))
    expect(result.current.activity.rows.map(r => r.id)).toEqual(['a-alert', 'a-other', 'a-correction'])
    expect(result.current.activity.earlierAlert).toBeNull()
    expect(result.current.changes.rows.map(r => r.kind)).toEqual(['deploy'])
    expect(api.callsTo('GET /api/audit').filter(c => c.query.get('action'))).toEqual([])
    expect(api.callsTo('GET /api/slos/:id/correction-windows')).toEqual([])
  })
})
