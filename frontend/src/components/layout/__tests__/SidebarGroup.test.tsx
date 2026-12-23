import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { SidebarProvider } from '../SidebarContext'
import { SidebarGroup } from '../SidebarGroup'

describe('SidebarGroup', () => {
  // surface-400 is the faint token, for disabled and decorative things only: 2.60:1 on the light sidebar
  it('draws its label in a text colour that reads at 4.5:1 or more, not the faint one', () => {
    render(
      <MemoryRouter>
        <SidebarProvider>
          <SidebarGroup label="Agents">
            <a href="/agents/slo-agent">SLO</a>
          </SidebarGroup>
        </SidebarProvider>
      </MemoryRouter>,
    )
    const label = screen.getByRole('button', { name: 'Agents' })
    expect(label).toHaveClass('text-text-3', 'hover:text-text-2')
    expect(label).not.toHaveClass('text-surface-400')
  })
})
