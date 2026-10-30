import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Button, IconButton, buttonClassName } from '../Button'
import { ModeChip, Count } from '../Chip'
import { StatusPill } from '../Pill'
import { BudgetCell } from '../BudgetCell'
import { Coverage, Metric, MetricRow } from '../MetricRow'
import { Banner } from '../Banner'
import { SectionHeader } from '../Card'
import { STATUS_LABEL, worstStatus } from '../status'

describe('Button', () => {
  it('is a plain button, not a form submit, unless asked', () => {
    render(<Button>Change target</Button>)
    expect(screen.getByRole('button', { name: 'Change target' })).toHaveAttribute('type', 'button')
  })

  it('does nothing while disabled', async () => {
    const onClick = vi.fn()
    render(<Button variant="primary" disabled onClick={onClick}>Accept</Button>)
    await userEvent.click(screen.getByRole('button', { name: 'Accept' }))
    expect(onClick).not.toHaveBeenCalled()
  })

  it('names an icon button by its label', () => {
    render(<IconButton label="Settings" icon={<svg />} />)
    expect(screen.getByRole('button', { name: 'Settings' })).toHaveAttribute('title', 'Settings')
  })
})

describe('ModeChip', () => {
  it('shows Rules mode and LLM paused, and nothing while the LLM is on', () => {
    const { rerender, container } = render(<ModeChip mode="rules" />)
    expect(screen.getByRole('button', { name: 'Rules mode' })).toHaveAttribute('title', expect.stringContaining('built-in rules'))
    rerender(<ModeChip mode="paused" />)
    expect(screen.getByRole('button', { name: 'LLM paused' })).toBeInTheDocument()
    rerender(<ModeChip mode={null} />)
    expect(container).toBeEmptyDOMElement()
  })
})

describe('Count', () => {
  it('can carry a fuller name for screen readers', () => {
    render(<Count value={16} label="16 waiting" />)
    expect(screen.getByLabelText('16 waiting')).toHaveTextContent('16')
  })
})

describe('status words', () => {
  it('shows each status as its word', () => {
    for (const [status, word] of Object.entries(STATUS_LABEL)) {
      const { unmount } = render(<StatusPill status={status as keyof typeof STATUS_LABEL} />)
      expect(screen.getByText(word)).toBeInTheDocument()
      unmount()
    }
  })

  it('takes the worst status of a group, and No data for an empty one', () => {
    expect(worstStatus(['healthy', 'at_risk', 'warming_up'])).toBe('at_risk')
    expect(worstStatus(['healthy', 'breached'])).toBe('breached')
    expect(worstStatus(['no_data', 'healthy'])).toBe('healthy')
    expect(worstStatus([])).toBe('no_data')
  })
})

describe('BudgetCell', () => {
  it('names the window with the share left', () => {
    render(<BudgetCell status="healthy" remaining={0.749} windowDays={30} />)
    expect(screen.getByText('74.9%')).toBeInTheDocument()
    expect(screen.getByText('of 30 d')).toBeInTheDocument()
  })

  it('says at risk and breached in words, not only colour', () => {
    const { rerender } = render(<BudgetCell status="at_risk" remaining={0.142} windowDays={30} />)
    expect(screen.getByText('of 30 d · at risk')).toBeInTheDocument()
    rerender(<BudgetCell status="breached" remaining={-0.08} windowDays={30} />)
    expect(screen.getByText('0%')).toBeInTheDocument()
    expect(screen.getByText('of 30 d · breached')).toBeInTheDocument()
  })

  it('counts warming-up hours', () => {
    render(<BudgetCell status="warming_up" remaining={0.96} windowDays={30} warmingUpHours={9.4} />)
    expect(screen.getByText('warming up · 9 of 24 h')).toBeInTheDocument()
  })

  it('never shows a full budget without data', () => {
    const { rerender } = render(<BudgetCell status="no_data" remaining={1} windowDays={30} />)
    expect(screen.getByText('No data')).toBeInTheDocument()
    expect(screen.queryByText('100.0%')).not.toBeInTheDocument()
    rerender(<BudgetCell status="healthy" remaining={null} windowDays={30} />)
    expect(screen.getByText('No data')).toBeInTheDocument()
  })
})

describe('Metric', () => {
  it('shows the label, the value with its comparison, and the detail', () => {
    render(
      <MetricRow>
        <Metric label="SLI, 30-day window" value="99.47%" compare="vs 97.89%" detail="Within target" />
      </MetricRow>,
    )
    expect(screen.getByText('SLI, 30-day window')).toBeInTheDocument()
    expect(screen.getByText('vs 97.89%')).toBeInTheDocument()
    expect(screen.getByText('Within target')).toBeInTheDocument()
  })

  it('has one column per cell, so a row never shows an empty slot', () => {
    const { container } = render(
      <MetricRow>
        <Metric label="Status" value="Healthy" />
        <>
          <Metric label="p99, last hour" value="659 ms" />
          {null}
          <Metric label="Hours over target, 30-day window" value="0" />
        </>
      </MetricRow>,
    )
    expect((container.firstChild as HTMLElement).style.getPropertyValue('--metric-cols')).toBe('3')
  })

  it('gives the coverage explanation to keyboard and screen reader users', () => {
    render(<Coverage explanation="The store holds 4.5 days.">Measured over the last 4.5 of 30 days</Coverage>)
    const note = screen.getByText('Measured over the last 4.5 of 30 days')
    expect(note).toHaveAttribute('tabindex', '0')
    expect(note).toHaveTextContent('The store holds 4.5 days.')
  })
})

describe('Banner and SectionHeader', () => {
  it('states the condition first', () => {
    render(<Banner tone="warn" title="Short history.">Budgets cover 4.5 days.</Banner>)
    expect(screen.getByText('Short history.').tagName).toBe('B')
    expect(screen.getByText(/Budgets cover/)).toBeInTheDocument()
  })

  it('uses the heading level asked for', () => {
    render(<SectionHeader as="h3" title="Burn alerts" actions={<button type="button">Edit</button>} />)
    expect(screen.getByRole('heading', { level: 3, name: 'Burn alerts' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Edit' })).toBeInTheDocument()
  })
})

describe('buttonClassName', () => {
  it('gives a link the button look, with hover that works without :enabled', () => {
    render(<a href="/decisions" className={buttonClassName()}>Open Decisions</a>)
    const link = screen.getByRole('link', { name: 'Open Decisions' })
    expect(link.className).toContain('h-control')
    expect(link.className).toContain('hover:bg-surface-2')
    expect(link.className).not.toContain('enabled:')
    expect(buttonClassName('primary', 'sm')).toContain('bg-accent')
  })
})
