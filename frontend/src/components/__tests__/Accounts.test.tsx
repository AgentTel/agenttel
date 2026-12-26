import { describe, it, expect, vi, beforeEach } from 'vitest'
import userEvent from '@testing-library/user-event'
import { render, screen, waitFor, within } from '../../test/utils'
import { WriteAccessProvider } from '@/ui/WriteAccess'

const { listTeam, addTeammate, deactivateTeammate, changePassword } = vi.hoisted(() => ({
  listTeam: vi.fn(),
  addTeammate: vi.fn(),
  deactivateTeammate: vi.fn(),
  changePassword: vi.fn(),
}))

vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>()
  return { ...actual, api: { ...actual.api, listTeam, addTeammate, deactivateTeammate, changePassword } }
})
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }))

const auth = { signupEnabled: false }
const replaceToken = vi.hoisted(() => vi.fn())
vi.mock('../../auth/useAuth', () => ({
  useAuth: () => ({
    user: { id: 'me', username: 'admin', role: 'admin', tenant_id: 'default' },
    authEnabled: true,
    signupEnabled: auth.signupEnabled,
    signup: vi.fn(),
    replaceToken,
  }),
}))

import { TeamSettings } from '../TeamSettings'
import { ChangePasswordDialog } from '../ChangePasswordDialog'
import { Signup } from '../../pages/Signup'

const member = (id: string, username: string, extra: object = {}) => ({
  id, username, email: `${username}@t.test`, role: 'viewer', tenant_id: 'default',
  created_at: '2026-10-20T00:00:00Z', is_active: true, ...extra,
})

beforeEach(() => {
  vi.clearAllMocks()
  auth.signupEnabled = false
})

describe('Settings → Team', () => {
  it('adds a teammate and shows their password once', async () => {
    listTeam.mockResolvedValue([member('me', 'admin', { role: 'admin' })])
    addTeammate.mockResolvedValue({ user: member('u2', 'sam'), password: 'fake-Passw0rd-Temp-x' })
    const user = userEvent.setup()
    render(<TeamSettings />)

    await user.click(await screen.findByRole('button', { name: 'Add teammate' }))
    await user.type(screen.getByLabelText('Username'), 'sam')
    await user.type(screen.getByLabelText('Email'), 'sam@t.test')
    await user.selectOptions(screen.getByLabelText('Role'), 'operator')
    await user.click(screen.getByRole('button', { name: 'Add teammate' }))

    await waitFor(() => expect(addTeammate).toHaveBeenCalledWith({ username: 'sam', email: 'sam@t.test', role: 'operator' }))
    expect(await screen.findByText('fake-Passw0rd-Temp-x')).toBeInTheDocument()
    expect(screen.getByText(/be shown again/)).toBeInTheDocument()
  })

  it("says a username can't have an @, and won't send one", async () => {
    listTeam.mockResolvedValue([member('me', 'admin', { role: 'admin' })])
    const user = userEvent.setup()
    render(<TeamSettings />)

    await user.click(await screen.findByRole('button', { name: 'Add teammate' }))
    await user.type(screen.getByLabelText('Username'), 'sam@t.test')
    await user.type(screen.getByLabelText('Email'), 'sam@t.test')
    expect(screen.getByRole('alert')).toHaveTextContent('A username can’t have an @')
    expect(screen.getByRole('button', { name: 'Add teammate' })).toBeDisabled()
    expect(addTeammate).not.toHaveBeenCalled()
  })

  it('deactivates teammates but never yourself', async () => {
    listTeam.mockResolvedValue([member('me', 'admin', { role: 'admin' }), member('u2', 'sam')])
    deactivateTeammate.mockResolvedValue({ deactivated: true })
    const user = userEvent.setup()
    render(<TeamSettings />)

    const buttons = await screen.findAllByRole('button', { name: 'Deactivate' })
    expect(buttons).toHaveLength(1) // only sam's row
    await user.click(buttons[0]!)
    // It asks in the row first, and Cancel backs out
    expect(deactivateTeammate).not.toHaveBeenCalled()
    await user.click(screen.getByRole('button', { name: 'Cancel' }))
    await user.click(screen.getByRole('button', { name: 'Deactivate' }))
    await user.click(screen.getByRole('button', { name: 'Deactivate sam' }))
    await waitFor(() => expect(deactivateTeammate).toHaveBeenCalledWith('u2'))
  })

  it('says so when the team fails to load, and tries again', async () => {
    listTeam.mockRejectedValueOnce(new Error('API error: 500')).mockResolvedValue([member('me', 'admin', { role: 'admin' })])
    const user = userEvent.setup()
    render(<TeamSettings />)

    await user.click(await screen.findByRole('button', { name: 'Try again' }))
    expect(await screen.findByRole('table', { name: 'Team' })).toBeInTheDocument()
  })

  it('explains the three roles', async () => {
    listTeam.mockResolvedValue([])
    render(<TeamSettings />)
    expect(screen.getByText('Sees everything, changes nothing.')).toBeInTheDocument()
    expect(screen.getByText('Also manages settings and the team.')).toBeInTheDocument()
  })

  it('says why admins add teammates: the setting that keeps sign-up off', () => {
    listTeam.mockResolvedValue([])
    render(<TeamSettings />)
    expect(screen.getByText('People who can sign in. Sign-up is off unless the server sets SIGNUP_ENABLED, so admins add teammates here.')).toBeInTheDocument()
  })
})

