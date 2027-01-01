import { describe, it, expect } from 'vitest'
import type { SloInfo } from '@/api/client'
import {
  atRiskLine,
  atRiskMarker,
  budgetHistoryNote,
  burnLinesText,
  burnRowQuiet,
  noDataText,
  runsOutText,
  sloDefinitionText,
  sloTitle,
  statusDetail,
  statusSentence,
  warmupHours,
  type Budget,
} from '../sloText'

// A local time, so the clocks in the words read the same in any time zone
const NOW = new Date(2026, 9, 29, 15, 30)
const H = 3_600_000

const checkout: SloInfo = {
  id: '01M5GJCX2CWBYV4CHT4XFGAJW9',
  name: 'checkout-availability-POST /checkout',
  service_name: 'checkout',
  operation_name: 'POST /checkout',
  slo_type: 'availability',
  target: 0.9789,
  objective: 0.9789,
  threshold_ms: null,
  statement: '97.89% availability',
  statement_short: '97.89%',
  bad_noun: 'failed requests',
  window_days: 30,
}
const latency: SloInfo = {
  ...checkout,
  slo_type: 'latency',
  target: 300,
  objective: 0.99,
  threshold_ms: 300,
  statement: '99% of requests under 300 ms',
  statement_short: '99% under 300 ms',
  bad_noun: 'slow requests',
}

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
    expect(sloDefinitionText(latency)).toBe('99% of requests under 300 ms · 30-day rolling')
  })

  it('names the firing alert by its windows', () => {
    const firing = budget({
      status: 'at_risk',
      firing_alert: { severity: 'high', long_window_hours: 6, short_window_minutes: 30, threshold: 6, long_burn_rate: 6.2, short_burn_rate: 7 },
      status_since: new Date(NOW.getTime() - 47 * 60_000).toISOString(),
    })
    expect(statusDetail(checkout, 'at_risk', firing, NOW)).toBe('6 h / 30 min alert firing')
    expect(statusSentence(checkout, 'at_risk', firing, NOW)).toMatch(
      /^At risk: the 6 h \/ 30 min alert has been firing since 14:43 \(47 min\)\. Errors ran at 6\.2× the sustainable rate over the last 6 h and 7× over the last 30 min\. Both are over the 6× line\.$/,
    )
    expect(statusDetail(checkout, 'at_risk', budget({ status: 'at_risk' }), NOW)).toBe('25% or less of the budget left')
  })

  it("says where a budget turns at risk: its service's own line, the one the Error Budget agent's zones read", () => {
    const low = (over: Partial<Budget> = {}) => budget({ status: 'at_risk', status_reason: 'low_budget', budget_remaining: 0.22, ...over })
    // A budget measured before it kept its line: the agent's default
    expect(statusDetail(checkout, 'at_risk', low(), NOW)).toBe('25% or less of the budget left')
    expect(statusSentence(checkout, 'at_risk', low(), NOW)).toBe('At risk: 25% or less of the budget is left.')
    expect(statusDetail(checkout, 'at_risk', low({ at_risk_line: null }), NOW)).toBe('25% or less of the budget left')
    expect(statusDetail(checkout, 'at_risk', low({ at_risk_line: 0.25 }), NOW)).toBe('25% or less of the budget left')
    const own = low({ at_risk_line: 0.4, budget_remaining: 0.35 })
    expect(statusDetail(checkout, 'at_risk', own, NOW)).toBe('40% or less of the budget left')
    expect(statusSentence(checkout, 'at_risk', own, NOW)).toBe('At risk: 40% or less of the budget is left.')
    expect(statusSentence(latency, 'at_risk', own, NOW)).toBe('At risk: 40% or less of the budget is left.')
    // 0.3 × 100 is 30.000000000000004, and a line off the whole percent keeps its tenth
    expect(statusDetail(checkout, 'at_risk', low({ at_risk_line: 0.3 }), NOW)).toBe('30% or less of the budget left')
    expect(statusDetail(checkout, 'at_risk', low({ at_risk_line: 0.125, budget_remaining: 0.1 }), NOW)).toBe('12.5% or less of the budget left')
    // The chart marker's words, and the budget bar's
    expect(atRiskLine(own)).toBe(0.4)
    expect(atRiskMarker(atRiskLine(own))).toBe('At risk at 40% or less')
    expect(atRiskMarker(atRiskLine(null))).toBe('At risk at 25% or less')
    // A line of 0 is a line, not one missing
    expect(atRiskLine(low({ at_risk_line: 0 }))).toBe(0)
    // An alert firing, or too few requests, keep their own words
    expect(statusDetail(checkout, 'at_risk', low({ at_risk_line: 0.4, status_reason: 'low_traffic', low_traffic: true }), NOW)).toBe('Too few requests to act on')
  })

  it('reads latency SLOs by what they count, with the same rules as availability', () => {
    expect(statusDetail(latency, 'healthy', budget(), NOW)).toBe('No burn alerts firing')
    expect(statusDetail(latency, 'breached', budget(), NOW)).toBe('Budget spent')
    expect(statusDetail(latency, 'no_data', null, NOW)).toBe('No requests in 30 days')
    expect(statusSentence(latency, 'healthy', budget({ sli: 0.9968 }), NOW)).toBe(
      'Healthy: 99.68% of requests were under 300 ms over the 30-day window, within the 99% objective, and no burn-rate alert is firing.',
    )
    expect(statusSentence(latency, 'breached', budget({ sli: 0.978, budget_remaining: 0 }), NOW)).toBe(
      'Breached: 97.80% of requests were under 300 ms over the 30-day window, below the 99% objective, so the error budget is spent.',
    )
    expect(statusSentence(latency, 'no_data', null, NOW)).toBe(
      'No data: nothing called POST /checkout in the last 30 days, so there is nothing to measure and nothing can alert.',
    )
    const firing = budget({
      status: 'at_risk',
      firing_alert: { severity: 'critical', long_window_hours: 1, short_window_minutes: 5, threshold: 14.4, long_burn_rate: 20, short_burn_rate: 22 },
    })
    expect(statusSentence(latency, 'at_risk', firing, NOW)).toMatch(/Slow requests ran at 20× the sustainable rate/)
  })

  it('says a low-traffic budget is at risk, with what was counted, for both kinds', () => {
    // Counts that agree with the SLI, which is read from them (formatSli): 1.998 of 150.2 is 98.67%, and reads "2"
    const low = budget({ status: 'at_risk', status_reason: 'low_traffic', low_traffic: true, sli: 0.9867, budget_remaining: 0, bad: 1.998, total: 150.2, allowed_bad: 1.502 })
    expect(statusDetail(latency, 'at_risk', low, NOW)).toBe('Too few requests to act on')
    expect(statusSentence(latency, 'at_risk', low, NOW)).toBe(
      "At risk: 98.67% of requests were under 300 ms over the 30-day window, below the 99% objective, but that's 2 slow requests in 150 requests. " +
        'Too few requests to act on, so no warning or freeze follows. The budget allows only 1.5 slow requests, so one request moves it a long way.',
    )
    expect(statusSentence(checkout, 'at_risk', low, NOW)).toMatch(/^At risk: the SLI over the 30-day window is 98\.67%, under the 97\.89% target, but that's 2 failed requests in 150 requests\./)
  })

  it('leaves out low-traffic counts not measured yet, never reading them as 0', () => {
    const low = budget({ status: 'at_risk', status_reason: 'low_traffic', low_traffic: true, sli: 0.9867, bad: null, total: null, allowed_bad: null })
    expect(statusSentence(latency, 'at_risk', low, NOW)).toBe(
      'At risk: 98.67% of requests were under 300 ms over the 30-day window, below the 99% objective. Too few requests to act on, so no warning or freeze follows.',
    )
  })

  it('never calls warming up or no data a full budget', () => {
    const warm = budget({ status: 'warming_up', warming_up: true, warming_up_until: new Date(NOW.getTime() + 15 * H).toISOString() })
    expect(warmupHours(warm.warming_up_until, NOW)).toBe(9)
    expect(statusDetail(checkout, 'warming_up', warm, NOW)).toBe('9 of 24 h of history · no budget warnings yet')
    expect(runsOutText('warming_up', warm)).toBe('Runs out: too early to say')
    // A firing alert reads At risk. With some left the budget is too young to project; spent is spent
    expect(runsOutText('at_risk', { ...warm, budget_remaining: 0.4, exhaustion_hours: 3 })).toBe('Runs out: too early to say')
    expect(runsOutText('at_risk', { ...warm, budget_remaining: 0, exhaustion_hours: 0 })).toBe('Runs out: already spent')
    expect(runsOutText('stale', { ...warm, budget_remaining: 0, exhaustion_hours: 0 })).toBe('Runs out: too early to say')
    expect(statusDetail(checkout, 'no_data', null, NOW)).toBe('No requests in 30 days')
    expect(runsOutText('no_data', null)).toBe('Runs out: nothing to project')
    expect(statusSentence(checkout, 'no_data', null, NOW)).toBe(
      'No data: nothing called POST /checkout in the last 30 days, so there is nothing to measure and nothing can alert.',
    )
  })

  it("says when the budget runs out from the API's exhaustion hours", () => {
    expect(runsOutText('at_risk', budget({ exhaustion_hours: 16.2 }))).toBe('Runs out in 16 h at this rate')
    // A forecast is a figure said roughly, so it rounds (a span of data would read 16 h)
    expect(runsOutText('at_risk', budget({ exhaustion_hours: 16.6 }))).toBe('Runs out in 17 h at this rate')
    expect(runsOutText('healthy', budget({ exhaustion_hours: null }))).toBe('Runs out: not at this rate')
    expect(runsOutText('breached', budget({ budget_remaining: 0 }))).toBe('Runs out: already spent')
  })

  it('says only if this lasts over 1 with no row firing, for both kinds of SLO', () => {
    expect(runsOutText('healthy', budget({ burn_rate: 8, exhaustion_hours: null }))).toBe('Runs out: only if this lasts')
    expect(runsOutText('healthy', budget({ burn_rate: 1, exhaustion_hours: null }))).toBe('Runs out: not at this rate')
    expect(runsOutText('at_risk', budget({ burn_rate: 8, exhaustion_hours: 3 }))).toBe('Runs out in 3 h at this rate')
    // Spent is spent, whatever the last hour did
    expect(runsOutText('at_risk', budget({ burn_rate: 0.2, budget_remaining: 0, exhaustion_hours: 0 }))).toBe('Runs out: already spent')
  })

  it('says a whole-service latency SLO needs an operation, not that nothing called it', () => {
    const wide: SloInfo = { ...latency, operation_name: null, unmeasurable_reason: 'needs_operation' }
    expect(statusDetail(wide, 'no_data', null, NOW)).toBe('Needs an operation')
    expect(statusSentence(wide, 'no_data', null, NOW)).toBe("No data: this SLO covers all of checkout, so it isn't measured.")
    expect(noDataText(wide)).toBe('needs an operation')
    expect(noDataText(latency)).toBeUndefined()
  })

  it('says an operation that stopped serving served no requests, not that nothing called it', () => {
    // Its outgoing calls go on, and its charts show them: "no requests" would read as an idle operation
    const stopped = budget({ status: 'no_data', status_reason: 'stopped_serving', sli: null })
    const row: SloInfo = { ...checkout, budget_status: 'no_data', budget_status_reason: 'stopped_serving' }
    expect(statusDetail(checkout, 'no_data', stopped, NOW)).toBe('No requests served in 30 days')
    expect(statusSentence(checkout, 'no_data', stopped, NOW)).toBe(
      'No data: POST /checkout served no requests in the last 30 days, so there is nothing to measure and nothing can alert. ' +
        "The charts still show its outgoing calls, which aren't counted for an operation that serves requests.",
    )
    expect(noDataText(row)).toBe('no requests served in the window')
    // A 7-day SLO says its own window
    expect(statusDetail({ ...checkout, window_days: 7 }, 'no_data', stopped, NOW)).toBe('No requests served in 7 days')
  })

  it('says a window with too few requests has too few to measure, not that nothing called it', () => {
    // GET budget's real shape: no budget, and the reason beside it
    const row: SloInfo = { ...checkout, budget_status: 'no_data', budget_status_reason: 'too_few_requests' }
    expect(noDataText(row)).toBe('too few requests to measure')
    expect(statusDetail(checkout, 'no_data', null, NOW, 'too_few_requests')).toBe('Too few requests in 30 days to measure')
    expect(statusDetail({ ...checkout, window_days: 7 }, 'no_data', null, NOW, 'too_few_requests')).toBe('Too few requests in 7 days to measure')
    expect(statusSentence(checkout, 'no_data', null, NOW, 'too_few_requests')).toBe(
      'No data: POST /checkout had too few requests in the last 30 days to measure, so nothing can alert yet.',
    )
    // The same reason on a budget reads the same
    const few = budget({ status: 'no_data', status_reason: 'too_few_requests', sli: null })
    expect(statusDetail(checkout, 'no_data', few, NOW)).toBe('Too few requests in 30 days to measure')
    // Stopped serving and a whole-service SLO keep their own words
    expect(statusDetail(checkout, 'no_data', null, NOW, 'stopped_serving')).toBe('No requests served in 30 days')
    const wide: SloInfo = { ...latency, operation_name: null, unmeasurable_reason: 'needs_operation' }
    expect(statusDetail(wide, 'no_data', null, NOW, 'too_few_requests')).toBe('Needs an operation')
  })

  it('says there is no rate when the last hour had no requests, not that nothing is burning', () => {
    expect(runsOutText('healthy', budget({ burn_rate: null, exhaustion_hours: null }))).toBe('Nothing counted in the last hour')
    expect(runsOutText('breached', budget({ burn_rate: null, budget_remaining: 0 }))).toBe('Runs out: already spent')
  })

  it('keeps the run-out of a job between its runs: an alert fires with nothing in the last hour', () => {
    expect(runsOutText('at_risk', budget({ burn_rate: null, exhaustion_hours: 168 }))).toMatch(/^Runs out in .* at this rate$/)
  })
})

