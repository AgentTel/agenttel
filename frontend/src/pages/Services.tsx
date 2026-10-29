import { useState, useMemo, useEffect, useCallback, type ReactNode } from 'react'
import { useNavigate } from 'react-router-dom'
import { useServices, useServiceDetails } from '../hooks/useServices'
import { useHealthScores } from '../hooks/useMetrics'
import { useSlos } from '../hooks/useSlos'
import { useAgents } from '../hooks/useAgents'
import { PageHeader } from '../components/PageHeader'
import { StatusBadge } from '../components/StatusBadge'
import { EmptyState } from '../components/EmptyState'
import { TablePageSkeleton } from '../components/Spinner'
import { healthColor } from '../lib/design-tokens'
import { exportTableToCsv } from '../lib/export'
import { formatMs } from '../lib/format'
import { useTableKeyboardNav } from '../hooks/useTableKeyboardNav'
import { Search, ChevronUp, ChevronDown, ChevronRight, Download } from 'lucide-react'
import { useQueries } from '@tanstack/react-query'
import { api } from '../api/client'
import type { ServiceDetail, HealthScore } from '../api/client'
import { agentType as agentTypeOf, getAgentMeta } from '../agents/meta'

type SortDir = 'asc' | 'desc'
type SortKey = 'name' | 'tier' | 'health' | 'status' | 'ops' | 'error_rate' | 'p99' | 'slo_compliance'

