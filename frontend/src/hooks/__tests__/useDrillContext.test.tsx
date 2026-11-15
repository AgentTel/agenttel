import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { renderHook, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { AuditEntryInfo } from '@/api/client'
import { ok, stubApi, type ApiStub } from '@/test/apiStub'
import { HOUR, OUTAGE_ACTIVITY, OUTAGE_CORRECTION, OUTAGE_DEPLOY, Q, at, auditRow, paymentsSlo, serveDrill } from '@/test/drillFixtures'
import { useDrillActivity, useDrillChanges, type DrillSubject, type PageDeploys } from '../useDrillContext'

// What any chart's panel shows beside its own figures, keyed by the service and the selection: on an SLO's
// chart this SLO's rows and corrections, on a service's chart every row of the service and its deploys.

const from = at(12, 14, 30)
const NO_PAGE_DEPLOYS: PageDeploys = { data: undefined, pending: false, from: 0, to: 0, readAt: 0 }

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
    const { result } = both({ service: 'checkout', sloId: paymentsSlo.id, from, to: from + Q })
    await waitFor(() => expect(result.current.activity.pending || result.current.changes.pending).toBe(false))
    expect(result.current.activity.rows.map(r => r.id)).toEqual(['a-alert', 'a-correction'])
    expect(result.current.activity.to).toBe(from + Q + HOUR)
    expect(result.current.changes.rows.map(r => r.kind)).toEqual(['deploy', 'correction'])
    expect(api.callsTo('GET /api/audit').filter(c => c.query.get('action') === 'burn_rate_alert')).toHaveLength(1)
  })

  it('on a service’s chart: every row of the service and its deploys; no SLO’s alert or corrections are read', async () => {
    const { result } = both({ service: 'checkout', from, to: from + Q })
    await waitFor(() => expect(result.current.activity.pending || result.current.changes.pending).toBe(false))
    expect(result.current.activity.rows.map(r => r.id)).toEqual(['a-alert', 'a-other', 'a-correction'])
    expect(result.current.activity.earlierAlert).toBeNull()
    expect(result.current.changes.rows.map(r => r.kind)).toEqual(['deploy'])
    expect(api.callsTo('GET /api/audit').filter(c => c.query.get('action'))).toEqual([])
    expect(api.callsTo('GET /api/slos/:id/correction-windows')).toEqual([])
  })

  describe('past the 100 rows read', () => {
    /** A row at `when` naming what `input` names: an SLO, or none. */
    const note = (id: string, when: number, input: Record<string, unknown>) =>
      auditRow(id, when, { action_type: 'note', action_label: 'Noted', description: id, input_data: input })
    // The first one read another SLO's, the other 99 this SLO's, a second apart from 14:30:05
    const hundred = Array.from({ length: 100 }, (_, i) => note(`r-${i}`, from + 5000 + i * 1000, { slo_id: i === 0 ? 'slo-cart' : paymentsSlo.id }))
    /** This SLO's activity over 14:30 to 14:45, with `next` in the log after the 100: one more than the list reads. */
    const activityWith = async (next: AuditEntryInfo) => {
      const log = [...hundred, next]
      serveDrill(api, { [from]: { activity: req => ok(log.slice(0, Number(req.query.get('limit')))) } })
      const { result } = renderHook(() => useDrillActivity({ service: 'checkout', sloId: paymentsSlo.id, from, to: from + Q }), { wrapper })
      await waitFor(() => expect(result.current.pending).toBe(false))
      return result.current
    }

    it.each([
      ['naming this SLO', { slo_id: paymentsSlo.id }],
      ['naming none', {}],
    ])('the first row the list leaves out is the next one, %s: this SLO’s list would show it', async (_, input) => {
      const next = note('next', at(12, 14, 50), input)
      const activity = await activityWith(next)
      expect(activity.rows).toHaveLength(99)
      expect(activity.more).toBe(true)
      expect(activity.leftOut).toBe(next.timestamp)
    })

    it('not the next one naming another SLO: the list still stops, and its own next row is further on, unread', async () => {
      const activity = await activityWith(note('next', at(12, 14, 50), { slos: [{ slo_id: 'slo-cart' }] }))
      expect(activity.rows).toHaveLength(99)
      expect(activity.more).toBe(true)
      expect(activity.leftOut).toBeNull()
    })

    it('the times of the 100 read, of any SLO, shown or not: a later start reads past each of them', async () => {
      const activity = await activityWith(note('next', at(12, 14, 50), {}))
      expect(activity.rows[0]?.id).toBe('r-1')
      expect(activity.readTimes).toEqual(hundred.map(r => r.timestamp))
    })
  })
})
