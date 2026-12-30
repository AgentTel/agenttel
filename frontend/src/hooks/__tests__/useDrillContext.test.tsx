import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { renderHook, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { failed, stubApi, type ApiStub } from '@/test/apiStub'
import { HOUR, OUTAGE_ACTIVITY, OUTAGE_CORRECTION, OUTAGE_DEPLOY, Q, at, auditRow, clearRow, paymentsSlo, serveDrill } from '@/test/drillFixtures'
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
    // And the 50 newest alerts before the selection that name this SLO or none, whatever another SLO raised after: on a
    // service-wide SLO's chart, not its operations' alerts, which the list's read takes
    expect(alertReads[0]?.query.get('slo')).toBe(paymentsSlo.id)
    expect(alertReads[0]?.query.get('operation_alerts')).toBe('false')
    expect(alertReads[0]?.query.get('limit')).toBe('50')
    expect(activityRead(api)?.query.has('operation_alerts')).toBe(false)
    // The clears that may have ended those alerts, read the same way
    const clearReads = api.callsTo('GET /api/audit').filter(c => c.query.get('action') === 'burn_rate_alert_cleared')
    expect(clearReads.map(c => [c.query.get('slo'), c.query.get('operation_alerts'), c.query.get('to'), c.query.get('limit')])).toEqual([
      [paymentsSlo.id, 'false', alertReads[0]?.query.get('to'), '100'],
    ])
  })

  it('on an SLO’s chart: an alert listing it after another SLO, behind 50 newer of that SLO’s, is its alert, with its own window', async () => {
    // As the SLO agent writes one: the worst SLO's fields on top, and every SLO it was raised for in slos
    const cart = { slo_id: 'slo-cart', alert_window: { long_window_hours: 1 } }
    const listed = auditRow('alert-listed', at(12, 14), {
      input_data: { ...cart, slos: [cart, { slo_id: paymentsSlo.id, alert_window: { long_window_hours: 6 } }] },
    })
    const newer = Array.from({ length: 50 }, (_, i) => auditRow(`alert-cart-${i}`, at(12, 14, 5) + i * 1000, { input_data: cart }))
    serveDrill(api, { [from]: { alerts: [listed, ...newer] } })
    const { result } = renderHook(() => useDrillActivity({ service: 'checkout', sloId: paymentsSlo.id, from, to: from + Q }), { wrapper })
    await waitFor(() => expect(result.current.pending).toBe(false))
    expect(result.current.earlierAlerts).toEqual([{ entry: listed, hours: 6 }])
  })

  describe('an earlier alert that cleared before the selection', () => {
    const own = (severity: string, hours = 1) => ({ slo_id: paymentsSlo.id, severity, alert_window: { long_window_hours: hours } })
    /** An alert of this SLO's, with the severity the agent gives each SLO it lists. */
    const raised = (id: string, when: number, severity = 'critical', hours = 1, overrides = {}) =>
      auditRow(id, when, { input_data: { ...own(severity, hours), slos: [own(severity, hours)] }, ...overrides })
    const earlier = async (answers: Parameters<typeof serveDrill>[1][number]) => {
      serveDrill(api, { [from]: answers })
      const { result } = renderHook(() => useDrillActivity({ service: 'checkout', sloId: paymentsSlo.id, from, to: from + Q }), { wrapper })
      await waitFor(() => expect(result.current.pending).toBe(false))
      return { ids: result.current.earlierAlerts.map(a => a.entry.id), failed: result.current.failed }
    }

    it('is left out: the burn can be raised again at once', async () => {
      expect((await earlier({ alerts: [raised('a', at(12, 14, 5))], clears: [clearRow('c', at(12, 14, 15), ['critical'])] })).ids).toEqual([])
    })

    it('gives way to the alert raised when the burn came back', async () => {
      const alerts = [raised('a', at(12, 14, 5)), raised('again', at(12, 14, 20))]
      expect((await earlier({ alerts, clears: [clearRow('c', at(12, 14, 15), ['critical'])] })).ids).toEqual(['again'])
    })

    it('leaves the other severities’ alerts listed', async () => {
      const alerts = [raised('high', at(12, 14), 'high', 6), raised('critical', at(12, 14, 5))]
      expect((await earlier({ alerts, clears: [clearRow('c', at(12, 14, 15), ['critical'])] })).ids).toEqual(['high'])
      expect((await earlier({ alerts, clears: [clearRow('c', at(12, 14, 15), ['critical', 'high'])] })).ids).toEqual([])
    })

    it('doesn’t take the place of an older one still open, however often the burn came back', async () => {
      const starts = Array.from({ length: 45 }, (_, i) => at(12, 8, 50) + i * 7 * 60_000)
      const alerts = [raised('high', at(12, 8, 40), 'high', 6), ...starts.map((when, i) => raised(`critical-${i}`, when))]
      const clears = starts.map((when, i) => clearRow(`c-${i}`, when + 6 * 60_000, ['critical']))
      expect((await earlier({ alerts, clears })).ids).toEqual(['high'])
      // With asks for clears among them, the clears that ran are still all read
      const asks = starts.map((when, i) => clearRow(`ask-${i}`, when + 5 * 60_000, ['critical'], { outcome: 'pending' }))
      expect((await earlier({ alerts, clears: [...clears, ...asks] })).ids).toEqual(['high'])
    })

    it('is found by this SLO’s own entry in a clear and an alert that list another SLO first', async () => {
      const cart = { slo_id: 'slo-cart', severity: 'high', alert_window: { long_window_hours: 6 } }
      const alert = auditRow('a', at(12, 14, 5), { input_data: { ...cart, slos: [cart, own('critical')] } })
      const clear = (cartEnds: string, ownEnds: string) => {
        const other = { slo_id: 'slo-cart', severities: [{ severity: cartEnds }] }
        return clearRow('c', at(12, 14, 15), [], { input_data: { ...other, slos: [other, { slo_id: paymentsSlo.id, severities: [{ severity: ownEnds }] }] } })
      }
      expect((await earlier({ alerts: [alert], clears: [clear('high', 'critical')] })).ids).toEqual([])
      expect((await earlier({ alerts: [alert], clears: [clear('critical', 'medium')] })).ids).toEqual(['a'])
    })

    it('stays listed when the clear came before it, or at the selection’s start or later', async () => {
      const alerts = [raised('a', at(12, 14, 5))]
      for (const when of [at(12, 14), from, at(12, 14, 40)]) {
        expect((await earlier({ alerts, clears: [clearRow('c', when, ['critical'])] })).ids).toEqual(['a'])
      }
    })

    it('stays listed when the clear didn’t run: asked for, refused, failed, or decided on by a person', async () => {
      const alerts = [raised('a', at(12, 14, 5))]
      const decision = { status: 'approved', outcome: 'executed', output_data: { approval_id: 'ap-1' } } as const
      for (const ended of [{ outcome: 'pending' }, { outcome: 'denied' }, { outcome: 'failed' }, decision] as const) {
        expect((await earlier({ alerts, clears: [clearRow('c', at(12, 14, 15), ['critical'], ended)] })).ids).toEqual(['a'])
      }
    })

    it('a clear only recorded ends an alert only recorded, not one really raised', async () => {
      const clears = [clearRow('c', at(12, 14, 15), ['critical'], { status: 'skipped', outcome: 'skipped' })]
      expect((await earlier({ alerts: [raised('a', at(12, 14, 5))], clears })).ids).toEqual(['a'])
      const recorded = raised('a', at(12, 14, 5), 'critical', 1, { status: 'skipped', outcome: 'skipped' })
      expect((await earlier({ alerts: [recorded], clears })).ids).toEqual([])
    })

    it('isn’t listed while the clears can’t be read, and the read has failed', async () => {
      const read = await earlier({ alerts: [raised('a', at(12, 14, 5))], clears: () => failed(422, 'The read is too costly: narrow it') })
      expect(read).toEqual({ ids: [], failed: true })
    })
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
