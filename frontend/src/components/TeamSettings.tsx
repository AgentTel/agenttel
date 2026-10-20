import { useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { Check, Copy } from 'lucide-react'
import { api, type TeamRole, type TeamUser } from '../api/client'
import { useAuth } from '../auth/useAuth'
import { SmallSpinner } from './Spinner'

const ROLES: { value: TeamRole; label: string; hint: string }[] = [
  { value: 'viewer', label: 'Viewer', hint: 'sees everything, changes nothing' },
  { value: 'operator', label: 'Operator', hint: 'also approves agent actions and manages agents' },
  { value: 'admin', label: 'Admin', hint: 'also manages the team and settings' },
]

/**
 * Settings → Team (admins). Sign-up is off on a self-hosted install, so this is
 * how teammates get an account: add them, then hand over the one-time password.
 */
export function TeamSettings() {
  const { user } = useAuth()
  const queryClient = useQueryClient()
  const team = useQuery({ queryKey: ['team'], queryFn: api.listTeam })
  const [username, setUsername] = useState('')
  const [email, setEmail] = useState('')
  const [role, setRole] = useState<TeamRole>('viewer')
  const [added, setAdded] = useState<{ username: string; password: string } | null>(null)
  const [copied, setCopied] = useState(false)

  const add = useMutation({
    mutationFn: () => api.addTeammate({ username: username.trim(), email: email.trim(), role }),
    onSuccess: ({ user: created, password }) => {
      setAdded({ username: created.username, password })
      setCopied(false)
      setUsername('')
      setEmail('')
      setRole('viewer')
      void queryClient.invalidateQueries({ queryKey: ['team'] })
    },
    onError: (err) => toast.error(err instanceof Error ? err.message : 'Could not add the teammate'),
  })

  const deactivate = useMutation({
    mutationFn: (member: TeamUser) => api.deactivateTeammate(member.id),
    onSuccess: (_, member) => {
      toast.success(`${member.username} can no longer sign in`)
      void queryClient.invalidateQueries({ queryKey: ['team'] })
    },
    onError: (err) => toast.error(err instanceof Error ? err.message : 'Could not deactivate'),
  })

  const submit = (e: FormEvent) => {
    e.preventDefault()
    if (username.trim().length >= 3 && email.includes('@')) add.mutate()
  }

  const copy = async () => {
    if (!added) return
    try {
      await navigator.clipboard.writeText(added.password)
      setCopied(true)
    } catch {
      toast.error('Copy failed; select the password instead')
    }
  }

  const field = 'bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 focus:outline-none focus:border-primary-600'

  return (
    <section className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-6 space-y-5">
      <div>
        <h2 className="text-lg font-medium">Team</h2>
        <p className="text-sm text-surface-600 mt-1">
          People who can sign in to this AgentTel. Add a teammate, then give them the password shown once.
          They can change it after signing in.
        </p>
      </div>

      <form onSubmit={submit} className="flex flex-wrap items-end gap-2" aria-label="Add a teammate">
        <div>
          <label htmlFor="team-username" className="text-xs font-medium text-surface-600 block mb-1">Username</label>
          <input id="team-username" value={username} onChange={e => setUsername(e.target.value)}
            autoComplete="off" className={`${field} w-40`} />
        </div>
        <div>
          <label htmlFor="team-email" className="text-xs font-medium text-surface-600 block mb-1">Email</label>
          <input id="team-email" type="email" value={email} onChange={e => setEmail(e.target.value)}
            autoComplete="off" className={`${field} w-56`} />
        </div>
        <div>
          <label htmlFor="team-role" className="text-xs font-medium text-surface-600 block mb-1">Role</label>
          <select id="team-role" value={role} onChange={e => setRole(e.target.value as TeamRole)} className={field}>
            {ROLES.map(r => <option key={r.value} value={r.value}>{r.label}</option>)}
          </select>
        </div>
        <button type="submit" disabled={add.isPending || username.trim().length < 3 || !email.includes('@')}
          className="px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500 disabled:opacity-40 disabled:cursor-not-allowed flex items-center gap-2">
          {add.isPending && <SmallSpinner className="text-white" />}
          Add teammate
        </button>
      </form>
      <p className="text-xs text-surface-500 -mt-3">
        {ROLES.find(r => r.value === role)?.label}: {ROLES.find(r => r.value === role)?.hint}.
      </p>

      {added && (
        <div role="status" className="rounded-lg border border-green-200 bg-green-50 px-4 py-3">
          <p className="text-sm text-green-800">
            <span className="font-medium">{added.username}</span> can sign in with this password. It won't be shown again.
          </p>
          <div className="mt-2 flex items-center gap-2">
            <code className="text-sm bg-white border border-green-200 rounded px-2 py-1 select-all">{added.password}</code>
            <button type="button" onClick={copy} aria-label="Copy password"
              className="p-1.5 rounded text-green-700 hover:bg-green-100">
              {copied ? <Check className="w-4 h-4" /> : <Copy className="w-4 h-4" />}
            </button>
            <button type="button" onClick={() => setAdded(null)} className="ml-auto text-xs text-green-700 hover:underline">
              Done
            </button>
          </div>
        </div>
      )}

      {team.isLoading ? (
        <div className="flex items-center gap-2 text-sm text-surface-500"><SmallSpinner /> Loading the team...</div>
      ) : team.isError ? (
        <p className="text-sm text-red-600">Could not load the team.</p>
      ) : (
        <table className="w-full text-sm">
          <thead>
            <tr className="text-left text-xs text-surface-500 border-b border-surface-200">
              <th className="py-2 font-medium">Username</th>
              <th className="py-2 font-medium">Email</th>
              <th className="py-2 font-medium">Role</th>
              <th className="py-2 font-medium">Status</th>
              <th className="py-2" />
            </tr>
          </thead>
          <tbody>
            {(team.data ?? []).map(member => (
              <tr key={member.id} className="border-b border-surface-100 last:border-0">
                <td className="py-2 text-surface-800">
                  {member.username}{member.id === user?.id && <span className="text-surface-400"> (you)</span>}
                </td>
                <td className="py-2 text-surface-600">{member.email}</td>
                <td className="py-2 text-surface-600 capitalize">{member.role}</td>
                <td className="py-2">
                  {member.is_active
                    ? <span className="text-green-700">Active</span>
                    : <span className="text-surface-400">Deactivated</span>}
                </td>
                <td className="py-2 text-right">
                  {member.is_active && member.id !== user?.id && (
                    <button type="button"
                      onClick={() => {
                        if (window.confirm(`Deactivate ${member.username}? They won't be able to sign in.`)) {
                          deactivate.mutate(member)
                        }
                      }}
                      className="text-xs text-red-600 hover:underline">
                      Deactivate
                    </button>
                  )}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </section>
  )
}