/** The List/Map switch, from ServicesViews; it sits with the header's actions. */
export function Services({ viewSwitch }: { viewSwitch?: ReactNode } = {}) {
  const navigate = useNavigate()
  const services = useServices({ refetchInterval: 15000 })
  const serviceNames = useMemo(() => (services.data ?? []).map(s => s.name), [services.data])
  const { data: details } = useServiceDetails(serviceNames, { refetchInterval: 30000 })
  const healthScores = useHealthScores()
  const slos = useSlos({ refetchInterval: 30000 })
  const agentsQuery = useAgents()

  // Batch-fetch SLO budgets for compliance calculation
  const sloBudgetResults = useQueries({
    queries: (slos.data ?? []).map(slo => ({
      queryKey: ['slo-budget', slo.id],
      queryFn: () => api.getSlobudget(slo.id),
      refetchInterval: 30_000,
    })),
  })

  // Build per-service SLO compliance map: percentage of SLOs meeting target (burn_rate <= 1)
  const sloComplianceMap = useMemo(() => {
    const m = new Map<string, { total: number; meeting: number }>()
    const sloList = slos.data ?? []
    sloBudgetResults.forEach((result, i) => {
      if (sloList[i]) {
        const svc = sloList[i].service_name
        const entry = m.get(svc) ?? { total: 0, meeting: 0 }
        entry.total += 1
        if (result.data?.budget && result.data.budget.burn_rate <= 1) {
          entry.meeting += 1
        }
        m.set(svc, entry)
      }
    })
    return m
  }, [sloBudgetResults, slos.data])

  // Build per-service active agent coverage map
  const agentCoverageMap = useMemo(() => {
    const m = new Map<string, Set<string>>()
    // Active agents apply platform-wide (they observe all services)
    const runningAgents = (agentsQuery.data ?? []).filter(a => a.status === 'running')
    const activeTypes = new Set<string>()
    for (const agent of runningAgents) {
      const agentType = agentTypeOf(agent.id) ?? null
      if (agentType) activeTypes.add(agentType)
    }
    // Apply active agent types to all discovered services
    for (const svc of (services.data ?? [])) {
      m.set(svc.name, new Set(activeTypes))
    }
    return m
  }, [agentsQuery.data, services.data])

  // Build lookup maps
  const detailMap = useMemo(() => {
    const m = new Map<string, ServiceDetail>()
    for (const d of details) m.set(d.name, d)
    return m
  }, [details])

  const healthMap = useMemo(() => {
    const m = new Map<string, HealthScore>()
    for (const h of (healthScores.data ?? [])) m.set(h.service_name, h)
    return m
  }, [healthScores.data])

  // Filter state
  const [search, setSearch] = useState('')
  const [tierFilter, setTierFilter] = useState('all')
  const [statusFilter, setStatusFilter] = useState('all')

  // Sort state
  const [sortKey, setSortKey] = useState<SortKey>('health')
  const [sortDir, setSortDir] = useState<SortDir>('asc')

  // Expand state
  const [expandedId, setExpandedId] = useState<string | null>(null)

  function toggleSort(key: SortKey) {
    if (sortKey === key) setSortDir(d => d === 'asc' ? 'desc' : 'asc')
    else { setSortKey(key); setSortDir('asc') }
  }

  // Merge service data
  const rows = useMemo(() => {
    return (services.data ?? []).map(svc => {
      const detail = detailMap.get(svc.name)
      const hs = healthMap.get(svc.name)
      const compliance = sloComplianceMap.get(svc.name)
      const sloCompliancePct = compliance && compliance.total > 0
        ? (compliance.meeting / compliance.total) * 100
        : -1
      const agentTypes = agentCoverageMap.get(svc.name)
      return {
        name: svc.name,
        tier: svc.tier,
        health_score: hs?.overall_score ?? -1,
        status: hs?.status ?? detail?.health?.status ?? 'unknown',
        ops_count: detail?.operations?.length ?? 0,
        error_rate: detail?.health?.avg_error_rate ?? 0,
        p99: detail?.health?.max_p99_ms ?? 0,
        operations: detail?.operations ?? [],
        slo_compliance: sloCompliancePct,
        agent_types: agentTypes ? Array.from(agentTypes) : [],
      }
    })
  }, [services.data, detailMap, healthMap, sloComplianceMap, agentCoverageMap])

  // Summary stats
  const stats = useMemo(() => {
    const scores = rows.filter(r => r.health_score >= 0)
    return {
      total: rows.length,
      healthy: scores.filter(r => r.health_score >= 90).length,
      warning: scores.filter(r => r.health_score >= 70 && r.health_score < 90).length,
      degraded: scores.filter(r => r.health_score < 70).length,
    }
  }, [rows])

  // Filter
  const filtered = useMemo(() => {
    return rows.filter(r => {
      if (search && !r.name.toLowerCase().includes(search.toLowerCase())) return false
      if (tierFilter !== 'all' && r.tier !== tierFilter) return false
      if (statusFilter !== 'all' && r.status !== statusFilter) return false
      return true
    })
  }, [rows, search, tierFilter, statusFilter])

  // Sort
  const sorted = useMemo(() => {
    const arr = [...filtered]
    arr.sort((a, b) => {
      let cmp = 0
      switch (sortKey) {
        case 'name': cmp = a.name.localeCompare(b.name); break
        case 'tier': cmp = a.tier.localeCompare(b.tier); break
        case 'health': cmp = a.health_score - b.health_score; break
        case 'status': cmp = a.status.localeCompare(b.status); break
        case 'ops': cmp = a.ops_count - b.ops_count; break
        case 'error_rate': cmp = a.error_rate - b.error_rate; break
        case 'p99': cmp = a.p99 - b.p99; break
        case 'slo_compliance': cmp = a.slo_compliance - b.slo_compliance; break
      }
      return sortDir === 'asc' ? cmp : -cmp
    })
    return arr
  }, [filtered, sortKey, sortDir])

  // Pagination
  const ROWS_PER_PAGE = 30
  const [page, setPage] = useState(0)
  const totalPages = Math.ceil(sorted.length / ROWS_PER_PAGE)
  const paginated = sorted.slice(page * ROWS_PER_PAGE, (page + 1) * ROWS_PER_PAGE)

  // Reset page when filters change
  useEffect(() => { setPage(0) }, [search, tierFilter, statusFilter])

  const handleTableEnter = useCallback(
    (index: number) => {
      const row = paginated[index]
      if (row) {
        if (expandedId === row.name) setExpandedId(null)
        else setExpandedId(row.name)
      }
    },
    [paginated, expandedId],
  )

  const { tableProps: kbTableProps, getRowProps: kbGetRowProps } = useTableKeyboardNav({
    rowCount: paginated.length,
    onEnter: handleTableEnter,
  })

  if (services.isLoading) return <TablePageSkeleton rows={8} cols={7} />

  if (services.isError) {
    return (
      <div className="space-y-6">
        <PageHeader title="Services" subtitle="Auto-discovered from AgentTel telemetry" actions={viewSwitch} />
        <div className="bg-red-50 border border-red-200 rounded-lg p-6 text-center">
          <h3 className="text-lg font-medium text-red-800 mb-2">Failed to load services</h3>
          <p className="text-sm text-red-600 mb-4">
            {services.error instanceof Error ? services.error.message : 'Unknown error'}
          </p>
          <button
            onClick={() => services.refetch()}
            className="px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500"
          >
            Retry
          </button>
        </div>
      </div>
    )
  }

  if (services.data?.length === 0) {
    return (
      <div className="space-y-6">
        <PageHeader title="Services" subtitle="Auto-discovered from AgentTel telemetry" actions={viewSwitch} />
        <EmptyState
          icon="services"
          title="No services discovered yet"
          description="Services appear automatically when AgentTel-enriched telemetry is ingested."
        />
      </div>
    )
  }

  const SortIcon = ({ col }: { col: SortKey }) => {
    if (sortKey !== col) return null
    return sortDir === 'asc'
      ? <ChevronUp className="w-3 h-3 inline ml-0.5" />
      : <ChevronDown className="w-3 h-3 inline ml-0.5" />
  }

  return (
    <div className="space-y-6">
      <PageHeader
        title="Services"
        subtitle="Auto-discovered from AgentTel telemetry"
        actions={
          <div className="flex items-center gap-2">
          {viewSwitch}
          <button
            onClick={() => {
              const rows = paginated.map(s => [
                s.name,
                detailMap.get(s.name)?.tier || 'standard',
                healthMap.get(s.name)?.overall_score?.toFixed(1) || 'N/A',
                healthMap.get(s.name)?.status || 'unknown',
              ])
              exportTableToCsv('services', ['Name', 'Tier', 'Health', 'Status'], rows)
            }}
            className="flex items-center gap-1.5 text-sm text-primary-600 hover:text-primary-800 px-3 py-1.5 border border-[var(--color-border-primary,theme(colors.surface.200))] rounded-lg transition-colors"
          >
            <Download className="w-4 h-4" /> Export
          </button>
          </div>
        }
      />

      {/* Summary Stats */}
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
        <div className="rounded-lg border border-blue-200 border-l-4 border-l-blue-500 p-4">
          <p className="text-2xl font-bold text-surface-800">{stats.total}</p>
          <p className="text-xs text-surface-500">Total Services</p>
        </div>
        <div className="rounded-lg border border-green-200 border-l-4 border-l-green-500 p-4">
          <p className="text-2xl font-bold text-green-700">{stats.healthy}</p>
          <p className="text-xs text-surface-500">Healthy</p>
        </div>
        <div className="rounded-lg border border-amber-200 border-l-4 border-l-amber-500 p-4">
          <p className="text-2xl font-bold text-amber-700">{stats.warning}</p>
          <p className="text-xs text-surface-500">Warning</p>
        </div>
        <div className="rounded-lg border border-red-200 border-l-4 border-l-red-500 p-4">
          <p className="text-2xl font-bold text-red-700">{stats.degraded}</p>
          <p className="text-xs text-surface-500">Degraded</p>
        </div>
      </div>

      {/* Filter Bar */}
      <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-4 flex flex-wrap items-end gap-4">
        <div className="flex flex-col gap-1">
          <label className="text-xs text-surface-500 font-medium">Search</label>
          <div className="relative">
            <Search className="w-4 h-4 absolute left-2.5 top-1/2 -translate-y-1/2 text-surface-400" />
            <input
              type="text"
              value={search}
              onChange={e => setSearch(e.target.value)}
              placeholder="Filter by service name..."
              aria-label="Search services"
              className="bg-surface-50 border border-surface-200 rounded-md pl-8 pr-3 py-1.5 text-sm text-surface-700 min-w-[220px]"
            />
          </div>
        </div>
        <div className="flex flex-col gap-1">
          <label className="text-xs text-surface-500 font-medium">Tier</label>
          <select
            value={tierFilter}
            onChange={e => setTierFilter(e.target.value)}
            className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 min-w-[140px]"
          >
            <option value="all">All tiers</option>
            <option value="critical">Critical</option>
            <option value="standard">Standard</option>
            <option value="background">Background</option>
          </select>
        </div>
        <div className="flex flex-col gap-1">
          <label className="text-xs text-surface-500 font-medium">Status</label>
          <select
            value={statusFilter}
            onChange={e => setStatusFilter(e.target.value)}
            className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 min-w-[140px]"
          >
            <option value="all">All statuses</option>
            <option value="healthy">Healthy</option>
            <option value="warning">Warning</option>
            <option value="degraded">Degraded</option>
            <option value="critical">Critical</option>
          </select>
        </div>
      </div>

      {/* Table */}
      <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card overflow-hidden" {...kbTableProps} ref={kbTableProps.ref as React.RefObject<HTMLDivElement>}>
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="bg-surface-50 border-b border-surface-200">
                <th onClick={() => toggleSort('name')} className="cursor-pointer select-none text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                  Service <SortIcon col="name" />
                </th>
                <th onClick={() => toggleSort('tier')} className="cursor-pointer select-none text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                  Tier <SortIcon col="tier" />
                </th>
                <th onClick={() => toggleSort('health')} className="cursor-pointer select-none text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                  Health <SortIcon col="health" />
                </th>
                <th onClick={() => toggleSort('status')} className="cursor-pointer select-none text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                  Status <SortIcon col="status" />
                </th>
                <th onClick={() => toggleSort('slo_compliance')} className="cursor-pointer select-none text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                  SLO Compliance <SortIcon col="slo_compliance" />
                </th>
                <th className="select-none text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                  Agent Coverage
                </th>
                <th onClick={() => toggleSort('ops')} className="cursor-pointer select-none text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                  Ops <SortIcon col="ops" />
                </th>
                <th onClick={() => toggleSort('error_rate')} className="cursor-pointer select-none text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                  Error Rate <SortIcon col="error_rate" />
                </th>
                <th onClick={() => toggleSort('p99')} className="cursor-pointer select-none text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                  P99 <SortIcon col="p99" />
                </th>
              </tr>
            </thead>
            <tbody>
              {paginated.map((row, idx) => {
                const isExpanded = expandedId === row.name
                return (
                  <ServiceRow
                    key={row.name}
                    row={row}
                    isExpanded={isExpanded}
                    onToggle={() => setExpandedId(isExpanded ? null : row.name)}
                    onNavigate={() => navigate(`/services/${row.name}`)}
                    kbRowProps={kbGetRowProps(idx)}
                  />
                )
              })}
            </tbody>
          </table>
        </div>
      </div>

      {/* Pagination */}
      {totalPages > 1 && (
        <div className="flex items-center justify-between">
          <p className="text-sm text-surface-500">
            Showing {page * ROWS_PER_PAGE + 1}&ndash;{Math.min((page + 1) * ROWS_PER_PAGE, sorted.length)} of {sorted.length} services
          </p>
          <div className="flex items-center gap-2">
            <button
              onClick={() => setPage(p => Math.max(0, p - 1))}
              disabled={page === 0}
              className="px-3 py-1.5 text-sm font-medium rounded-md border border-surface-200 text-surface-700 bg-[var(--color-card-bg,#ffffff)] hover:bg-surface-50 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
            >
              Previous
            </button>
            <span className="text-sm text-surface-500">Page {page + 1} of {totalPages}</span>
            <button
              onClick={() => setPage(p => Math.min(totalPages - 1, p + 1))}
              disabled={page >= totalPages - 1}
              className="px-3 py-1.5 text-sm font-medium rounded-md border border-surface-200 text-surface-700 bg-[var(--color-card-bg,#ffffff)] hover:bg-surface-50 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
            >
              Next
            </button>
          </div>
        </div>
      )}
    </div>
  )
}

