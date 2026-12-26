import { useState, type FormEvent } from 'react'
import { toast } from 'sonner'
import { api } from '../api/client'
import { useAuth } from '../auth/useAuth'
import { Modal } from './Modal'
import { SmallSpinner } from './Spinner'

const MIN_LENGTH = 8

/**
 * Change the signed-in user's password. The current password is required. Every sign-in made with the old password
 * ends, this one too, so this tab carries on with the token the server sends back.
 */
export function ChangePasswordDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { replaceToken } = useAuth()
  const [current, setCurrent] = useState('')
  const [next, setNext] = useState('')
  const [confirm, setConfirm] = useState('')
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)

  const reset = () => {
    setCurrent('')
    setNext('')
    setConfirm('')
    setError('')
  }

  const close = () => {
    reset()
    onClose()
  }

  const problem =
    next && next.length < MIN_LENGTH ? `Use at least ${MIN_LENGTH} characters`
      : confirm && next !== confirm ? "The new passwords don't match"
        : ''

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (problem || !current || !next || !confirm) return
    setSaving(true)
    setError('')
    try {
      const changed = await api.changePassword(current, next)
      if (changed.access_token) replaceToken(changed.access_token)
      toast.success('Password changed')
      close()
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not change the password')
    } finally {
      setSaving(false)
    }
  }

  const field = 'w-full bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 focus:outline-none focus:border-primary-600'

  return (
    <Modal open={open} onClose={close} title="Change password" width="sm">
      <form onSubmit={submit} className="space-y-3">
        <div>
          <label htmlFor="pw-current" className="text-sm font-medium text-surface-700 block mb-1">Current password</label>
          <input id="pw-current" type="password" autoComplete="current-password" value={current}
            onChange={e => setCurrent(e.target.value)} className={field} />
        </div>
        <div>
          <label htmlFor="pw-new" className="text-sm font-medium text-surface-700 block mb-1">New password</label>
          <input id="pw-new" type="password" autoComplete="new-password" value={next}
            onChange={e => setNext(e.target.value)} className={field} />
        </div>
        <div>
          <label htmlFor="pw-confirm" className="text-sm font-medium text-surface-700 block mb-1">Repeat new password</label>
          <input id="pw-confirm" type="password" autoComplete="new-password" value={confirm}
            onChange={e => setConfirm(e.target.value)} className={field} />
        </div>
        {(problem || error) && <p role="alert" className="text-xs text-red-600">{problem || error}</p>}
        <div className="flex justify-end gap-2 pt-1">
          <button type="button" onClick={close}
            className="px-3 py-2 text-sm rounded-md border border-surface-200 text-surface-700 hover:bg-surface-50">
            Cancel
          </button>
          <button type="submit" disabled={saving || !!problem || !current || !next || !confirm}
            className="px-3 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500 disabled:opacity-40 disabled:cursor-not-allowed flex items-center gap-2">
            {saving && <SmallSpinner className="text-white" />}
            Change password
          </button>
        </div>
      </form>
    </Modal>
  )
}
