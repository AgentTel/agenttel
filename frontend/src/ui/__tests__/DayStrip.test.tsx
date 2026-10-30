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
})
