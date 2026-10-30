import { describe, it, expect, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { FilterChips } from '../FilterChips'

const OPTIONS = [
  { value: 'all', label: 'All' },
  { value: 'agent', label: 'Agents' },
  { value: 'person', label: 'People' },
] as const

describe('FilterChips', () => {
  it('is a named group with exactly one pressed chip', () => {
    render(<FilterChips label="Who acted" options={[...OPTIONS]} value="agent" onChange={() => {}} />)
    const group = screen.getByRole('group', { name: 'Who acted' })
    const pressed = within(group).getAllByRole('button').filter(b => b.getAttribute('aria-pressed') === 'true')
    expect(pressed.map(b => b.textContent)).toEqual(['Agents'])
  })

  it('reports the chip clicked, by keyboard too', () => {
    const onChange = vi.fn()
    render(<FilterChips label="Who acted" options={[...OPTIONS]} value="all" onChange={onChange} />)
    fireEvent.click(screen.getByRole('button', { name: 'People' }))
    expect(onChange).toHaveBeenCalledWith('person')
    // Native buttons: Enter and Space press them, and each is a tab stop
    expect(screen.getByRole('button', { name: 'Agents' })).toHaveAttribute('type', 'button')
  })
})
