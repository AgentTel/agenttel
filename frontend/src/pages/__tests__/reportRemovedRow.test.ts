import { describe, it, expect } from 'vitest'
import { CSV_HEADERS, csvRows, reportMarkdown } from '../report/exports'
import { needsYou, removedText, resultOverRange } from '../report/words'
import { report, reportSlo } from './reportFixture'

// A removed SLO stays in a Report over a range it existed in, with nothing about now.

const REMOVED_AT = '2026-10-25T09:17:00Z'
const removed = reportSlo({
  slo_id: 'gone', status_now: null, budget_left_now: null, status_since: null, status_reason: null,
  burn_rate_now: null, removed_at: REMOVED_AT,
})
const withRemoved = report({ slos: [removed] })

describe('a removed SLO in the Report', () => {
  it('raises no sentence about its state now, whatever it read over the range', () => {
    const missed = report({ slos: [{ ...removed, result: 'missed' }] })
    for (const r of [withRemoved, missed]) {
      const words = needsYou(r).flatMap(item => item.parts.map(part => part.text)).join(' ')
      expect(words).not.toMatch(/is breached|is at risk/)
      expect(needsYou(r).some(item => item.key.endsWith(':gone'))).toBe(false)
    }
  })

  it('says when it went, and where the numbers stop when that fell in the range', () => {
    expect(removedText(removed)).toBe('Removed 25 Oct')
    expect(removedText(reportSlo({}))).toBeNull()
    expect(resultOverRange(removed, '2026-10-27T14:29:00Z')).toBe('99.91%, up to 25 Oct')
    // Removed after this range ended: the range's numbers are whole
    expect(resultOverRange(removed, '2026-10-24T00:00:00Z')).toBe('99.91%')
    expect(resultOverRange(reportSlo({}), '2026-10-27T14:29:00Z')).toBe('99.91%')
    expect(resultOverRange({ ...removed, sli: null }, '2026-10-27T14:29:00Z')).toBe('up to 25 Oct')
  })

  it('still raises one for a live SLO beside it', () => {
    const live = reportSlo({ slo_id: 'live', status_now: 'breached' })
    expect(needsYou(report({ slos: [removed, live] })).map(item => item.key)).toContain('breached:live')
  })

  it('has a dash in the Markdown, where the lookup used to throw', () => {
    const markdown = reportMarkdown(withRemoved, [], [], 'https://example.test/report')
    const line = markdown.split('\n').find(l => l.includes('checkout') && l.includes('Met'))
    expect(line).toMatch(/\| — \| — \|$/)
    expect(line).toContain('Removed 25 Oct')
    expect(line).toContain('99.91%, up to 25 Oct')
  })

  it('has its removal in the CSV, and an empty status', () => {
    const [row] = csvRows(withRemoved)
    expect(CSV_HEADERS.at(-1)).toBe('removed_at')
    expect(row).toHaveLength(CSV_HEADERS.length)
    expect(row![CSV_HEADERS.indexOf('removed_at')]).toBe(REMOVED_AT)
    expect(row![CSV_HEADERS.indexOf('status_now')]).toBe('')
    expect(csvRows(report({ slos: [reportSlo({})] }))[0]![CSV_HEADERS.indexOf('removed_at')]).toBe('')
  })
})
