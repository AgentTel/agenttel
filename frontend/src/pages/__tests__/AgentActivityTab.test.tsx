import { describe, it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

vi.mock('../../components/agent-shared/AgentLogPanel', () => ({ AgentLogPanel: () => null }))

import { AgentActivityTab } from '../../components/agent-shared/AgentActivityTab'

describe('AgentActivityTab', () => {
  it('links to the full audit log, above what the agent put in the tab', () => {
    render(
      <MemoryRouter>
        <AgentActivityTab agentId="slo-agent"><p>The agent's own rows</p></AgentActivityTab>
      </MemoryRouter>,
    )
    expect(screen.getByRole('link', { name: 'Full audit log' })).toHaveAttribute('href', '/settings/audit')
    expect(screen.getByText("The agent's own rows")).toBeInTheDocument()
  })
})
