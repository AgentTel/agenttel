import { describe, it, expect, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Dialog } from '../Dialog'
import { FilterChips } from '../FilterChips'
import { Segmented } from '../Segmented'

const OPTIONS = [
  { value: 'all', label: 'All services' },
  { value: 'checkout', label: 'checkout' },
]

describe('FilterChips and Segmented', () => {
  it.each([FilterChips, Segmented])('%o names the group, marks the choice and reports a new one', async Group => {
    const onChange = vi.fn()
    render(<Group label="Service" options={OPTIONS} value="all" onChange={onChange} />)
    const group = screen.getByRole('group', { name: 'Service' })
    expect(within(group).getByRole('button', { name: 'All services' })).toHaveAttribute('aria-pressed', 'true')
    expect(within(group).getByRole('button', { name: 'checkout' })).toHaveAttribute('aria-pressed', 'false')
    await userEvent.click(within(group).getByRole('button', { name: 'checkout' }))
    expect(onChange).toHaveBeenCalledWith('checkout')
  })
})

describe('Dialog', () => {
  it('is a labelled modal that closes with Escape or Close', async () => {
    const onOpenChange = vi.fn()
    render(
      <Dialog open onOpenChange={onOpenChange} title="Accept 16 proposals?" description="Each ticked operation gets its SLOs." footer={<button>Create</button>}>
        <p>Body</p>
      </Dialog>,
    )
    const dialog = screen.getByRole('dialog', { name: 'Accept 16 proposals?' })
    expect(dialog).toHaveAccessibleDescription('Each ticked operation gets its SLOs.')
    await userEvent.keyboard('{Escape}')
    expect(onOpenChange).toHaveBeenLastCalledWith(false)
    await userEvent.click(within(dialog).getByRole('button', { name: 'Close' }))
    expect(onOpenChange).toHaveBeenCalledTimes(2)
  })
})
