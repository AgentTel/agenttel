import { useState, type FormEvent } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { createColumnHelper } from '@tanstack/react-table'
import { api, type TeamRole, type TeamUser } from '../api/client'
import { useAuth } from '../auth/useAuth'
import { copyWithToast } from '../lib/clipboard'
import { Button, Card, DataTable, EmptyState, Pill, toastDone, toastFailed, useWriteAccess } from '../ui'

const ROLES: { value: TeamRole; label: string; hint: string }[] = [
  { value: 'viewer', label: 'Viewer', hint: 'Sees everything, changes nothing.' },
  { value: 'operator', label: 'Operator', hint: 'Also accepts decisions and changes SLO targets.' },
  { value: 'admin', label: 'Admin', hint: 'Also manages settings and the team.' },
]

const ROLE_LABEL = Object.fromEntries(ROLES.map(r => [r.value, r.label])) as Record<TeamRole, string>

const INPUT = 'h-control w-full rounded-lg border border-line-strong bg-surface px-2.5 text-[13px] text-text'

const col = createColumnHelper<TeamUser>()

/**
 * Settings → Team. Sign-up is off unless SIGNUP_ENABLED is
 * true, so this is how teammates get an account: add them, then hand over the
 * one-time password. Every change here is an admin's: anyone else reads the list
 * with no controls on its rows, and Add teammate explains instead of acting.
 */
