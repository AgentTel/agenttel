import { describe, it, expect } from 'vitest'
import type { ErrorBudgetServiceStatus, SloInfo, WarmingUpHold } from '@/api/client'
import { formatWhen } from '@/lib/format'
import { deployAnswer } from '../deployAdvice'

const BUDGET = { service: 'checkout', zone: 'yellow', is_frozen: false, min_budget_remaining: 40 } as unknown as ErrorBudgetServiceStatus

function slo(hours: number): SloInfo {
  return {
    id: 's',
    service_name: 'checkout',
    budget_status: 'at_risk',
    budget_warming_up: false,
    budget_remaining: 0.4,
    budget_exhaustion_hours: hours,
    burn_rate: 2,
  } as unknown as SloInfo
}

describe('deployAnswer', () => {
  it('says when the budget runs out as a figure said roughly: rounded, not rounded down', () => {
    expect(deployAnswer([BUDGET], [slo(16.2)])?.facts).toEqual(['40.0% of budget left', 'runs out in about 16 h at this burn'])
    expect(deployAnswer([BUDGET], [slo(16.6)])?.facts).toEqual(['40.0% of budget left', 'runs out in about 17 h at this burn'])
    expect(deployAnswer([BUDGET], [slo(47.6)])?.facts).toContain('runs out in about 2 d at this burn')
  })
})

// A budget measured over less than its SLO's window says so, as the agent's messages do
describe('deployAnswer over a budget that covers less than its window', () => {
  const NOW = new Date('2026-10-29T12:00:00.000Z')
  const since = (hours: number) => new Date(NOW.getTime() - hours * 3_600_000).toISOString()
  const covering = (covered: string | null) =>
    ({ ...slo(16.2), window_days: 30, budget_remaining: 0.177, budget_covered_from: covered }) as unknown as SloInfo

  it.each([
    ['1.1 of 30 days', since(26.4), '17.7% of budget left (measured over 1.1 of 30 days)'],
    ['18 hours of 30 days', since(18.2), '17.7% of budget left (measured over 18 hours of 30 days)'],
    ['the whole window', null, '17.7% of budget left'],
  ])('%s', (_, covered, fact) => {
    expect(deployAnswer([BUDGET], [covering(covered)], NOW)?.facts[0]).toBe(fact)
  })

  it('says the span of the SLO whose figure it gives, the tightest', () => {
    const tight = { ...covering(since(26.4)), id: 'tight', budget_remaining: 0.177 } as SloInfo
    const roomy = { ...covering(since(5)), id: 'roomy', budget_remaining: 0.9 } as SloInfo
    expect(deployAnswer([BUDGET], [roomy, tight], NOW)?.facts[0]).toBe('17.7% of budget left (measured over 1.1 of 30 days)')
  })

  it("says the span in that SLO's own window", () => {
    const week = { ...covering(since(26.4)), window_days: 7, budget_remaining: 0.4 } as SloInfo
    expect(deployAnswer([BUDGET], [week], NOW)?.facts[0]).toBe('40.0% of budget left (measured over 1.1 of 7 days)')
  })

  it('says the span after the tightest service when several are safe', () => {
    const safe = (service: string, left: number) =>
      ({ service, zone: 'green', is_frozen: false, min_budget_remaining: left }) as unknown as ErrorBudgetServiceStatus
    const tight = { ...covering(since(26.4)), budget_status: 'healthy', budget_remaining: 0.4 } as SloInfo
    expect(deployAnswer([safe('checkout', 40), safe('orders', 90)], [tight], NOW)?.facts[0]).toBe(
      'tightest is checkout: 40.0% of budget left (measured over 1.1 of 30 days)',
    )
  })
})

