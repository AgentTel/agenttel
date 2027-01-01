import { describe, it, expect } from 'vitest'
import { render } from '@testing-library/react'
import type { SloPreview } from '@/api/client'
import { PreviewFacts } from '../PreviewFacts'

const noData: SloPreview = {
  objective: 0.99,
  threshold_ms: null,
  statement: '99% availability',
  statement_short: '99%',
  has_data: false,
  budget_remaining: null,
  status: 'no_data',
  status_reason: 'no_requests',
  warming_up: false,
  low_traffic: false,
  sli: null,
  bad: null,
  total: null,
  allowed_bad: null,
  burn_rate: null,
  exhaustion_hours: null,
  covered_from: null,
  firing_rows: [],
}

function said(preview: SloPreview, windowDays = 30): string | null {
  const { container } = render(<p><PreviewFacts windowDays={windowDays} preview={preview} threshold={null} /></p>)
  return container.textContent
}

describe('what a preview measures', () => {
  it('says a window with too few requests has too few to measure, with its leading space', () => {
    expect(said({ ...noData, status_reason: 'too_few_requests' })).toBe(' Too few requests in 30 days to measure, so there is nothing to compare.')
    expect(said({ ...noData, status_reason: 'too_few_requests' }, 7)).toBe(' Too few requests in 7 days to measure, so there is nothing to compare.')
  })

  it('keeps saying no requests when there were none', () => {
    expect(said(noData)).toBe(' No requests in 30 days, so there is nothing to compare.')
  })
})
