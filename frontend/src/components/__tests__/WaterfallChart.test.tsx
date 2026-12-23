import { describe, expect, it } from 'vitest'
import { fireEvent, render, screen } from '@testing-library/react'
import { WaterfallChart } from '../WaterfallChart'
import type { SpanInfo } from '@/api/client'

const span = (over: Partial<SpanInfo> & Pick<SpanInfo, 'id' | 'duration_ms' | 'start_time'>): SpanInfo => ({
  span_id: over.id,
  trace_id: 't1',
  parent_span_id: null,
  service_name: 'storefront',
  operation_name: over.id,
  span_kind: 'SERVER',
  status_code: 0,
  is_error: false,
  end_time: new Date(new Date(over.start_time).getTime() + over.duration_ms).toISOString(),
  attributes: {},
  events: [],
  ...over,
})

const SPANS: SpanInfo[] = [
  span({ id: 'root', duration_ms: 1300, start_time: '2026-10-26T12:00:00.000Z' }),
  span({ id: 'pay', parent_span_id: 'root', service_name: 'checkout', duration_ms: 8, is_error: true, status_code: 2, start_time: '2026-10-26T12:00:00.100Z' }),
  span({ id: 'paint', parent_span_id: 'root', service_name: 'storefront-web', span_kind: 'INTERNAL', duration_ms: 0, start_time: '2026-10-26T12:00:00.200Z' }),
]

describe('WaterfallChart', () => {
  it('labels its axis with formatMs', () => {
    render(<WaterfallChart spans={SPANS} />)
    const axis = screen.getByText('325 ms').parentElement!
    expect([...axis.children].map(tick => tick.textContent)).toEqual(['0 ms', '325 ms', '650 ms', '975 ms', '1.3 s'])
    // The root's bar reads 1.3 s too, and a span of no time 0 ms, where they read "1.30s" and "<1ms"
    expect(screen.getAllByText('1.3 s')).toHaveLength(2)
    expect(screen.getAllByText('0 ms')).toHaveLength(2)
    expect(screen.queryByText('0ms')).toBeNull()
    expect(screen.queryByText('1.30s')).toBeNull()
    expect(screen.queryByText('<1ms')).toBeNull()
  })

  it('keeps each axis label on one line, so "12 ms" never breaks before its unit', () => {
    // A phone leaves the axis about 115px: formatMs's "12 ms" is two words, where "12ms" was one
    render(<WaterfallChart spans={SPANS} />)
    expect(screen.getByText('325 ms').parentElement!.className).toContain('whitespace-nowrap')
  })

  // The card is 254px wide inside at 320px: a 280px label column pushed the bars out of it and the page sideways
  it('leaves a phone room for the bars: a narrower label column and three axis labels, all five from sm up', () => {
    render(<WaterfallChart spans={SPANS} />)
    const axis = screen.getByText('325 ms').parentElement!
    expect(axis).toHaveClass('pl-[136px]', 'sm:pl-[280px]')
    expect([...axis.children].filter(tick => !tick.classList.contains('hidden')).map(tick => tick.textContent)).toEqual(['0 ms', '650 ms', '1.3 s'])
    for (const quarter of [screen.getByText('325 ms'), screen.getByText('975 ms')]) expect(quarter).toHaveClass('hidden', 'sm:inline')
    // The same widths as the axis's padding, so its 0 stays over the bars' start
    const label = screen.getByText('checkout (SERVER)').parentElement!
    expect(label).toHaveClass('w-[136px]', 'sm:w-[280px]')
    // Each level steps in by --step, which the same column sets: a smaller one on a phone
    expect(label).toHaveClass('[--step:6px]', 'sm:[--step:16px]')
    expect(label.getAttribute('style')).toContain('var(--step)')
  })

  it('labels each bar, and a hovered span, with formatMs', () => {
    render(<WaterfallChart spans={SPANS} />)
    expect(screen.getByText('8 ms')).toBeInTheDocument()
    const row = screen.getByText('pay').closest('div.flex.items-center.border-b')!
    fireEvent.mouseEnter(row)
    expect(screen.getByText('Duration: 8 ms')).toBeInTheDocument()
    expect(screen.getByText('Status: ERROR')).toBeInTheDocument()
    // A hovered error row deepens its tint enough to see
    expect(row.className).toContain('var(--bad-soft)_80%')
  })

  it('keeps an error span readable in both themes: the bad token, not a light shade', () => {
    render(<WaterfallChart spans={SPANS} />)
    const row = screen.getByText('pay').closest('div.flex.items-center.border-b')!
    expect(row.className).toContain('var(--bad-soft)_40%')
    expect(row.className).not.toMatch(/bg-red-\d/)
    expect(screen.getByText('pay').className).toContain('text-bad-text')
    expect(screen.getByText('Error').className).toContain('text-bad-text')
  })

  it('writes a span\'s service and kind, and the axis, in text-3: faint is for decoration', () => {
    render(<WaterfallChart spans={SPANS} />)
    // The line under an error span that dark mode lost ("storefront (SERVER)" on the error row)
    for (const line of [screen.getByText('checkout (SERVER)'), screen.getByText('storefront (SERVER)')]) {
      expect(line.className).toContain('text-text-3')
      expect(line.className).not.toContain('text-surface-400')
    }
    const axis = screen.getByText('325 ms').parentElement!
    expect(axis.className).toContain('text-text-3')
    expect(axis.className).not.toContain('text-surface-400')
  })

  it('fills an error bar with the bad token, and keeps a service its categorical colour', () => {
    const { container } = render(<WaterfallChart spans={SPANS} />)
    const fills = [...container.querySelectorAll<HTMLElement>('[style]')].map(el => el.style.backgroundColor)
    expect(fills).toContain('var(--bad)')
    expect(fills).not.toContain('#ef4444')
    expect(fills.some(f => f === 'rgb(59, 130, 246)')).toBe(true)
  })

  it('marks a frontend service with the FE label, in the fe tokens, not a status colour', () => {
    render(<WaterfallChart spans={SPANS} />)
    expect(screen.getByText('(FE)').className).toContain('text-fe-text')
    const labels = screen.getAllByText('FE')
    expect(labels.length).toBeGreaterThan(0)
    for (const label of labels) {
      expect(label.className).toContain('text-fe-text')
      expect(label.className).toContain('var(--fe)')
      expect(label.className).not.toMatch(/violet-\d/)
      expect(label.className).not.toMatch(/var\(--(bad|warn|ok)/)
    }
  })
})
