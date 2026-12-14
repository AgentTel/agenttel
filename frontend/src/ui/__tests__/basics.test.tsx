import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Button, IconButton, OFF_FACE, buttonClassName } from '../Button'
import { ModeChip, Count } from '../Chip'
import { StatusPill } from '../Pill'
import { BudgetCell } from '../BudgetCell'
import { Coverage, Metric, MetricRow } from '../MetricRow'
import { Banner } from '../Banner'
import { SectionHeader } from '../Card'
import { STATUS_LABEL, worstStatus } from '../status'

/** The ring keyboard focus draws: 2 px of accent, 2 px out. */
const RING = ['focus-visible:outline', 'focus-visible:outline-2', 'focus-visible:outline-offset-2', 'focus-visible:outline-accent']

/** A secondary button's classes, on (and disabled, by the disabled attribute): the look it has always had. */
const ON = [...RING, 'inline-flex', 'border', 'border-line-strong', 'bg-surface', 'text-text', 'transition-colors', 'enabled:hover:bg-surface-2', 'h-control', 'rounded-lg', 'px-3', 'text-[13px]', 'disabled:cursor-not-allowed', 'disabled:opacity-[.45]']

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

  // UX (retake11b 1): a button that's off but keeps focus looks disabled, the disabled look's .45, on a face inside it
  // that draws its border, fill and words; never on the button, where an opacity fades its focus ring too
  it('aria-disabled, fades a face inside it that draws its border, fill and words, never the button, which keeps the ring', () => {
    const { rerender } = render(<Button aria-disabled>Show 20 more</Button>)
    const button = screen.getByRole('button', { name: 'Show 20 more' })
    expect(button).toHaveAttribute('aria-disabled', 'true')
    expect(button.className).not.toMatch(/opacity/)
    expect(button).toHaveClass(...RING, 'h-control', 'rounded-lg', 'cursor-not-allowed')
    for (const drawn of ['border', 'bg-surface', 'px-3']) expect(button).not.toHaveClass(drawn)
    expect(button.children).toHaveLength(1)
    const face = button.firstElementChild as HTMLElement
    expect(face.tagName).toBe('SPAN')
    expect(OFF_FACE).toBe('rounded-[inherit] opacity-[.45]')
    expect(face).toHaveClass('opacity-[.45]', 'rounded-[inherit]', 'border', 'border-line-strong', 'bg-surface', 'text-text', 'px-3')
    expect(face).toHaveTextContent('Show 20 more')
    // Off, the pointer changes nothing
    expect(`${button.className} ${face.className}`).not.toMatch(/hover:/)
    // On again: the button as it always was, with no face
    rerender(<Button aria-disabled={false}>Show 20 more</Button>)
    expect(screen.getByRole('button', { name: 'Show 20 more' })).toBe(button)
    expect(button).toHaveAttribute('aria-disabled', 'false')
    expect(button.children).toHaveLength(0)
    expect(button).toHaveClass(...ON)
  })

  it('on, or disabled, draws on the button itself as it always has, and disabled fades the button', () => {
    render(
      <>
        <Button>Change target</Button>
        <Button aria-disabled={false}>Show 20 more</Button>
        <Button disabled>Accept</Button>
      </>,
    )
    for (const name of ['Change target', 'Show 20 more', 'Accept']) {
      const button = screen.getByRole('button', { name })
      expect(button.children).toHaveLength(0)
      expect(button).toHaveClass(...ON)
    }
  })
})

