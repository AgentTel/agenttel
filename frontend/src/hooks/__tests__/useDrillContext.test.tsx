import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { renderHook, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { stubApi, type ApiStub } from '@/test/apiStub'
import { HOUR, OUTAGE_ACTIVITY, OUTAGE_CORRECTION, OUTAGE_DEPLOY, Q, at, auditRow, paymentsSlo, serveDrill } from '@/test/drillFixtures'
import { useDrillActivity, useDrillChanges, type DrillSubject, type PageDeploys } from '../useDrillContext'

// What any chart's panel shows beside its own figures, keyed by the service, the SLO and the selection: on an SLO's
// chart this SLO's rows and corrections, on a service's chart every row of the service and its deploys.

const from = at(12, 14, 30)
/** The activity read: the audit read that names no action. */
const activityRead = (stub: ApiStub) => stub.callsTo('GET /api/audit').find(c => !c.query.get('action'))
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
    // The list is this SLO's, as its empty line says
    expect(result.current.activity.forSlo).toBe(true)
    expect(result.current.activity.to).toBe(from + Q + HOUR)
    expect(result.current.changes.rows.map(r => r.kind)).toEqual(['deploy', 'correction'])
    const alertReads = api.callsTo('GET /api/audit').filter(c => c.query.get('action') === 'burn_rate_alert')
    expect(alertReads).toHaveLength(1)
    // The API keeps this SLO's rows and those naming none (slo), so another SLO's at 14:40 isn't read
    expect(activityRead(api)?.query.get('slo')).toBe(paymentsSlo.id)
    expect(activityRead(api)?.query.get('limit')).toBe('101')
    // And the 10 newest alerts before the selection that name this SLO or none, whatever another SLO raised after: on a
    // service-wide SLO's chart, not its operations' alerts, which the list's read takes
    expect(alertReads[0]?.query.get('slo')).toBe(paymentsSlo.id)
    expect(alertReads[0]?.query.get('operation_alerts')).toBe('false')
    expect(alertReads[0]?.query.get('limit')).toBe('10')
    expect(activityRead(api)?.query.has('operation_alerts')).toBe(false)
  })

  it('on an SLO’s chart: an alert listing it after another SLO, behind 10 newer of that SLO’s, is its alert, with its own window', async () => {
    // As the SLO agent writes one: the worst SLO's fields on top, and every SLO it was raised for in slos
    const cart = { slo_id: 'slo-cart', alert_window: { long_window_hours: 1 } }
    const listed = auditRow('alert-listed', at(12, 14), {
      input_data: { ...cart, slos: [cart, { slo_id: paymentsSlo.id, alert_window: { long_window_hours: 6 } }] },
    })
    const newer = Array.from({ length: 10 }, (_, i) => auditRow(`alert-cart-${i}`, at(12, 14, 5 + i), { input_data: cart }))
    serveDrill(api, { [from]: { alerts: [listed, ...newer] } })
    const { result } = renderHook(() => useDrillActivity({ service: 'checkout', sloId: paymentsSlo.id, from, to: from + Q }), { wrapper })
    await waitFor(() => expect(result.current.pending).toBe(false))
    expect(result.current.earlierAlerts).toEqual([{ entry: listed, hours: 6 }])
  })

  it('on a service’s chart: every row of the service and its deploys; no SLO’s alert or corrections are read', async () => {
    const { result } = both({ service: 'checkout', from, to: from + Q })
    await waitFor(() => expect(result.current.activity.pending || result.current.changes.pending).toBe(false))
    expect(result.current.activity.rows.map(r => r.id)).toEqual(['a-alert', 'a-other', 'a-correction'])
    expect(result.current.activity.forSlo).toBe(false)
    expect(activityRead(api)?.query.has('slo')).toBe(false)
    expect(activityRead(api)?.query.get('limit')).toBe('101')
    expect(result.current.activity.earlierAlerts).toEqual([])
    expect(result.current.changes.rows.map(r => r.kind)).toEqual(['deploy'])
    expect(api.callsTo('GET /api/audit').filter(c => c.query.get('action'))).toEqual([])
    expect(api.callsTo('GET /api/slos/:id/correction-windows')).toEqual([])
  })

  it('two SLOs’ charts of one service read their own rows', async () => {
    const { result } = renderHook(
      () => ({
        payments: useDrillActivity({ service: 'checkout', sloId: paymentsSlo.id, from, to: from + Q }),
        cart: useDrillActivity({ service: 'checkout', sloId: 'slo-cart', from, to: from + Q }),
      }),
      { wrapper },
    )
    await waitFor(() => expect(result.current.payments.pending || result.current.cart.pending).toBe(false))
    expect(result.current.payments.rows.map(r => r.id)).toEqual(['a-alert', 'a-correction'])
    expect(result.current.cart.rows.map(r => r.id)).toEqual(['a-other'])
  })

  describe('past the 100 rows read', () => {
    /** A row at `when` naming what `input` names: an SLO, or none. */
    const note = (id: string, when: number, input: Record<string, unknown>) =>
      auditRow(id, when, { action_type: 'note', action_label: 'Noted', description: id, input_data: input })
    /**
     * The service's log from 14:30:05: `n` rows for this SLO's list a second apart, every fifth naming no SLO, and
     * another SLO's half a second after each.
     */
    const log = (n: number) =>
      Array.from({ length: n }, (_, i) => [
        note(`r-${i}`, from + 5000 + i * 1000, i % 5 === 0 ? {} : { slo_id: paymentsSlo.id }),
        note(`cart-${i}`, from + 5500 + i * 1000, { slos: [{ slo_id: 'slo-cart' }] }),
      ]).flat()
    const activityOf = async (n: number) => {
      serveDrill(api, { [from]: { activity: log(n) } })
      const { result } = renderHook(() => useDrillActivity({ service: 'checkout', sloId: paymentsSlo.id, from, to: from + Q }), { wrapper })
      await waitFor(() => expect(result.current.pending).toBe(false))
      return result.current
    }

    it('lists each of the 100 rows read, and the 101st is the first one it leaves out', async () => {
      const activity = await activityOf(120)
      expect(activity.rows.map(r => r.id)).toEqual(Array.from({ length: 100 }, (_, i) => `r-${i}`))
      expect(activity.more).toBe(true)
      expect(activity.leftOut).toBe(log(120)[200]?.timestamp)
      expect(activity.readTimes).toEqual(activity.rows.map(r => r.timestamp))
    })

    it('with 100 rows for its list, it has them all: no more, and none left out', async () => {
      const activity = await activityOf(100)
      expect(activity.rows).toHaveLength(100)
      expect(activity.more).toBe(false)
      expect(activity.leftOut).toBeNull()
    })
  })
})
