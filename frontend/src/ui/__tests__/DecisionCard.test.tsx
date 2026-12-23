import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { DecisionCard } from '../DecisionCard'
import { SetupChecklist } from '../SetupChecklist'

function card(overrides: Partial<Parameters<typeof DecisionCard>[0]> = {}) {
  const handlers = { accept: vi.fn(), change: vi.fn(), snooze: vi.fn(), never: vi.fn() }
  render(
    <DecisionCard
      agent="SLO agent"
      meta="proposed 4 days ago"
      title="Add 2 SLOs for checkout"
      lines={[{ content: '99.9% of requests succeed' }]}
      evidence={[{ term: 'Baseline', detail: '99.95%' }]}
      accept={{ label: 'Accept 2 SLOs', onClick: handlers.accept }}
      secondary={{ label: 'Change target', onClick: handlers.change }}
      notNow={[
        { label: 'Ask again in 7 days', onSelect: handlers.snooze },
        { label: "Don't propose this again", onSelect: handlers.never },
      ]}
      {...overrides}
    />,
  )
  return handlers
}

describe('DecisionCard', () => {
  it('says who asks and what for', () => {
    card()
    expect(screen.getByRole('article')).toHaveTextContent('SLO agent')
    expect(screen.getByRole('heading', { name: 'Add 2 SLOs for checkout' })).toBeInTheDocument()
    expect(screen.getByText('99.9% of requests succeed')).toBeInTheDocument()
  })

  it('heads the card with an h3, or an h2 when asked', () => {
    card()
    expect(screen.getByRole('heading', { level: 3, name: 'Add 2 SLOs for checkout' })).toBeInTheDocument()
    card({ as: 'h2', title: 'Add 1 SLO for accounts' })
    expect(screen.getByRole('heading', { level: 2, name: 'Add 1 SLO for accounts' })).toBeInTheDocument()
  })

  it('runs the primary and change actions', async () => {
    const h = card()
    await userEvent.click(screen.getByRole('button', { name: 'Accept 2 SLOs' }))
    await userEvent.click(screen.getByRole('button', { name: 'Change target' }))
    expect(h.accept).toHaveBeenCalledOnce()
    expect(h.change).toHaveBeenCalledOnce()
  })

  it('keeps the evidence one click away', async () => {
    card()
    const toggle = screen.getByRole('button', { name: 'Evidence' })
    expect(toggle).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByText('Baseline')).not.toBeInTheDocument()
    await userEvent.click(toggle)
    expect(toggle).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByText('Baseline')).toBeInTheDocument()
    expect(toggle.getAttribute('aria-controls')).toBe(screen.getByText('Baseline').closest('div[id]')!.id)
  })

  it('offers the Not now choices from the keyboard', async () => {
    const h = card()
    screen.getByRole('button', { name: 'Not now' }).focus()
    await userEvent.keyboard('{Enter}')
    await userEvent.click(await screen.findByRole('menuitem', { name: 'Ask again in 7 days' }))
    expect(h.snooze).toHaveBeenCalledOnce()
    expect(h.never).not.toHaveBeenCalled()
  })

  it('leaves out what it has no use for', () => {
    card({ secondary: undefined, notNow: undefined, evidence: undefined })
    expect(screen.queryByRole('button', { name: 'Change target' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Not now' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Evidence' })).not.toBeInTheDocument()
  })
})

describe('SetupChecklist', () => {
  it('marks the current step and says each state in words', () => {
    render(
      <SetupChecklist
        label="Setup"
        steps={[
          { id: 'a', title: 'First span received', state: 'done' },
          { id: 'b', title: 'Services appear', state: 'now' },
          { id: 'c', title: 'SLOs proposed', state: 'todo' },
        ]}
      />,
    )
    const items = screen.getAllByRole('listitem')
    expect(screen.getByRole('list', { name: 'Setup' })).toBeInTheDocument()
    expect(items[1]).toHaveAttribute('aria-current', 'step')
    expect(items[0]).toHaveTextContent('Done')
    expect(items[1]).toHaveTextContent('In progress')
    expect(items[2]).toHaveTextContent('Not started')
  })

  it("shows a step's action beside its title and what it asks under it", () => {
    render(
      <SetupChecklist
        label="Setup"
        steps={[{ id: 'a', title: 'SLOs proposed', state: 'now', aside: <button type="button">Review</button>, body: <p>Copy this</p> }]}
      />,
    )
    const item = screen.getByRole('listitem')
    expect(item).toContainElement(screen.getByRole('button', { name: 'Review' }))
    expect(item).toHaveTextContent('Copy this')
  })
})
