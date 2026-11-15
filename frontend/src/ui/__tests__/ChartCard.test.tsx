import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { ChartCard } from '../ChartCard'

const chart = <div data-testid="chart" />

describe('ChartCard', () => {
  it('titles the chart as a section of the page, with its line under the title', () => {
    render(
      <ChartCard title="Burn rate" description="15 min buckets · 1×, 6× and 14.4× lines" loading={false}>
        {chart}
      </ChartCard>,
    )
    expect(screen.getByRole('heading', { level: 2, name: 'Burn rate' })).toBeInTheDocument()
    expect(screen.getByText('15 min buckets · 1×, 6× and 14.4× lines')).toBeInTheDocument()
    expect(screen.getByTestId('chart')).toBeInTheDocument()
  })

  it('can title it one level down, under a heading of its own', () => {
    render(
      <ChartCard as="h3" title="Requests" description="per minute" loading={false}>
        {chart}
      </ChartCard>,
    )
    expect(screen.getByRole('heading', { level: 3, name: 'Requests' })).toBeInTheDocument()
  })

  it('holds the chart’s height with a placeholder while it loads', () => {
    const { container, rerender } = render(
      <ChartCard title="Errors" description="15 min buckets" loading>
        {chart}
      </ChartCard>,
    )
    const placeholder = container.querySelector('[aria-busy="true"]')
    expect(placeholder).toHaveStyle({ height: '190px' })
    expect(screen.queryByTestId('chart')).not.toBeInTheDocument()

    rerender(
      <ChartCard title="Errors" description="15 min buckets" loading height={170}>
        {chart}
      </ChartCard>,
    )
    expect(container.querySelector('[aria-busy="true"]')).toHaveStyle({ height: '170px' })
  })

  it('is outlined while its chart’s panel is open, and not otherwise', () => {
    const { container, rerender } = render(
      <ChartCard title="Errors" description="15 min buckets" loading={false}>
        {chart}
      </ChartCard>,
    )
    const card = container.firstElementChild as HTMLElement
    expect(card).toHaveClass('min-w-0')
    expect(card).not.toHaveClass('outline')
    rerender(
      <ChartCard title="Errors" description="15 min buckets" loading={false} selected>
        {chart}
      </ChartCard>,
    )
    expect(card).toHaveClass('outline', 'outline-2', 'outline-offset-2', 'outline-accent')
  })

  it('says the chart could not load, in its place, and tries again', async () => {
    const onRetry = vi.fn()
    render(
      <ChartCard title="Errors" description="15 min buckets" loading error={new Error('API error: 503')} onRetry={onRetry}>
        {chart}
      </ChartCard>,
    )
    expect(screen.getByText(/Couldn't load this chart\. API error: 503/)).toBeInTheDocument()
    // The error wins over the placeholder
    expect(document.querySelector('[aria-busy="true"]')).toBeNull()
    expect(screen.queryByTestId('chart')).not.toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(onRetry).toHaveBeenCalledOnce()
  })
})
