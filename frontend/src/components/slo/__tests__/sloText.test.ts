import { describe, it, expect } from 'vitest'
import type { SloInfo, StatusSegment } from '@/api/client'
import { parseTarget } from '../ModifyTargetDialog'
import {
  budgetHistoryNote,
  burnLinesText,
  burnRowQuiet,
  hoursOverTarget,
  runsOutText,
  sloDefinitionText,
  sloTitle,
  statusDetail,
  statusSentence,
  warmupHours,
  type Budget,
} from '../sloText'

const NOW = new Date('2026-10-29T15:30:00Z')
const H = 3_600_000

const checkout: SloInfo = {
  id: '01M5GJCX2CWBYV4CHT4XFGAJW9',
  name: 'checkout-availability-POST /checkout',
  service_name: 'checkout',
  operation_name: 'POST /checkout',
  slo_type: 'availability',
  target: 0.9789,
  window_days: 30,
}
const latency: SloInfo = { ...checkout, slo_type: 'latency', target: 725 }

function budget(over: Partial<Budget> = {}): Budget {
  return { budget_remaining: 0.749, burn_rate: 0.17, sli: 0.9947, status: 'healthy', ...over }
}

describe('SLO words', () => {
  it('titles an SLO by its operation and type, never its id', () => {
    expect(sloTitle(checkout)).toBe('POST /checkout availability')
    expect(sloTitle(latency)).toBe('POST /checkout latency')
    // A service-wide SLO has no operation of its own: its name is all there is
    expect(sloTitle({ ...checkout, operation_name: 'checkout', name: 'Checkout overall' })).toBe('Checkout overall')
  })

  it('says the target and its window in the SLO unit', () => {
    expect(sloDefinitionText(checkout)).toBe('97.89% availability · 30-day rolling')
    expect(sloDefinitionText(latency)).toBe('p99 under 725 ms · measured over the last hour')
  })

  it('names the firing alert by its windows', () => {
    const firing = budget({
      status: 'at_risk',
      firing_alert: { severity: 'high', long_window_hours: 6, short_window_minutes: 30, threshold: 6, long_burn_rate: 6.2, short_burn_rate: 7 },
      status_since: new Date(NOW.getTime() - 47 * 60_000).toISOString(),
    })
    expect(statusDetail(checkout, 'at_risk', firing, NOW)).toBe('6 h / 30 min alert firing')
    expect(statusSentence(checkout, 'at_risk', firing, NOW)).toMatch(
      /^At risk: the 6 h \/ 30 min alert has been firing since \d\d:\d\d \(47 min\)\. Errors ran at 6\.2× the sustainable rate over the last 6 h and 7× over the last 30 min\. Both are over the 6× line\.$/,
    )
    expect(statusDetail(checkout, 'at_risk', budget({ status: 'at_risk' }), NOW)).toBe('Under 20% of the budget left')
  })

  it('reads latency SLOs against their target, without a budget', () => {
    expect(statusDetail(latency, 'healthy', budget({ p99_ms: 659 }), NOW)).toBe('Within target')
    expect(statusDetail(latency, 'breached', budget({ p99_ms: 1600 }), NOW)).toBe('Over target')
    expect(statusSentence(latency, 'healthy', budget({ p99_ms: 659 }), NOW)).toMatch(/^Healthy: the last hour's p99 is 659 ms, under the 725 ms target\./)
  })

  it('never calls warming up or no data a full budget', () => {
    const warm = budget({ status: 'warming_up', warming_up: true, warming_up_until: new Date(NOW.getTime() + 15 * H).toISOString() })
    expect(warmupHours(warm.warming_up_until, NOW)).toBe(9)
    expect(statusDetail(checkout, 'warming_up', warm, NOW)).toBe('9 of 24 h of history · no budget warnings yet')
    expect(runsOutText('warming_up', warm, 30)).toBe('Runs out: too early to say')
    // A firing alert reads At risk, and the budget is still too young to project
    expect(runsOutText('at_risk', { ...warm, budget_remaining: 0, exhaustion_hours: 0 }, 30)).toBe('Runs out: too early to say')
    expect(statusDetail(checkout, 'no_data', null, NOW)).toBe('No requests in 30 days')
    expect(runsOutText('no_data', null, 30)).toBe('Runs out: nothing to project')
    expect(statusSentence(checkout, 'no_data', null, NOW)).toBe(
      'No data: nothing called POST /checkout in the last 30 days, so there is nothing to measure and nothing can alert.',
    )
  })

  it("says when the budget runs out from the API's exhaustion hours", () => {
    expect(runsOutText('at_risk', budget({ exhaustion_hours: 16.2 }), 30)).toBe('Runs out in 16 h at this rate')
    expect(runsOutText('healthy', budget({ exhaustion_hours: null }), 30)).toBe('Runs out: not at this rate')
    expect(runsOutText('healthy', budget({ exhaustion_hours: 1500 }), 30)).toBe('Runs out: not at this rate (about 63 days)')
    expect(runsOutText('breached', budget({ budget_remaining: 0 }), 30)).toBe('Runs out: already spent')
  })

  it('says there is no rate when the last hour had no requests, not that nothing is burning', () => {
    expect(runsOutText('healthy', budget({ burn_rate: null, exhaustion_hours: null }), 30)).toBe('Nothing counted in the last hour')
    expect(runsOutText('breached', budget({ burn_rate: null, budget_remaining: 0 }), 30)).toBe('Runs out: already spent')
  })
})

describe('status history', () => {
  const seg = (startH: number, hours: number, status: StatusSegment['status']): StatusSegment => ({
    start: new Date(NOW.getTime() - startH * H).toISOString(),
    end: new Date(NOW.getTime() - (startH - hours) * H).toISOString(),
    status,
    avg_sli: status === 'no_data' ? null : 600,
  })

  it('counts hours over target among the hours with requests', () => {
    expect(hoursOverTarget([seg(100, 10, 'no_data'), seg(90, 80, 'healthy'), seg(10, 2, 'at_risk'), seg(8, 1, 'breached')])).toEqual({
      over: 3,
      measured: 83,
    })
  })
})

describe('burn rows', () => {
  const row = { covered: true, enough_traffic: true, long_burn_rate: 1, short_burn_rate: 1, threshold: 6 }

  it('names why a row is not firing', () => {
    expect(burnRowQuiet(row)).toBe('No')
    expect(burnRowQuiet({ ...row, covered: false })).toBe('Not enough history')
    expect(burnRowQuiet({ ...row, enough_traffic: false })).toBe('No')
    expect(burnRowQuiet({ ...row, enough_traffic: false, long_burn_rate: 7, short_burn_rate: 7 })).toBe('Too few failures')
    expect(burnRowQuiet({ ...row, long_burn_rate: null })).toBe('No data')
    expect(burnRowQuiet({ ...row, covered: false, long_burn_rate: null })).toBe('Not enough history')
  })

  it('names the lines on the burn chart', () => {
    expect(burnLinesText([1])).toBe('line at 1×, the sustainable rate')
    expect(burnLinesText([1, 6])).toBe('lines at 1× and 6×')
    expect(burnLinesText([1, 6, 14.4])).toBe('lines at 1×, 6× and 14.4×')
  })
})

describe('burn-down note', () => {
  const at = (h: number) => new Date(NOW.getTime() - h * H).toISOString()

  it('is silent when every point rests on the whole window', () => {
    expect(budgetHistoryNote({ points: [{ at: at(6), budget_remaining: 0.8, partial: false }] }, NOW)).toBeNull()
  })

  it('ignores a null partial point: that is history running out, not a figure', () => {
    expect(
      budgetHistoryNote({ points: [{ at: at(6), budget_remaining: null, partial: true }, { at: at(0), budget_remaining: 0.8, partial: false }] }, NOW),
    ).toBeNull()
  })

  it('says the last point can swing on a young store', () => {
    expect(budgetHistoryNote({ points: [{ at: at(0), budget_remaining: 0.8, partial: true }] }, NOW)).toBe('over the history held so far, so it can swing')
  })

  it('says up to when points rest on part of the window', () => {
    const note = budgetHistoryNote(
      { points: [{ at: at(50), budget_remaining: 0.9, partial: true }, { at: at(0), budget_remaining: 0.8, partial: false }] },
      NOW,
    )
    expect(note).toMatch(/^points up to .* rest on part of the window$/)
  })
})

describe('status sentence, extra notes', () => {
  it('adds that the figures are old on a word the failed measurement kept, and that low traffic acts on nothing', () => {
    expect(
      statusSentence(checkout, 'breached', budget({ budget_remaining: 0, stale_since: NOW.toISOString(), computed_at: NOW.toISOString() }), NOW),
    ).toMatch(/The last measurement failed, so these figures are from /)
    expect(statusSentence(checkout, 'at_risk', budget({ low_traffic: true }), NOW)).toMatch(/Too few requests to act on, so no warning or freeze follows\.$/)
  })
})

describe('parseTarget', () => {
  it('takes availability as a percentage and sends the fraction', () => {
    expect(parseTarget('availability', '99.9')).toEqual({ value: 0.999, error: '' })
    expect(parseTarget('availability', '97.89 %')).toEqual({ value: 0.9789, error: '' })
    expect(parseTarget('availability', '99,95')).toEqual({ value: 0.9995, error: '' })
  })

  it('explains what is wrong with a typed availability target', () => {
    expect(parseTarget('availability', '0.999').error).toBe('That looks like a fraction. Enter a percentage: for 0.999, type 99.9.')
    expect(parseTarget('availability', '85').error).toBe('Enter a value between 90% and 99.999%.')
    expect(parseTarget('availability', '99.99999').error).toBe('Enter a value between 90% and 99.999%.')
    expect(parseTarget('availability', '99.9995').error).toBe('Enter a value between 90% and 99.999%.')
    expect(parseTarget('availability', '99.9x').error).toBe('Enter a number, like 99.9.')
    expect(parseTarget('availability', '').error).toBe('Enter a target, like 99.9.')
  })

  it('takes latency as whole milliseconds', () => {
    expect(parseTarget('latency', '750')).toEqual({ value: 750, error: '' })
    expect(parseTarget('latency', '750 ms')).toEqual({ value: 750, error: '' })
    expect(parseTarget('latency', '12.5').error).toBe('Enter whole milliseconds, like 750.')
    expect(parseTarget('latency', '0').error).toBe('Enter a target above 0 ms.')
  })

  it('says warming up holds back budget warnings and freezes, not burn alerts', () => {
    const until = new Date(NOW.getTime() + 15 * H).toISOString()
    const fixed =
      'Warming up: budgets swing on a few hours of data, so this SLO shows its numbers but raises no budget warnings or freezes until it has 24 h of history.'
    const alerts = 'Burn alerts can fire before then, once their windows fill.'
    expect(statusSentence(checkout, 'warming_up', budget({ warming_up: true, warming_up_until: until }), NOW)).toMatch(
      new RegExp(`^${fixed} Budget warnings and freezes start .+\\. ${alerts}$`),
    )
    expect(statusSentence(checkout, 'warming_up', budget({ warming_up: true, warming_up_until: null }), NOW)).toBe(`${fixed} ${alerts}`)
    expect(statusDetail(checkout, 'warming_up', budget({ warming_up: true, warming_up_until: null }), NOW)).toBe(
      'Numbers shown, no budget warnings yet',
    )
  })
})
