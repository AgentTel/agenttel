import { describe, it, expect } from 'vitest'
import { budgetIsMeasured, hoursUntilExhausted } from '../budget'

describe('budgetIsMeasured', () => {
  it('counts a budget with data that is past warming up', () => {
    expect(budgetIsMeasured({ has_data: true, warming_up: false })).toBe(true)
    // Older rows without the flags are measured budgets.
    expect(budgetIsMeasured({})).toBe(true)
  })

  it('never counts No data or Warming up', () => {
    expect(budgetIsMeasured({ has_data: false })).toBe(false)
    expect(budgetIsMeasured({ has_data: true, warming_up: true })).toBe(false)
  })
})

describe('hoursUntilExhausted', () => {
  it('matches the backend: remaining × window hours / burn', () => {
    // 50% left of a 30-day budget at 2× burn: 0.5 × 720 / 2 = 180 h (7 d 12 h).
    expect(hoursUntilExhausted(0.5, 2, 30)).toBe(180)
  })

  it('is null when the budget is not burning down', () => {
    expect(hoursUntilExhausted(0.5, 0, 30)).toBeNull()
    expect(hoursUntilExhausted(null, 2, 30)).toBeNull()
    expect(hoursUntilExhausted(0.5, undefined, 30)).toBeNull()
  })
})
