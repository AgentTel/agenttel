import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen } from '../../test/utils'

vi.mock('../../auth/useAuth', () => ({
  useAuth: () => ({
    login: vi.fn(),
    isAuthenticated: false,
    authEnabled: true,
    signupEnabled: false,
    firstRun: false,
    user: null,
    token: null,
    logout: vi.fn(),
    signup: vi.fn(),
  }),
}))

import { Login } from '../Login'

const NOTE_KEY = 'agenttel_signed_out_after'
const SENTENCE = /^You were signed out after (.+)\. Sign in again to go back to where you were\.$/

/** The note's whole text, as a person reads it. */
function noteText(): string | null {
  const title = screen.queryByText(/^You were signed out after /)
  return title?.closest('p')?.textContent ?? null
}

afterEach(() => {
  sessionStorage.clear()
})

describe('the sign-in page after a sign-in ran out', () => {
  it('says how long the sign-in lasted and that signing in goes back', () => {
    sessionStorage.setItem(NOTE_KEY, '60')
    render(<Login />)
    expect(noteText()).toBe('You were signed out after 60 minutes. Sign in again to go back to where you were.')
  })

  it('reads a one-minute sign-in in the singular', () => {
    sessionStorage.setItem(NOTE_KEY, '1')
    render(<Login />)
    expect(noteText()).toBe('You were signed out after 1 minute. Sign in again to go back to where you were.')
  })

  it.each([
    ['480', '8 hours'],
    ['120', '2 hours'],
    ['90', '90 minutes'],
    ['1440', '24 hours'],
    ['1', '1 minute'],
  ])('reads a %s-minute sign-in as "%s"', (kept, words) => {
    sessionStorage.setItem(NOTE_KEY, kept)
    render(<Login />)
    expect(noteText()).toMatch(SENTENCE)
    expect(noteText()!.match(SENTENCE)![1]).toBe(words)
  })

  it('is a note like the page\'s first sign-in note: the condition in bold, then what to do', () => {
    sessionStorage.setItem(NOTE_KEY, '60')
    render(<Login />)
    const title = screen.getByText('You were signed out after 60 minutes.')
    expect(title.tagName).toBe('B')
    expect(title).toHaveClass('font-medium', 'text-text')
    // The Banner's info tone, as "First sign-in?" uses
    expect(title.closest('div')).toHaveClass('bg-accent-soft')
    // Above the fields: it says why the person is here
    const form = title.closest('form')!
    expect(form.firstElementChild).toContainElement(title)
  })

  it('shows once: not again after a reload', () => {
    sessionStorage.setItem(NOTE_KEY, '60')
    const first = render(<Login />)
    expect(noteText()).not.toBeNull()
    first.unmount()
    render(<Login />)
    expect(noteText()).toBeNull()
  })

  it('says nothing on a plain visit', () => {
    render(<Login />)
    expect(screen.queryByText(/signed out/)).not.toBeInTheDocument()
  })

  it('says nothing for a kept value that is not a lifetime', () => {
    sessionStorage.setItem(NOTE_KEY, 'sixty')
    render(<Login />)
    expect(screen.queryByText(/signed out/)).not.toBeInTheDocument()
  })
})
