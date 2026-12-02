import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const signup = vi.fn()
vi.mock('../../auth/useAuth', () => ({ useAuth: () => ({ signupEnabled: true, signup }) }))

import { Signup } from '../Signup'

function renderSignup() {
  return render(
    <MemoryRouter initialEntries={['/signup']}>
      <Routes>
        <Route path="/signup" element={<Signup />} />
        <Route path="/" element={<p>Home</p>} />
        <Route path="/onboarding" element={<p>Wizard</p>} />
      </Routes>
    </MemoryRouter>,
  )
}

function fill({ name = 'Jane Smith', email = 'jane@example.com', password = 'a-long-password', team = 'Payments' } = {}) {
  fireEvent.change(screen.getByLabelText('Full name'), { target: { value: name } })
  fireEvent.change(screen.getByLabelText('Email'), { target: { value: email } })
  fireEvent.change(screen.getByLabelText('Password'), { target: { value: password } })
  fireEvent.change(screen.getByLabelText('Team name'), { target: { value: team } })
}

const createAccount = () => screen.getByRole('button', { name: 'Create account' })

beforeEach(() => {
  signup.mockReset()
  signup.mockResolvedValue(undefined)
})

describe('Sign-up', () => {
  // The setup wizard retired; a new account starts on Home's setup checklist
  it('lands a new account on Home, not a setup wizard', async () => {
    renderSignup()
    fill({ team: 'Example' })
    fireEvent.click(createAccount())

    expect(await screen.findByText('Home')).toBeInTheDocument()
    await waitFor(() => expect(signup).toHaveBeenCalledWith('Jane Smith', 'jane@example.com', 'a-long-password', 'Example'))
    expect(screen.queryByText('Wizard')).not.toBeInTheDocument()
  })

  it('asks for an email and a team name', () => {
    renderSignup()
    expect(screen.getByLabelText('Email')).toHaveAttribute('placeholder', 'jane@example.com')
    expect(screen.getByLabelText('Email')).toHaveAttribute('autocomplete', 'email')
    expect(screen.getByLabelText('Team name')).toHaveAttribute('placeholder', 'Payments')
    // The browser isn't asked to fill in a company
    expect(screen.getByLabelText('Team name')).not.toHaveAttribute('autocomplete')
    expect(screen.queryByText('Work email')).not.toBeInTheDocument()
    expect(screen.queryByText('Company name')).not.toBeInTheDocument()
  })

  it('takes any email address, with no hint about it', () => {
    renderSignup()
    fill({ email: 'jane@gmail.com' })
    fireEvent.blur(screen.getByLabelText('Email'))
    expect(screen.queryByText(/work email/i)).not.toBeInTheDocument()
    expect(createAccount()).toBeEnabled()
  })

  it('has no terms to agree to', () => {
    renderSignup()
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument()
    expect(screen.queryByText(/Terms of Service|Privacy Policy/)).not.toBeInTheDocument()
    fill()
    expect(createAccount()).toBeEnabled()
  })

  it('sends someone with an account to sign in', () => {
    renderSignup()
    expect(screen.getByText(/Already have an account\?/)).toHaveTextContent('Already have an account? Sign in')
    expect(screen.getByRole('link', { name: 'Sign in' })).toHaveAttribute('href', '/login')
  })

  describe('holds Create account until the names are long enough for the server', () => {
    it.each([
      ['Full name', { name: 'J' }],
      ['Team name', { team: 'P' }],
      // The server counts code points, not UTF-16 units: one emoji is one
      ['an emoji Full name', { name: '\u{1F600}' }],
      ['an emoji Team name', { team: '\u{1F600}' }],
    ])('%s of one character', (_, short) => {
      renderSignup()
      fill(short)
      expect(createAccount()).toBeDisabled()
    })

    // No stricter than the server either: it trims nothing, and two emoji are two
    it.each([
      ['two characters each', { name: 'Jo', team: 'Ux' }],
      ['two spaces', { name: '  ', team: '  ' }],
      ['a space and a letter', { name: ' J', team: ' P' }],
      ['two emoji', { name: '\u{1F600}\u{1F600}', team: '\u{1F600}\u{1F600}' }],
    ])('lets %s through', (_, names) => {
      renderSignup()
      fill(names)
      expect(createAccount()).toBeEnabled()
    })

    it('never sends a name the server would refuse', () => {
      renderSignup()
      fill({ name: 'J' })
      fireEvent.submit(createAccount().closest('form')!)
      expect(signup).not.toHaveBeenCalled()
    })
  })

  describe('when the server says no', () => {
    it("shows the server's sentence as it is", async () => {
      signup.mockRejectedValue(new Error('That email already has an account. Sign in instead.'))
      renderSignup()
      fill()
      fireEvent.click(createAccount())
      expect(await screen.findByRole('alert')).toHaveTextContent('That email already has an account. Sign in instead.')
    })

    it.each([
      ['something that is not an error', 'nope'],
      ['an error without words', new Error('')],
    ])('says it couldn\'t create the account for %s', async (_, thrown) => {
      signup.mockRejectedValue(thrown)
      renderSignup()
      fill()
      fireEvent.click(createAccount())
      expect(await screen.findByRole('alert')).toHaveTextContent("Couldn't create your account. Try again.")
    })
  })
})
