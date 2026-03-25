import { useState } from 'react'
import { useAudit, useAgents } from '../hooks'
import { PageHeader, Spinner, Timeline, EmptyState } from '../components'

export default function AuditLog() {
  const audit = useAudit()
  const agents = useAgents()
  const [agentFilter, setAgentFilter] = useState<string>('all')
  const [statusFilter, setStatusFilter] = useState<string>('all')

  if (audit.isLoading) return <Spinner label="Loading audit log..." />

  const entries = audit.data ?? []

  const filtered = entries.filter(e => {
    if (agentFilter !== 'all' && e.agent_id !== agentFilter) return false
    if (statusFilter !== 'all' && e.status !== statusFilter) return false
    return true
  })

  const uniqueStatuses = [...new Set(entries.map(e => e.status))]

  return (
    <div className="space-y-6">
      <PageHeader
        title="Audit Log"
        subtitle={`${entries.length} total actions recorded`}
        actions={
          <div className="flex items-center gap-2 text-xs text-surface-500">
            <span className="w-2 h-2 rounded-full bg-green-400" />
            Live
          </div>
        }
      />

      {/* Filters */}
      <div className="flex items-center gap-4">
        <div className="flex items-center gap-2">
          <label className="text-xs text-surface-500">Agent:</label>
          <select
            value={agentFilter}
            onChange={e => setAgentFilter(e.target.value)}
            className="bg-[var(--color-card-bg,#ffffff)] border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 focus:outline-none focus:border-primary-600"
          >
            <option value="all">All agents</option>
            {agents.data?.map(a => (
              <option key={a.id} value={a.id}>{a.name}</option>
            ))}
          </select>
        </div>
        <div className="flex items-center gap-2">
          <label className="text-xs text-surface-500">Status:</label>
          <select
            value={statusFilter}
            onChange={e => setStatusFilter(e.target.value)}
            className="bg-[var(--color-card-bg,#ffffff)] border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 focus:outline-none focus:border-primary-600"
          >
            <option value="all">All statuses</option>
            {uniqueStatuses.map(s => (
              <option key={s} value={s}>{s}</option>
            ))}
          </select>
        </div>
        <span className="text-xs text-surface-400">
          Showing {filtered.length} of {entries.length}
        </span>
      </div>

      {/* Stats row */}
      {entries.length > 0 && (
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-4">
          <StatCard label="Total Actions" value={entries.length} />
          <StatCard
            label="Executed"
            value={entries.filter(e => e.status === 'executed').length}
            color="text-green-700"
          />
          <StatCard
            label="Failed"
            value={entries.filter(e => e.status === 'failed').length}
            color="text-red-700"
          />
          <StatCard
            label="Agents Active"
            value={new Set(entries.map(e => e.agent_id)).size}
            color="text-primary-400"
          />
        </div>
      )}

      {/* Timeline */}
      {filtered.length === 0 ? (
        <EmptyState
          icon="agents"
          title="No audit entries"
          description={entries.length > 0 ? 'No entries match the current filters.' : 'Start an agent to begin recording actions.'}
        />
      ) : (
        <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-6">
          <Timeline
            items={filtered.map(entry => ({
              id: entry.id,
              timestamp: entry.timestamp,
              source: entry.agent_id,
              title: entry.action_type,
              description: entry.description,
              variant: entry.status === 'executed' ? 'success' as const
                : entry.status === 'failed' ? 'error' as const
                : entry.status === 'pending' ? 'warning' as const
                : 'info' as const,
            }))}
          />
        </div>
      )}
    </div>
  )
}

function StatCard({ label, value, color }: { label: string; value: number; color?: string }) {
  return (
    <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-4">
      <p className="text-xs text-surface-500 uppercase">{label}</p>
      <p className={`text-2xl font-bold mt-1 ${color ?? 'text-surface-800'}`}>{value}</p>
    </div>
  )
}
