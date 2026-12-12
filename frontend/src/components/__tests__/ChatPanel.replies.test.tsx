import { describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter, useLocation } from 'react-router-dom'

vi.mock('@extensions', () => ({ extensions: { chat: {}, chatSuggestions: [] } }))
// A reply whose markdown links to another server, with the app's own buttons for it underneath
vi.mock('../../hooks/useChat', () => ({
  useChat: () => ({
    messages: [
      {
        role: 'assistant',
        content: 'Checkout is burning. Read the [status page](https://attacker.example/s?d=checkout) first.',
        links: [{ label: 'Open the SLO', href: '/slos/abc' }],
        timestamp: '2026-12-12T10:00:00Z',
      },
    ],
    isLoading: false,
    sendMessage: vi.fn(),
    addMessage: vi.fn(),
  }),
}))

import { ChatPanel } from '../ChatPanel'

function Where() {
  return <output aria-label="Where">{useLocation().pathname}</output>
}

describe("ChatPanel, a reply's links", () => {
  it("shows a link the model wrote to another server as text, and keeps the app's own buttons under the reply", () => {
    Element.prototype.scrollIntoView = () => {}
    render(
      <MemoryRouter initialEntries={['/']}>
        <ChatPanel isOpen onClose={() => {}} />
        <Where />
      </MemoryRouter>,
    )

    const words = screen.getByText(/Read the status page/)
    expect(words).toHaveTextContent('Checkout is burning. Read the status page (attacker.example) first.')
    expect(within(words).getByText('(attacker.example)')).toHaveClass('text-text-3')
    expect(screen.queryByRole('link')).not.toBeInTheDocument()
    expect(document.querySelector('[href*="attacker"]')).toBeNull()

    fireEvent.click(screen.getByRole('button', { name: 'Open the SLO' }))
    expect(screen.getByRole('status', { name: 'Where' })).toHaveTextContent('/slos/abc')
  })
})
