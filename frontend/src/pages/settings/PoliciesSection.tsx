import { useMutation, useQueryClient } from '@tanstack/react-query'
import { AccessError, api, type AgentInfo, type AgentStatus } from '@/api/client'
import { allAgentMeta } from '@/agents/meta'
import { useAgents } from '@/hooks/useAgents'
import { formatWhen } from '@/lib/format'
import { Button, Card, EmptyState, toastDone, toastFailed, toastRefused, useWriteAccess } from '@/ui'

interface Policy {
  value: string
  label: string
  what: string
}

/** What each policy means, in the words the section uses (mock 6, M6b 4). Ask me first is the default. */
const POLICIES: Policy[] = [
  { value: 'require-approval', label: 'Ask me first', what: 'It proposes; you accept or decline in Decisions.' },
  { value: 'auto-approve', label: 'Act on its own', what: 'It acts, then records what it did in the audit log.' },
  // It keeps watching and updating statuses; each action it would take is a "Would have …" audit row
  {
    value: 'record-only',
    label: 'Off: record only',
    what: 'It keeps watching and records what it would have done in the audit log. It never acts and never asks you.',
  },
]
const DEFAULT_POLICY = 'require-approval'

const RUN_STATE: Record<AgentStatus, string> = {
  running: 'Running',
  idle: 'Idle',
  stopped: 'Stopped',
  error: 'Stopped by an error',
}

const SELECT = 'h-control w-full rounded-lg border border-line-strong bg-surface px-2.5 text-[13px] text-text disabled:bg-surface-2 disabled:text-text-2'

/**
 * Settings → Agent policies (mock 6): what each agent may do without asking.
 * A change saves at once, with Undo; a failed save puts the old value back.
 */
export function PoliciesSection() {
  const agents = useAgents()
  const rows = allAgentMeta().flatMap(meta => meta.policy ? [{ id: meta.id, ...meta.policy }] : [])
  const canWrite = useWriteAccess().check('admin').allowed

  return (
    <div className="space-y-4">
      <p className="text-[13px] text-text-2">
        What each agent may do without asking. Every action is recorded in the audit log either way.
      </p>

      {agents.isError ? (
        <EmptyState title="The agents didn’t load" action={<Button onClick={() => void agents.refetch()}>Try again</Button>} />
      ) : (
        <Card padding="none" className="divide-y divide-line">
          {rows.map(row => (
            <PolicyRow
              key={row.id}
              agentId={row.id}
              label={row.label}
              description={row.description}
              agent={agents.data?.find(a => a.id === row.id)}
              loading={agents.isPending}
              canWrite={canWrite}
            />
          ))}
        </Card>
      )}

      {!canWrite && (
        <Card className="flex flex-wrap items-center gap-2 px-4 py-3">
          <span className="text-xs text-text-3">Policies are read-only for you.</span>
          <span className="flex-1" />
          <Button write="admin">Change a policy</Button>
        </Card>
      )}
    </div>
  )
}

function runLine(agent: AgentInfo): string {
  const state = RUN_STATE[agent.status] ?? agent.status
  return agent.last_run ? `${state} · last cycle ${formatWhen(agent.last_run)}` : `${state} · no cycle yet`
}

function PolicyRow({ agentId, label, description, agent, loading, canWrite }: {
  agentId: string
  label: string
  description: string
  agent: AgentInfo | undefined
  loading: boolean
  canWrite: boolean
}) {
  const queryClient = useQueryClient()
  const value = agent?.config.policy ?? DEFAULT_POLICY
  const option = POLICIES.find(p => p.value === value)
  const selectId = `policy-${agentId}`

  // The agents list is the one copy: it shows the new value at once, and the old one again if the save fails
  const setPolicy = (policy: string) =>
    queryClient.setQueryData<AgentInfo[]>(['agents'], list =>
      list?.map(a => (a.id === agentId ? { ...a, config: { ...a.config, policy } } : a)))

  const save = useMutation({
    mutationFn: (policy: string) => api.patchAgentConfig(agentId, { policy }),
    onMutate: async policy => {
      await queryClient.cancelQueries({ queryKey: ['agents'] })
      const previous = value
      setPolicy(policy)
      return { previous }
    },
    onSuccess: (_, policy, ctx) => {
      const name = POLICIES.find(p => p.value === policy)?.label ?? policy
      const previous = ctx?.previous
      toastDone(`Saved: ${label} · ${name}`, previous && previous !== policy ? { undo: () => save.mutate(previous) } : {})
    },
    onError: (err, _, ctx) => {
      if (ctx) setPolicy(ctx.previous)
      if (err instanceof AccessError) toastRefused(err.code, err.message)
      else toastFailed(`Couldn’t save the ${label}'s policy`, err instanceof Error ? err.message : undefined)
    },
    onSettled: () => void queryClient.invalidateQueries({ queryKey: ['agents'] }),
  })

  // A value saved by an older screen or the API ("disabled") still shows, as itself
  const options = option ? POLICIES : [...POLICIES, { value, label: value === 'disabled' ? 'Off: not running' : value, what: '' }]

  return (
    <div className="grid items-start gap-x-4 gap-y-2 px-4 py-3.5 sm:grid-cols-[minmax(0,1fr)_240px]">
      <div className="min-w-0">
        <h2 className="text-sm font-semibold text-text">
          <label htmlFor={selectId}>{label}</label>
        </h2>
        <p className="mt-0.5 text-[13px] text-text-2">{description}</p>
        <p className="mt-1 text-xs text-text-3">
          {loading ? '…' : agent ? runLine(agent) : 'Not running on this server'}
        </p>
      </div>
      <div>
        <select
          id={selectId}
          value={value}
          disabled={!canWrite || loading || !agent || save.isPending}
          onChange={e => save.mutate(e.target.value)}
          className={SELECT}
        >
          {options.map(p => <option key={p.value} value={p.value}>{p.label}</option>)}
        </select>
        {option && <p className="mt-1.5 text-xs text-text-3">{option.what}</p>}
      </div>
    </div>
  )
}