function sloComplianceColor(pct: number): string {
  if (pct >= 99) return 'text-green-700'
  if (pct >= 95) return 'text-amber-700'
  return 'text-red-700'
}

function ServiceRow({ row, isExpanded, onToggle, onNavigate, kbRowProps }: {
  row: {
    name: string
    tier: string
    health_score: number
    status: string
    ops_count: number
    error_rate: number
    p99: number
    operations: { name: string; latency_p50_ms: number; latency_p99_ms: number; error_rate: number; throughput_rpm: number }[]
    slo_compliance: number
    agent_types: string[]
  }
  isExpanded: boolean
  onToggle: () => void
  onNavigate: () => void
  kbRowProps?: { id: string; 'aria-selected': boolean; className: string }
}) {
  const score = row.health_score >= 0 ? row.health_score : null
  const COL_SPAN = 9

  return (
    <>
      <tr
        {...kbRowProps}
        onClick={onToggle}
        className={`border-b border-surface-100 last:border-b-0 hover:bg-surface-50 cursor-pointer transition-colors ${kbRowProps?.className ?? ''}`}
      >
        <td className="px-4 py-3">
          <div className="flex items-center gap-2">
            <ChevronRight className={`w-3.5 h-3.5 text-surface-400 transition-transform ${isExpanded ? 'rotate-90' : ''}`} />
            <span
              className="font-medium text-primary-700 hover:text-primary-900 hover:underline cursor-pointer"
              onClick={(e) => { e.stopPropagation(); onNavigate() }}
            >
              {row.name}
            </span>
          </div>
        </td>
        <td className="px-4 py-3">
          <StatusBadge
            variant={row.tier === 'critical' ? 'critical' : row.tier === 'standard' ? 'standard' : 'background'}
            label={row.tier}
          />
        </td>
        <td className="px-4 py-3 text-right">
          {score !== null ? (
            <span className="font-bold" style={{ color: healthColor(score) }}>
              {score.toFixed(0)}
            </span>
          ) : (
            <span className="text-surface-400">&mdash;</span>
          )}
        </td>
        <td className="px-4 py-3">
          <StatusBadge variant={row.status} dot />
        </td>
        {/* SLO Compliance */}
        <td className="px-4 py-3 text-right">
          {row.slo_compliance >= 0 ? (
            <span className={`font-semibold tabular-nums ${sloComplianceColor(row.slo_compliance)}`}>
              {row.slo_compliance.toFixed(0)}%
            </span>
          ) : (
            <span className="text-surface-400">&mdash;</span>
          )}
        </td>
        {/* Agent Coverage */}
        <td className="px-4 py-3">
          {row.agent_types.length > 0 ? (
            <div className="flex flex-wrap gap-1">
              {row.agent_types.map(agentType => {
                const meta = getAgentMeta(agentType)
                const info = meta?.badgeClass ? { abbr: meta.abbr, color: meta.badgeClass } : undefined
                if (!info) return null
                return (
                  <span
                    key={agentType}
                    className={`inline-flex items-center px-1.5 py-0.5 rounded text-[10px] font-medium ${info.color}`}
                    title={`${info.abbr} Agent active`}
                  >
                    {info.abbr}
                  </span>
                )
              })}
            </div>
          ) : (
            <span className="text-surface-400 text-xs">&mdash;</span>
          )}
        </td>
        <td className="px-4 py-3 text-right text-surface-700">{row.ops_count}</td>
        <td className="px-4 py-3 text-right">
          <span className={row.error_rate > 0.01 ? 'text-red-700 font-medium' : 'text-surface-700'}>
            {(row.error_rate * 100).toFixed(2)}%
          </span>
        </td>
        <td className="px-4 py-3 text-right font-mono text-xs text-surface-700">
          {row.p99 > 0 ? formatMs(row.p99) : '--'}
        </td>
      </tr>
      {isExpanded && row.operations.length > 0 && (
        <tr>
          <td colSpan={COL_SPAN} className="px-0 py-0">
            <div className="bg-surface-50 px-8 py-3 border-b border-surface-200">
              <table className="w-full text-xs">
                <thead>
                  <tr className="text-surface-500">
                    <th className="text-left py-1.5 font-medium">Operation</th>
                    <th className="text-right py-1.5 font-medium">P50</th>
                    <th className="text-right py-1.5 font-medium">P99</th>
                    <th className="text-right py-1.5 font-medium">Error Rate</th>
                    <th className="text-right py-1.5 font-medium">RPM</th>
                  </tr>
                </thead>
                <tbody>
                  {row.operations.map(op => (
                    <tr key={op.name} className="border-t border-surface-200">
                      <td className="py-1.5 text-surface-700">{op.name}</td>
                      <td className="py-1.5 text-right font-mono text-surface-600">{op.latency_p50_ms > 0 ? formatMs(op.latency_p50_ms) : '--'}</td>
                      <td className="py-1.5 text-right font-mono text-surface-600">{op.latency_p99_ms > 0 ? formatMs(op.latency_p99_ms) : '--'}</td>
                      <td className={`py-1.5 text-right ${op.error_rate > 0.01 ? 'text-red-700' : 'text-surface-600'}`}>
                        {(op.error_rate * 100).toFixed(2)}%
                      </td>
                      <td className="py-1.5 text-right text-surface-600">{op.throughput_rpm.toFixed(0)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </td>
        </tr>
      )}
    </>
  )
}