// A budget still warming up with a critical burn alert holds its service's deploys: the API's warming_up_holds
describe('deployAnswer with a service a warming budget holds', () => {
  const NOW = new Date()
  const row = (service: string, zone: ErrorBudgetServiceStatus['zone'], left: number, headline = `Safe to deploy ${service}`) =>
    ({ service, zone, is_frozen: false, min_budget_remaining: left, headline }) as unknown as ErrorBudgetServiceStatus
  const hold = (service: string, left: number, slo_id = `w-${service}`): WarmingUpHold => ({
    service,
    slo_id,
    headline: `Hold deploys to ${service}`,
    min_budget_remaining: left,
  })
  const warming = (service: string, left: number, over: Partial<SloInfo> = {}) =>
    ({
      id: `w-${service}`,
      service_name: service,
      window_days: 30,
      budget_status: 'warming_up',
      budget_warming_up: true,
      budget_remaining: left,
      budget_exhaustion_hours: 0.1,
      budget_covered_from: new Date(NOW.getTime() - 40 * 60_000).toISOString(),
      burn_rate: 158,
      ...over,
    }) as unknown as SloInfo

  it('holds with the holding budget, over its span, and that it is spent; never when it runs out', () => {
    const answer = deployAnswer([], [warming('checkout', 0)], NOW, [hold('checkout', 0)])
    expect(answer).toMatchObject({ tone: 'bad', headline: 'Hold deploys to checkout', allSafe: false, others: [], sloIsTightest: true })
    expect(answer?.facts).toEqual(['0% of budget left (measured over 40 minutes of 30 days)', 'budget spent'])
    expect(deployAnswer([], [warming('checkout', 0.4)], NOW, [hold('checkout', 40)])?.facts).toEqual([
      '40.0% of budget left (measured over 40 minutes of 30 days)',
      'held until the alert clears',
    ])
  })

  it('says when the alert cleared and what brings a spent budget back, as far as it is known', () => {
    const cleared = new Date(NOW.getTime() - 19 * 60_000).toISOString()
    const facts = (over: Partial<WarmingUpHold>) =>
      deployAnswer([], [warming('checkout', 0)], NOW, [{ ...hold('checkout', 0), ...over }])?.facts.slice(1)
    expect(facts({ alert_cleared_at: cleared, requests_to_recover: 1_141, hours_to_recover: 1.327 })).toEqual([
      'budget spent',
      `alert cleared ${formatWhen(cleared, NOW)}`,
      'back above 0% after about 1,200 more good requests, in about 2 h at its rate so far',
    ])
    expect(formatWhen(cleared, NOW)).toMatch(/^19 min ago · \d\d:\d\d$/)
    expect(facts({ requests_to_recover: 5, hours_to_recover: 0.4 })?.[1]).toBe('back above 0% after 5 more good requests, in about 24 min at its rate so far')
    // The SLO's budget came back since the hold was read: no alert holds it
    expect(deployAnswer([], [warming('checkout', 0.002)], NOW, [{ ...hold('checkout', 0), requests_to_recover: 3 }])?.facts).toHaveLength(1)
    // No alert has fired, and no rate to go by
    expect(facts({ alert_cleared_at: null, requests_to_recover: 1_140, hours_to_recover: null })).toEqual([
      'budget spent',
      'back above 0% after about 1,200 more good requests',
    ])
    // The counts, as Ask Agent writes them (test_hold_recovery.py)
    for (const [n, said] of [
      [1, '1 more good request'],
      [9, '9 more good requests'],
      [10, 'about 10 more good requests'],
      [47, 'about 47 more good requests'],
      [101, 'about 110 more good requests'],
      [996, 'about 1,000 more good requests'],
      [1_200, 'about 1,200 more good requests'],
      [123_456, 'about 130,000 more good requests'],
    ] as const) {
      expect(facts({ requests_to_recover: n })).toEqual(['budget spent', `back above 0% after ${said}`])
    }
  })

  it("holds over a row an older SLO sets green, yellow or orange, and calls the SLO tightest only when it is", () => {
    for (const zone of ['green', 'yellow', 'orange'] as const) {
      const older = { id: 'old', service_name: 'checkout', budget_status: 'at_risk', budget_remaining: 0.3 } as unknown as SloInfo
      const answer = deployAnswer([row('checkout', zone, 30, 'Hold deploys to checkout')], [older, warming('checkout', 0.4)], NOW, [hold('checkout', 40)])
      expect(answer).toMatchObject({ tone: 'bad', headline: 'Hold deploys to checkout', others: [], sloIsTightest: false })
      expect(answer?.slo?.id).toBe('w-checkout')
    }
  })

  it('ranks a held service as red, by its holding budget, then name; a held one is never safe', () => {
    const slos = [warming('checkout', 0), warming('payments', 0.4)]
    // Held at 0% beats red at 8%; red at 0% beats held at 40%
    expect(deployAnswer([row('orders', 'red', 8)], slos, NOW, [hold('checkout', 0)])?.headline).toBe('Hold deploys to checkout')
    expect(deployAnswer([row('orders', 'red', 0, 'Hold deploys to orders')], slos, NOW, [hold('payments', 40)])?.headline).toBe('Hold deploys to orders')
    // The others: every service judged or held but the one in the headline, each once, a held one as red
    const answer = deployAnswer([row('storefront', 'green', 90), row('payments', 'green', 80, 'Hold deploys to payments')], slos, NOW, [
      hold('checkout', 0),
      hold('payments', 40),
    ])
    expect(answer?.headline).toBe('Hold deploys to checkout')
    expect(answer?.others).toEqual(['red', 'green'])
    expect(deployAnswer([row('storefront', 'green', 90)], slos, NOW, [hold('checkout', 0)])?.others).toEqual(['green'])
    expect(deployAnswer([row('checkout', 'green', 40), row('orders', 'green', 90)], [], NOW, [])?.others).toEqual(['green'])
  })

  it('keeps every answer as it was with nothing held', () => {
    const answer = deployAnswer([row('checkout', 'green', 40), row('orders', 'green', 90)], [], NOW, [])
    expect(answer).toMatchObject({ headline: 'Safe to deploy all 2 services', allSafe: true })
    expect(deployAnswer([], [], NOW, [])).toBeNull()
  })
})
