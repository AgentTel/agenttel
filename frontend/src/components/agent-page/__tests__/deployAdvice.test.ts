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