describe('burn rows', () => {
  const row = { covered: true, enough_traffic: true, long_burn_rate: 1, short_burn_rate: 1, threshold: 6 }

  it('names why a row is not firing', () => {
    expect(burnRowQuiet(row, checkout)).toBe('No')
    expect(burnRowQuiet({ ...row, covered: false }, checkout)).toBe('Not enough history')
    expect(burnRowQuiet({ ...row, enough_traffic: false }, checkout)).toBe('No')
    expect(burnRowQuiet({ ...row, long_burn_rate: null }, checkout)).toBe('No data')
    expect(burnRowQuiet({ ...row, covered: false, long_burn_rate: null }, checkout)).toBe('Not enough history')
  })

  it("says what's too few in the SLO's own words", () => {
    const held = { ...row, enough_traffic: false, long_burn_rate: 7, short_burn_rate: 7 }
    expect(burnRowQuiet(held, checkout)).toBe('Too few failed requests')
    expect(burnRowQuiet(held, latency)).toBe('Too few slow requests')
  })

  it('names a row that can never fire, from can_fire, in the word for each kind', () => {
    expect(burnRowQuiet({ ...row, can_fire: false }, latency)).toBe("Can't fire at this objective")
    expect(burnRowQuiet({ ...row, can_fire: false }, checkout)).toBe("Can't fire at this target")
    expect(burnRowQuiet({ ...row, can_fire: true }, latency)).toBe('No')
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

describe('warm-up sentence', () => {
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
