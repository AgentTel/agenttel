import { describe, it, expect, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const signup = vi.fn().mockResolvedValue(undefined)
vi.mock('../../auth/useAuth', () => ({ useAuth: () => ({ signupEnabled: true, signup }) }))

import { Signup } from '../Signup'

// Q3: the setup wizard retired; a new account starts on Home's setup checklist
describe('Sign-up', () => {
  it('lands a new account on Home, not a setup wizard', async () => {
    render(
      <MemoryRouter initialEntries={['/signup']}>
        <Routes>
          <Route path="/signup" element={<Signup />} />
          <Route path="/" element={<p>Home</p>} />
          <Route path="/onboarding" element={<p>Wizard</p>} />
        </Routes>
      </MemoryRouter>,
    )
    fireEvent.change(screen.getByLabelText('Full name'), { target: { value: 'Jane Smith' } })
    fireEvent.change(screen.getByLabelText('Work email'), { target: { value: 'jane@example.com' } })
    fireEvent.change(screen.getByLabelText('Password'), { target: { value: 'a-long-password' } })
    fireEvent.change(screen.getByLabelText('Company name'), { target: { value: 'Example' } })
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.click(screen.getByRole('button', { name: 'Create account' }))

    expect(await screen.findByText('Home')).toBeInTheDocument()
    await waitFor(() => expect(signup).toHaveBeenCalledWith('Jane Smith', 'jane@example.com', 'a-long-password', 'Example'))
    expect(screen.queryByText('Wizard')).not.toBeInTheDocument()
  })
})
