import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

// A registry with suggestions for its own pages, as an extension declares them
vi.mock('@extensions', () => ({
  extensions: {
    chat: {},
    chatSuggestions: [{ matches: (page: string) => page.includes('runbook'), questions: ['Which runbook ran last?'] }],
  },
}))
vi.mock('../../hooks/useChat', () => ({
  useChat: () => ({ messages: [], isLoading: false, sendMessage: vi.fn(), addMessage: vi.fn() }),
}))

import { ChatPanel, type ChatPanelContext } from '../ChatPanel'

function open(context?: ChatPanelContext) {
  Element.prototype.scrollIntoView = () => {}
  render(
    <MemoryRouter>
      <ChatPanel isOpen onClose={() => {}} context={context} />
    </MemoryRouter>,
  )
}

describe('ChatPanel', () => {
  it('says what answers draw on: agents, services and SLOs', () => {
    open()
    expect(screen.getByText('Questions are answered using context from your agents, services and SLOs.')).toBeInTheDocument()
  })

  it("suggests Home's two questions on Home", () => {
    open({ page: '/' })
    expect(screen.getAllByRole('button').map(b => b.textContent).filter(t => t?.endsWith('?'))).toEqual([
      "What's the current reliability status?",
      'Which agents need attention?',
    ])
  })

  it("suggests an extension's questions on its own pages", () => {
    open({ page: 'runbook-detail' })
    expect(screen.getByRole('button', { name: /Which runbook ran last\?/ })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /What should I focus on\?/ })).not.toBeInTheDocument()
  })

  it("keeps core's suggestions on core's pages", () => {
    open({ page: 'slos' })
    expect(screen.getByRole('button', { name: /Which SLOs are burning\?/ })).toBeInTheDocument()
  })

  it('names the context the way the caller labels it, after a service', () => {
    open({ page: 'runbook-detail', label: 'Runbook #42' })
    expect(screen.getByText('Context: Runbook #42')).toBeInTheDocument()
  })

  it('names the service first, when the caller gives both', () => {
    open({ page: 'runbook-detail', service: 'checkout', label: 'Runbook #42' })
    expect(screen.getByText('Context: checkout')).toBeInTheDocument()
  })
})