describe.each([
  ['viewer', 'Only an admin can change this.'],
  ['operator', 'Only an admin can change this.'],
])('Settings → Team, for a %s', (role, refusal) => {
  const renderAs = () => render(
    <WriteAccessProvider readOnlyDemo={false} role={role}>
      <TeamSettings />
    </WriteAccessProvider>,
  )

  it('lists the team, with no controls on its rows', async () => {
    // What the server sends other roles: no tenant_id or created_at
    listTeam.mockResolvedValue([
      { id: 'me', username: 'admin', email: 'admin@t.test', role: 'admin', is_active: true },
      { id: 'u2', username: 'sam', email: 'sam@t.test', role: 'viewer', is_active: true },
    ])
    renderAs()
    const table = await screen.findByRole('table', { name: 'Team' })
    expect(table).toHaveTextContent('sam')
    expect(table).toHaveTextContent('sam@t.test')
    expect(within(table).queryByRole('button')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Deactivate' })).not.toBeInTheDocument()
  })

  it('explains Add teammate instead of opening the form', async () => {
    listTeam.mockResolvedValue([])
    const user = userEvent.setup()
    renderAs()
    await user.click(await screen.findByRole('button', { name: 'Add teammate' }))
    expect(screen.getByRole('status')).toHaveTextContent(`Add teammate isn't available. ${refusal}`)
    expect(screen.queryByRole('form', { name: 'Add a teammate' })).not.toBeInTheDocument()
    expect(addTeammate).not.toHaveBeenCalled()
  })
})

describe('Change password', () => {
  it("won't submit until the new passwords match and are long enough", async () => {
    const user = userEvent.setup()
    render(<ChangePasswordDialog open onClose={vi.fn()} />)
    await user.type(screen.getByLabelText('Current password'), 'old-password')
    await user.type(screen.getByLabelText('New password'), 'short')
    expect(screen.getByRole('alert')).toHaveTextContent('at least 8')
    await user.clear(screen.getByLabelText('New password'))
    await user.type(screen.getByLabelText('New password'), 'new-password-1')
    await user.type(screen.getByLabelText('Repeat new password'), 'new-password-2')
    expect(screen.getByRole('alert')).toHaveTextContent("don't match")
    expect(screen.getByRole('button', { name: 'Change password' })).toBeDisabled()
  })

  it('shows the server error for a wrong current password, and closes on success', async () => {
    changePassword.mockRejectedValueOnce(new Error('Current password is wrong'))
      .mockResolvedValueOnce({ changed: true, access_token: 'after-the-change', expires_in: 3600 })
    const onClose = vi.fn()
    const user = userEvent.setup()
    render(<ChangePasswordDialog open onClose={onClose} />)
    await user.type(screen.getByLabelText('Current password'), 'not-it')
    await user.type(screen.getByLabelText('New password'), 'new-password-1')
    await user.type(screen.getByLabelText('Repeat new password'), 'new-password-1')
    await user.click(screen.getByRole('button', { name: 'Change password' }))
    expect(await screen.findByText('Current password is wrong')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Change password' }))
    await waitFor(() => expect(onClose).toHaveBeenCalled())
    expect(changePassword).toHaveBeenLastCalledWith('not-it', 'new-password-1')
    // The old sign-in ended with the old password: this tab keeps going on the new token
    expect(replaceToken).toHaveBeenCalledOnce()
    expect(replaceToken).toHaveBeenCalledWith('after-the-change')
  })

  it('keeps the token it has when the server sends none (sign-in off)', async () => {
    changePassword.mockResolvedValueOnce({ changed: true })
    const onClose = vi.fn()
    const user = userEvent.setup()
    render(<ChangePasswordDialog open onClose={onClose} />)
    await user.type(screen.getByLabelText('Current password'), 'old-password')
    await user.type(screen.getByLabelText('New password'), 'new-password-1')
    await user.type(screen.getByLabelText('Repeat new password'), 'new-password-1')
    await user.click(screen.getByRole('button', { name: 'Change password' }))
    await waitFor(() => expect(onClose).toHaveBeenCalled())
    expect(replaceToken).not.toHaveBeenCalled()
  })
})

describe('Sign-up page', () => {
  it('says sign-up is off and points to the admin', () => {
    render(<Signup />)
    expect(screen.getByText('Sign-up is off')).toBeInTheDocument()
    expect(screen.getByText(/Settings → Team/)).toBeInTheDocument()
  })
})
