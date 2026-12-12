import { describe, it, expect } from 'vitest'
import type { ErrorBudgetServiceStatus, SloInfo } from '@/api/client'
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
