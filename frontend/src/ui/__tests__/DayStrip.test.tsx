import { describe, it, expect } from 'vitest'
import { render, screen } from '@testing-library/react'
import { DayStrip } from '../DayStrip'

describe('DayStrip', () => {
  const days = [
    { label: '20 Oct', status: 'no_data' as const },
    { label: '21 Oct', status: 'warming_up' as const },
    { label: '22 Oct', status: 'breached' as const },
  ]

  it('reads each day and its status, in order', () => {
    render(<DayStrip label="search · GET /q, each day" days={days} />)
    expect(screen.getByRole('img')).toHaveAccessibleName('search · GET /q, each day. 20 Oct: No data, 21 Oct: Warming up, 22 Oct: Breached')
  })

  it('draws one cell per day, no requests hatched rather than coloured', () => {
    const { container } = render(<DayStrip label="x" days={days} />)
    const cells = container.querySelectorAll('i')
    expect(cells).toHaveLength(3)
    expect(cells[0]!.getAttribute('style')).toContain('repeating-linear-gradient')
    expect(cells[1]).toHaveClass('bg-wu')
    expect(cells[2]).toHaveClass('bg-bad')
    expect(cells[2]).toHaveAttribute('title', '22 Oct: Breached')
  })

  it('shows a week per cell past a month, so 90 days never collapse to nothing', () => {
    const long = Array.from({ length: 91 }, (_, i) => ({ label: `d${i + 1}`, status: (i === 50 ? 'breached' : 'healthy') as 'breached' | 'healthy' }))
    const { container } = render(<DayStrip label="x" days={long} />)
    const cells = container.querySelectorAll('i')
    expect(cells).toHaveLength(13)
    expect(cells[7]).toHaveClass('bg-bad') // days 50–56 hold the breach
    expect(cells[7]).toHaveAttribute('title', 'd50 – d56: Breached')
    expect(screen.getByRole('img').getAttribute('aria-label')).toMatch(/^x, week by week\. d1 – d7: Healthy/)
  })

  it('narrows the gaps as cells multiply, and drops them in print', () => {
    const month = Array.from({ length: 30 }, (_, i) => ({ label: `d${i}`, status: 'healthy' as const }))
    render(<DayStrip label="m" days={month} />)
    expect(screen.getByRole('img')).toHaveClass('gap-px', 'print:gap-0')
  })
})