export function TeamSettings() {
  const { user } = useAuth()
  const canWrite = useWriteAccess().check('admin').allowed
  const queryClient = useQueryClient()
  const team = useQuery({ queryKey: ['team'], queryFn: api.listTeam })
  const [adding, setAdding] = useState(false)
  const [username, setUsername] = useState('')
  const [email, setEmail] = useState('')
  const [role, setRole] = useState<TeamRole>('viewer')
  const [added, setAdded] = useState<{ username: string; password: string } | null>(null)
  const [confirming, setConfirming] = useState<string | null>(null)

  const add = useMutation({
    mutationFn: () => api.addTeammate({ username: username.trim(), email: email.trim(), role }),
    onSuccess: ({ user: created, password }) => {
      setAdded({ username: created.username, password })
      setAdding(false)
      setUsername('')
      setEmail('')
      setRole('viewer')
      void queryClient.invalidateQueries({ queryKey: ['team'] })
    },
    onError: err => toastFailed('Couldn’t add the teammate', err instanceof Error ? err.message : undefined),
  })

  const deactivate = useMutation({
    mutationFn: (member: TeamUser) => api.deactivateTeammate(member.id),
    onSuccess: (_, member) => {
      setConfirming(null)
      toastDone(`${member.username} can no longer sign in`)
      void queryClient.invalidateQueries({ queryKey: ['team'] })
    },
    onError: err => toastFailed('Couldn’t deactivate', err instanceof Error ? err.message : undefined),
  })

  // Only an email has an @: sign-in reads a name with one as an email (the server refuses it in a username)
  const usernameHasAt = username.includes('@')
  const valid = username.trim().length >= 3 && !usernameHasAt && email.includes('@')
  const submit = (e: FormEvent) => {
    e.preventDefault()
    if (valid) add.mutate()
  }

  const columns = [
    col.accessor('username', {
      header: 'Person',
      enableSorting: false,
      meta: { primary: true },
      cell: ({ row }) => (
        <span>
          <span className="font-medium">{row.original.username}</span>
          {row.original.id === user?.id && <span className="text-text-3"> (you)</span>}
          <span className="text-text-3"> · {row.original.email}</span>
        </span>
      ),
    }),
    col.accessor('role', { header: 'Role', enableSorting: false, cell: ({ getValue }) => ROLE_LABEL[getValue()] ?? getValue() }),
    col.accessor('is_active', {
      header: 'Status',
      enableSorting: false,
      cell: ({ getValue }) => getValue()
        ? <span className="text-text-2">Can sign in</span>
        : <Pill tone="nodata" dot="none">Deactivated</Pill>,
    }),
    ...(!canWrite ? [] : [col.display({
      id: 'actions',
      header: () => <span className="sr-only">Actions</span>,
      meta: { align: 'right', label: '' },
      cell: ({ row }) => {
        const member = row.original
        if (!member.is_active || member.id === user?.id) return null
        if (confirming === member.id) {
          return (
            <span className="inline-flex items-center gap-1.5">
              <Button
                size="sm"
                variant="danger"
                write="admin"
                title="They can’t sign in after this"
                disabled={deactivate.isPending}
                onClick={() => deactivate.mutate(member)}
              >
                Deactivate {member.username}
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setConfirming(null)}>Cancel</Button>
            </span>
          )
        }
        return <Button size="sm" variant="ghost" write="admin" onClick={() => setConfirming(member.id)}>Deactivate</Button>
      },
    })]),
  ]

  return (
    <div className="space-y-4">
      <p className="text-[13px] text-text-2">
        People who can sign in. Sign-up is off unless the server sets SIGNUP_ENABLED, so admins add teammates here.
      </p>

      {added && (
        <div role="status" className="rounded-lg border border-line bg-ok-soft px-4 py-3 text-[13px]">
          <p className="text-text">
            <span className="font-medium">{added.username}</span> can sign in with this password. It won’t be shown
            again; they can change it after signing in.
          </p>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <code className="select-all rounded border border-line bg-surface px-2 py-1 font-mono text-[12.5px]">{added.password}</code>
            <Button size="sm" onClick={() => void copyWithToast(added.password, 'Password')}>Copy</Button>
            <Button size="sm" variant="ghost" className="ml-auto" onClick={() => setAdded(null)}>Done</Button>
          </div>
        </div>
      )}

      {team.isPending ? (
        <p role="status" className="py-6 text-center text-[13px] text-text-3">Loading the team…</p>
      ) : team.isError ? (
        <EmptyState title="The team didn’t load" action={<Button onClick={() => void team.refetch()}>Try again</Button>} />
      ) : (
        <DataTable data={team.data} columns={columns} getRowId={m => m.id} label="Team" />
      )}

      <Card padding="none">
        <div className="grid gap-2.5 px-4 py-3.5 text-[12.5px] text-text-2 sm:grid-cols-3">
          {ROLES.map(r => (
            <div key={r.value}>
              <b className="block text-[13px] font-semibold text-text">{r.label}</b>
              {r.hint}
            </div>
          ))}
        </div>

        <div className="border-t border-line px-4 py-3.5">
          {adding ? (
            <form onSubmit={submit} aria-label="Add a teammate" className="grid items-end gap-2.5 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_140px_auto]">
              <div>
                <label htmlFor="team-username" className="mb-1 block text-[13px] font-medium">Username</label>
                <input
                  id="team-username" value={username} onChange={e => setUsername(e.target.value)} autoComplete="off" className={INPUT}
                  aria-invalid={usernameHasAt || undefined} aria-describedby={usernameHasAt ? 'team-username-problem' : undefined}
                />
                {usernameHasAt && (
                  <p id="team-username-problem" role="alert" className="mt-1 text-xs text-bad-text">
                    A username can’t have an @. The email goes in its own box.
                  </p>
                )}
              </div>
              <div>
                <label htmlFor="team-email" className="mb-1 block text-[13px] font-medium">Email</label>
                <input id="team-email" type="email" value={email} onChange={e => setEmail(e.target.value)} autoComplete="off" placeholder="name@company.com" className={INPUT} />
              </div>
              <div>
                <label htmlFor="team-role" className="mb-1 block text-[13px] font-medium">Role</label>
                <select id="team-role" value={role} onChange={e => setRole(e.target.value as TeamRole)} className={INPUT}>
                  {ROLES.map(r => <option key={r.value} value={r.value}>{r.label}</option>)}
                </select>
              </div>
              <div className="flex gap-2">
                <Button type="submit" variant="primary" write="admin" disabled={add.isPending || !valid}>
                  {add.isPending ? 'Adding…' : 'Add teammate'}
                </Button>
                <Button variant="ghost" onClick={() => setAdding(false)}>Cancel</Button>
              </div>
            </form>
          ) : (
            <Button variant="primary" write="admin" onClick={() => setAdding(true)}>Add teammate</Button>
          )}
        </div>
      </Card>
    </div>
  )
}
