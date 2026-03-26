import { useState, useCallback } from 'react'
import { Search, Download, ChevronLeft, ChevronRight } from 'lucide-react'
import { toast } from 'sonner'
import { useAudit } from '../hooks/useAudit'
import { useAgents } from '../hooks/useAgents'
import { PageHeader } from '../components/PageHeader'
import { Timeline } from '../components/Timeline'
import { EmptyState } from '../components/EmptyState'
import { TablePageSkeleton } from '../components/Spinner'
import type { AuditEntryInfo } from '../api/client'

const ITEMS_PER_PAGE = 30

export function AuditLog() {
  const audit = useAudit()
  const agents = useAgents()
  const [agentFilter, setAgentFilter] = useState<string>('all')
  const [statusFilter, setStatusFilter] = useState<string>('all')
  const [searchQuery, setSearchQuery] = useState('')
  const [page, setPage] = useState(1)

  if (audit.isLoading) return <TablePageSkeleton rows={8} cols={4} />

  const entries = audit.data ?? []

  const filtered = entries.filter((e: AuditEntryInfo) => {
    if (agentFilter !== 'all' && e.agent_id !== agentFilter) return false
    if (statusFilter !== 'all' && e.status !== statusFilter) return false
    if (searchQuery.trim()) {
      const q = searchQuery.toLowerCase()
      const matchesDescription = e.description.toLowerCase().includes(q)
      const matchesAgent = e.agent_id.toLowerCase().includes(q)
      const matchesAction = e.action_type.toLowerCase().includes(q)
      if (!matchesDescription && !matchesAgent && !matchesAction) return false
    }
    return true
  })

  const uniqueStatuses = [...new Set(entries.map((e: AuditEntryInfo) => e.status))]

  const totalPages = Math.max(1, Math.ceil(filtered.length / ITEMS_PER_PAGE))
  const safePage = Math.min(page, totalPages)
  const paginated = filtered.slice(
    (safePage - 1) * ITEMS_PER_PAGE,
    safePage * ITEMS_PER_PAGE,
  )

  // Reset page when filters change
  const handleAgentChange = (val: string) => {
    setAgentFilter(val)
    setPage(1)
  }

  const handleStatusChange = (val: string) => {
    setStatusFilter(val)
    setPage(1)
  }

  const handleSearchChange = (val: string) => {
    setSearchQuery(val)
    setPage(1)
  }

  const handleExportCsv = useCallback(() => {
    if (filtered.length === 0) {
      toast.info('No entries to export')
      return
    }

    const header = ['ID', 'Agent', 'Action Type', 'Description', 'Status', 'Timestamp']
    const rows = filtered.map((e: AuditEntryInfo) => [
      e.id,
      e.agent_id,
      e.action_type,
      `"${e.description.replace(/"/g, '""')}"`,
      e.status,
      e.timestamp,
    ])

    const csv = [header.join(','), ...rows.map((r: string[]) => r.join(','))].join('\n')
    const blob = new Blob([csv], { type: 'text/csv;charset=utf-8;' })
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `audit-log-${new Date().toISOString().slice(0, 10)}.csv`
    document.body.appendChild(link)
    link.click()
    document.body.removeChild(link)
    URL.revokeObjectURL(url)

    toast.success(`Exported ${filtered.length} entries to CSV`)
  }, [filtered])

  return (
    <div className="space-y-6">
      <PageHeader
        title="Audit Log"
        subtitle={`${entries.length} total actions recorded`}
        actions={
          <div className="flex items-center gap-3">
            <button
              onClick={handleExportCsv}
              className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md bg-[var(--color-card-bg,#ffffff)] text-[var(--color-text-secondary)] border border-surface-200 dark:border-surface-700 hover:bg-[var(--color-bg-secondary)] transition-colors"
            >
              <Download className="w-3.5 h-3.5" />
              Export CSV
            </button>
            <div className="flex items-center gap-2 text-xs text-surface-500">
              <span className="w-2 h-2 rounded-full bg-green-400" />
              Live
            </div>
          </div>
        }
      />

      {/* Filters */}
      <div className="flex flex-wrap items-center gap-4">
        {/* Search input */}
        <div className="relative flex-1 min-w-[200px] max-w-xs">
          <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-[var(--color-text-tertiary)]" />
          <input
            type="text"
            value={searchQuery}
            onChange={e => handleSearchChange(e.target.value)}
            placeholder="Search by description, agent, or action..."
            className="w-full pl-8 pr-3 py-1.5 text-sm rounded-md border border-surface-200 dark:border-surface-700 bg-[var(--color-card-bg,#ffffff)] text-[var(--color-text-primary)] placeholder:text-[var(--color-text-tertiary)] focus:outline-none focus:border-primary-600 focus:ring-1 focus:ring-primary-600 transition-colors"
          />
        </div>

        <div className="flex items-center gap-2">
          <label className="text-xs text-[var(--color-text-tertiary)]">Agent:</label>
          <select
            value={agentFilter}
            onChange={e => handleAgentChange(e.target.value)}
            className="bg-[var(--color-card-bg,#ffffff)] border border-surface-200 dark:border-surface-700 rounded-md px-3 py-1.5 text-sm text-[var(--color-text-secondary)] focus:outline-none focus:border-primary-600"
          >
            <option value="all">All agents</option>
            {agents.data?.map(a => (
              <option key={a.id} value={a.id}>{a.name}</option>
            ))}
          </select>
        </div>
        <div className="flex items-center gap-2">
          <label className="text-xs text-[var(--color-text-tertiary)]">Status:</label>
          <select
            value={statusFilter}
            onChange={e => handleStatusChange(e.target.value)}
            className="bg-[var(--color-card-bg,#ffffff)] border border-surface-200 dark:border-surface-700 rounded-md px-3 py-1.5 text-sm text-[var(--color-text-secondary)] focus:outline-none focus:border-primary-600"
          >
            <option value="all">All statuses</option>
            {uniqueStatuses.map(s => (
              <option key={s} value={s}>{s}</option>
            ))}
          </select>
        </div>
        <span className="text-xs text-[var(--color-text-tertiary)]">
          Showing {filtered.length} of {entries.length}
        </span>
      </div>

      {/* Stats row */}
      {entries.length > 0 && (
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-4">
          <StatCard label="Total Actions" value={entries.length} />
          <StatCard
            label="Executed"
            value={entries.filter((e: AuditEntryInfo) => e.status === 'executed').length}
            color="text-green-700 dark:text-green-400"
          />
          <StatCard
            label="Failed"
            value={entries.filter((e: AuditEntryInfo) => e.status === 'failed').length}
            color="text-red-700 dark:text-red-400"
          />
          <StatCard
            label="Agents Active"
            value={new Set(entries.map((e: AuditEntryInfo) => e.agent_id)).size}
            color="text-primary-400"
          />
        </div>
      )}

      {/* Timeline */}
      {filtered.length === 0 ? (
        <EmptyState
          icon="agents"
          title="No audit entries"
          description={
            entries.length > 0
              ? 'No entries match the current filters.'
              : 'Start an agent to begin recording actions.'
          }
        />
      ) : (
        <>
          <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 dark:border-surface-700 shadow-card p-6">
            <Timeline
              items={paginated.map((entry: AuditEntryInfo) => ({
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

          {/* Pagination */}
          {filtered.length > ITEMS_PER_PAGE && (
            <div className="flex items-center justify-between pt-2">
              <span className="text-xs text-[var(--color-text-tertiary)]">
                Showing {(safePage - 1) * ITEMS_PER_PAGE + 1}-{Math.min(safePage * ITEMS_PER_PAGE, filtered.length)} of {filtered.length}
              </span>
              <div className="flex items-center gap-1">
                <button
                  onClick={() => setPage(p => Math.max(1, p - 1))}
                  disabled={safePage <= 1}
                  className="p-1.5 rounded-md text-[var(--color-text-tertiary)] hover:text-[var(--color-text-primary)] hover:bg-[var(--color-bg-secondary)] transition-colors disabled:opacity-30 disabled:cursor-not-allowed"
                  aria-label="Previous page"
                >
                  <ChevronLeft className="w-4 h-4" />
                </button>
                <span className="px-2 text-xs text-[var(--color-text-secondary)]">
                  {safePage} / {totalPages}
                </span>
                <button
                  onClick={() => setPage(p => Math.min(totalPages, p + 1))}
                  disabled={safePage >= totalPages}
                  className="p-1.5 rounded-md text-[var(--color-text-tertiary)] hover:text-[var(--color-text-primary)] hover:bg-[var(--color-bg-secondary)] transition-colors disabled:opacity-30 disabled:cursor-not-allowed"
                  aria-label="Next page"
                >
                  <ChevronRight className="w-4 h-4" />
                </button>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  )
}

function StatCard({ label, value, color }: { label: string; value: number; color?: string }) {
  return (
    <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 dark:border-surface-700 shadow-card p-4">
      <p className="text-xs text-[var(--color-text-tertiary)] uppercase">{label}</p>
      <p className={`text-2xl font-bold mt-1 ${color ?? 'text-[var(--color-text-primary)]'}`}>{value}</p>
    </div>
  )
}
