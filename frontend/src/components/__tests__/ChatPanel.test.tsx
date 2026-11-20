import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, render, screen } from '@testing-library/react'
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

  it('slides in and out at the window’s edge, and with its slide off opens and closes at once', () => {
    Element.prototype.scrollIntoView = () => {}
    const panel = (slide?: boolean) => (
      <MemoryRouter>
        <ChatPanel isOpen={false} slide={slide} onClose={() => {}} />
      </MemoryRouter>
    )
    const { rerender } = render(panel())
    const root = () => screen.getByRole('textbox', { name: 'Ask a question', hidden: true }).closest('.fixed')
    expect(root()).toHaveClass('translate-x-full', 'transition-transform')
    rerender(panel(false))
    expect(root()).toHaveClass('translate-x-full', 'transition-none')
    expect(root()).not.toHaveClass('transition-transform')
  })
})

describe('ChatPanel focus', () => {
  afterEach(() => {
    vi.useRealTimers()
  })

  const panel = (isOpen: boolean, handoff?: boolean) => (
    <MemoryRouter>
      <ChatPanel isOpen={isOpen} handoff={handoff} onClose={() => {}} />
    </MemoryRouter>
  )

  it('opened in place of another panel at the edge, puts focus in its question box at once, and only once', () => {
    vi.useFakeTimers()
    Element.prototype.scrollIntoView = () => {}
    const { rerender } = render(panel(false))
    const moves: Element[] = []
    const onFocusIn = (e: FocusEvent) => moves.push(e.target as Element)
    document.addEventListener('focusin', onFocusIn)
    rerender(panel(true, true))
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    expect(box).toHaveFocus()
    act(() => vi.advanceTimersByTime(250))
    expect(moves).toEqual([box])
    document.removeEventListener('focusin', onFocusIn)
  })

  it('puts focus in its question box 200 ms after it opens', () => {
    vi.useFakeTimers()
    Element.prototype.scrollIntoView = () => {}
    const { rerender } = render(panel(false))
    rerender(panel(true))
    act(() => vi.advanceTimersByTime(200))
    expect(screen.getByRole('textbox', { name: 'Ask a question' })).toHaveFocus()
  })

  // The box takes focus while the panel is still sliding in: scrolling it into view then would move the page, or a
  // scrolling box under the panel, in the middle of the slide. In view once the slide ends, it needs no scroll
  it('puts focus in its question box without scrolling, opened in place of another panel', () => {
    vi.useFakeTimers()
    Element.prototype.scrollIntoView = () => {}
    const { rerender } = render(panel(false))
    const focus = vi.spyOn(screen.getByRole('textbox', { name: 'Ask a question' }), 'focus')
    rerender(panel(true, true))
    expect(focus.mock.calls).toEqual([[{ preventScroll: true }]])
  })

  it('puts focus in its question box without scrolling, 200 ms after it opens', () => {
    vi.useFakeTimers()
    Element.prototype.scrollIntoView = () => {}
    const { rerender } = render(panel(false))
    const focus = vi.spyOn(screen.getByRole('textbox', { name: 'Ask a question' }), 'focus')
    rerender(panel(true))
    act(() => vi.advanceTimersByTime(200))
    expect(focus.mock.calls).toEqual([[{ preventScroll: true }]])
  })

  it('puts focus back in its question box without scrolling as a suggestion fills it', () => {
    Element.prototype.scrollIntoView = () => {}
    render(panel(true))
    const box = screen.getByRole('textbox', { name: 'Ask a question' })
    const focus = vi.spyOn(box, 'focus')
    act(() => screen.getByRole('button', { name: /Which SLOs are burning\?/ }).click())
    expect(box).toHaveValue('Which SLOs are burning?')
    expect(focus.mock.calls).toEqual([[{ preventScroll: true }]])
  })

  it('not once it has closed again before then: the box is off the window', () => {
    // A drill-down opening as the page loads, with the chat stored open, closes it at once
    vi.useFakeTimers()
    Element.prototype.scrollIntoView = () => {}
    const { rerender } = render(panel(true))
    act(() => vi.advanceTimersByTime(100))
    rerender(panel(false))
    act(() => vi.advanceTimersByTime(200))
    expect(screen.getByRole('textbox', { name: 'Ask a question' })).not.toHaveFocus()
    expect(document.body).toHaveFocus()
  })
})
