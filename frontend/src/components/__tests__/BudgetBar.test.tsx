import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { render } from '../../test/utils'
import { BudgetBar } from '../BudgetBar'

// The bar's at-risk tick sits at its service's yellow line, the one the Error Budget agent's zones and the
// SLO's status read: 25% by default.
describe('BudgetBar', () => {
  beforeEach(() => {
    // Radix places the tooltip with floating-ui, which measures with ResizeObserver; jsdom has none
    vi.stubGlobal('ResizeObserver', class { observe() {} unobserve() {} disconnect() {} })
  })
  afterEach(() => {
    vi.unstubAllGlobals()
  })

  /** The tick labelled `text`, and the bar's fill. */
  function tick(text: string) {
    return screen.getByText(text).parentElement as HTMLElement
  }
  const fill = (container: HTMLElement) => container.querySelector('.transition-all') as HTMLElement

  it('ticks the default line, 25%, and names it in its tooltip', async () => {
    render(<BudgetBar remaining={0.6} burnRate={1} />)
    expect(tick('25%')).toHaveStyle({ left: '25%' })
    expect(screen.queryByText('20%')).not.toBeInTheDocument()

    await userEvent.hover(tick('25%'))
    expect(await screen.findByRole('tooltip')).toHaveTextContent('At risk at 25% or less')
  })

  it("ticks a service's own line, and its tooltip says it", async () => {
    render(<BudgetBar remaining={0.6} burnRate={1} atRiskLine={0.4} />)
    expect(tick('40%')).toHaveStyle({ left: '40%' })
    expect(screen.queryByText('25%')).not.toBeInTheDocument()

    await userEvent.hover(tick('40%'))
    expect(await screen.findByRole('tooltip')).toHaveTextContent('At risk at 40% or less')
  })

  it('turns red at the line, not under 20%', () => {
    const at = render(<BudgetBar remaining={0.25} burnRate={1} />)
    expect(fill(at.container)).toHaveClass('bg-red-500')
    at.unmount()
    const above = render(<BudgetBar remaining={0.251} burnRate={1} />)
    expect(fill(above.container)).toHaveClass('bg-yellow-500')
    above.unmount()
    const own = render(<BudgetBar remaining={0.35} burnRate={1} atRiskLine={0.4} />)
    expect(fill(own.container)).toHaveClass('bg-red-500')
    own.unmount()
    // A line over 50% (a service's own yellow and green both over it): at risk there, so red, not green
    const high = render(<BudgetBar remaining={0.55} burnRate={1} atRiskLine={0.6} />)
    expect(fill(high.container)).toHaveClass('bg-red-500')
    high.unmount()
    const over = render(<BudgetBar remaining={0.61} burnRate={1} atRiskLine={0.6} />)
    expect(fill(over.container)).toHaveClass('bg-green-500')
  })
})