describe('ModeChip', () => {
  it('shows Rules mode and LLM paused, and nothing while the LLM is on', () => {
    const { rerender, container } = render(<ModeChip mode="rules" />)
    expect(screen.getByRole('button', { name: 'Rules mode' })).toHaveAttribute(
      'title',
      'Agents and chat run on built-in rules. Add an LLM key to let them explain their reasoning and answer any question in chat.',
    )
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

  // A budget measured over less than its window says the span in short units, the SLO page's explanation on it
  const NOW = new Date('2026-10-29T12:00:00.000Z')
  const since = (hours: number) => new Date(NOW.getTime() - hours * 3_600_000).toISOString()
  it.each([
    ['a quarter hour', since(0.25), 7, 'measured over 15 min of 7 d', '15 minutes'],
    ['59 minutes', since(59 / 60), 7, 'measured over 59 min of 7 d', '59 minutes'],
    ['one hour', since(1), 7, 'measured over 1 h of 7 d', '1 hour'],
    ['18 hours', since(18.2), 30, 'measured over 18 h of 30 d', '18 hours'],
    ['23.4 hours', since(23.4), 30, 'measured over 23 h of 30 d', '23 hours'],
    ['23.7 hours, a day', since(23.7), 30, 'measured over 1 of 30 d', '1 day'],
    ['a day and a bit', since(26.4), 30, 'measured over 1.1 of 30 d', '1.1 days'],
    ['18 hours of a one-day window', since(18), 1, 'measured over 18 h of 1 d', '18 hours'],
  ])('says the span it covers: %s', (_, coveredFrom, windowDays, span, held) => {
    render(<BudgetCell status="healthy" remaining={0.749} windowDays={windowDays} coveredFrom={coveredFrom} now={NOW} />)
    const text = screen.getByText(span)
    expect(text).toHaveClass('cursor-help', 'border-dotted')
    expect(text).toHaveAttribute('tabindex', '0')
    expect(text).toHaveAttribute('title', `The telemetry store holds ${held} of history for this SLO. Older requests aren't counted.`)
    expect(screen.queryByText(`of ${windowDays} d`)).toBeNull()
  })

  // In a table whose rows are Tab stops of their own, the span isn't one: its explanation stays on hover and for screen readers
  it('keeps the span out of the Tab order where it is asked to, with its explanation', () => {
    render(<BudgetCell status="healthy" remaining={0.749} windowDays={30} coveredFrom={since(26.4)} now={NOW} spanInTabOrder={false} />)
    const text = screen.getByText('measured over 1.1 of 30 d')
    expect(text).not.toHaveAttribute('tabindex')
    expect(text).toHaveClass('cursor-help', 'border-dotted')
    expect(text).toHaveAttribute('title', "The telemetry store holds 1.1 days of history for this SLO. Older requests aren't counted.")
    expect(text).toHaveTextContent("measured over 1.1 of 30 d. The telemetry store holds 1.1 days of history for this SLO. Older requests aren't counted.")
  })

  it('says the span before at risk and breached', () => {
    const { container, rerender } = render(<BudgetCell status="at_risk" remaining={0.142} windowDays={30} coveredFrom={since(26.4)} now={NOW} />)
    expect(container).toHaveTextContent(/measured over 1\.1 of 30 d\..* · at risk$/)
    rerender(<BudgetCell status="breached" remaining={0} windowDays={30} coveredFrom={since(26.4)} now={NOW} />)
    expect(container).toHaveTextContent(/measured over 1\.1 of 30 d\..* · breached$/)
  })

  it.each([
    ['a start that reads the whole window', since(29.98 * 24)],
    ['no start', null],
  ])('reads "of 30 d" over the whole window: %s', (_, coveredFrom) => {
    render(<BudgetCell status="healthy" remaining={0.749} windowDays={30} coveredFrom={coveredFrom} now={NOW} />)
    expect(screen.getByText('of 30 d')).toBeInTheDocument()
    expect(screen.queryByText(/measured over/)).toBeNull()
  })

  it('reads its span and the explanation on it at one moment', () => {
    // A clock that moves a day each time it's read: a second reading would cross the whole window, leaving the
    // cell with neither its span nor "of 7 d"
    const Real = Date
    let clock = NOW.getTime()
    class Ticking extends Real {
      constructor(value?: number | string | Date) {
        if (value === undefined) {
          super(clock)
          clock += 86_400_000
        } else super(value)
      }
    }
    vi.stubGlobal('Date', Ticking)
    try {
      render(<BudgetCell status="healthy" remaining={0.749} windowDays={7} coveredFrom={since(6.5 * 24)} />)
    } finally {
      vi.unstubAllGlobals()
    }
    expect(screen.getByText('measured over 6.5 of 7 d')).toHaveAttribute(
      'title',
      "The telemetry store holds 6.5 days of history for this SLO. Older requests aren't counted.",
    )
  })

  it('says no span while warming up or with no data, which say their own', () => {
    const { rerender } = render(<BudgetCell status="warming_up" remaining={0.96} windowDays={30} warmingUpHours={9.4} coveredFrom={since(9.4)} now={NOW} />)
    expect(screen.getByText('warming up · 9 of 24 h')).toBeInTheDocument()
    expect(screen.queryByText(/measured over/)).toBeNull()
    rerender(<BudgetCell status="no_data" remaining={null} windowDays={30} coveredFrom={since(26.4)} now={NOW} />)
    expect(screen.getByText('no requests in the window')).toBeInTheDocument()
    expect(screen.queryByText(/measured over/)).toBeNull()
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
