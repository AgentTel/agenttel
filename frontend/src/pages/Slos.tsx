import { useState, useMemo, useEffect } from 'react'
import { useNavigate } from 'react-router-dom'
import { useQueryClient, useQueries } from '@tanstack/react-query'
import { useSlos, useSloProposals, useServices, useService } from '../hooks'
import { useAcceptProposal, useRejectProposal, useAcceptAllProposals } from '../hooks'
import { PageHeader, StatusBadge, EmptyState, Spinner, BudgetBar, SmallSpinner, Modal } from '../components'
import { burnRateColor } from '../lib/design-tokens'
import { toast } from 'sonner'
import { api } from '../api/client'
import AgentMarkdown from '../components/AgentMarkdown'
import { Search, ChevronUp, ChevronDown, ChevronRight, Check, X, Info } from 'lucide-react'
import type { SloProposalInfo } from '../api/client'

type SortDir = 'asc' | 'desc'
type SloSortKey = 'name' | 'service' | 'type' | 'target' | 'budget' | 'burn_rate' | 'window'
type TabKey = 'active' | 'proposals'

export default function Slos() {
  const navigate = useNavigate()
  const slos = useSlos({ refetchInterval: 30000 })
  const proposals = useSloProposals({ refetchInterval: 30000 })
  const services = useServices()
  const [showCreateForm, setShowCreateForm] = useState(false)
  const [activeTab, setActiveTab] = useState<TabKey>('active')

  // Batch budget fetching
  const sloBudgetResults = useQueries({
    queries: (slos.data ?? []).map(slo => ({
      queryKey: ['slo-budget', slo.id],
      queryFn: () => api.getSlobudget(slo.id),
      refetchInterval: 30_000,
    })),
  })

  const budgetMap = useMemo(() => {
    const m = new Map<string, { budget_remaining: number; burn_rate: number }>()
    const sloList = slos.data ?? []
    sloBudgetResults.forEach((result, i) => {
      if (result.data?.budget && sloList[i]) {
        m.set(sloList[i].id, result.data.budget)
      }
    })
    return m
  }, [sloBudgetResults, slos.data])

  // Filter state
  const [search, setSearch] = useState('')
  const [serviceFilter, setServiceFilter] = useState('all')
  const [typeFilter, setTypeFilter] = useState('all')

  // Sort state
  const [sortKey, setSortKey] = useState<SloSortKey>('burn_rate')
  const [sortDir, setSortDir] = useState<SortDir>('desc')

  function toggleSort(key: SloSortKey) {
    if (sortKey === key) setSortDir(d => d === 'asc' ? 'desc' : 'asc')
    else { setSortKey(key); setSortDir('desc') }
  }

  // Pagination
  const ROWS_PER_PAGE = 20
  const [page, setPage] = useState(0)

  // Summary stats
  const pendingProposals = useMemo(() => (proposals.data ?? []).filter(p => p.status === 'pending'), [proposals.data])
  const stats = useMemo(() => {
    const all = slos.data ?? []
    let burning = 0
    let healthy = 0
    for (const slo of all) {
      const b = budgetMap.get(slo.id)
      if (b) {
        if (b.burn_rate > 1) burning++
        else healthy++
      }
    }
    return {
      total: all.length,
      burning,
      healthy,
      proposals: pendingProposals.length,
    }
  }, [slos.data, budgetMap, pendingProposals])

  // Service names for filter dropdown
  const serviceNames = useMemo(
    () => (services.data ?? []).map(s => s.name).sort(),
    [services.data],
  )

  // Filter + sort SLOs
  const filtered = useMemo(() => {
    return (slos.data ?? []).filter(slo => {
      if (search) {
        const q = search.toLowerCase()
        if (!slo.name.toLowerCase().includes(q) && !slo.service_name.toLowerCase().includes(q)) return false
      }
      if (serviceFilter !== 'all' && slo.service_name !== serviceFilter) return false
      if (typeFilter !== 'all' && slo.slo_type !== typeFilter) return false
      return true
    })
  }, [slos.data, search, serviceFilter, typeFilter])

  const sorted = useMemo(() => {
    const arr = [...filtered]
    arr.sort((a, b) => {
      const ba = budgetMap.get(a.id)
      const bb = budgetMap.get(b.id)
      let cmp = 0
      switch (sortKey) {
        case 'name': cmp = a.name.localeCompare(b.name); break
        case 'service': cmp = a.service_name.localeCompare(b.service_name); break
        case 'type': cmp = a.slo_type.localeCompare(b.slo_type); break
        case 'target': cmp = a.target - b.target; break
        case 'budget': cmp = (ba?.budget_remaining ?? -1) - (bb?.budget_remaining ?? -1); break
        case 'burn_rate': cmp = (ba?.burn_rate ?? -1) - (bb?.burn_rate ?? -1); break
        case 'window': cmp = a.window_days - b.window_days; break
      }
      return sortDir === 'asc' ? cmp : -cmp
    })
    return arr
  }, [filtered, sortKey, sortDir, budgetMap])

  const totalPages = Math.ceil(sorted.length / ROWS_PER_PAGE)
  const paginated = sorted.slice(page * ROWS_PER_PAGE, (page + 1) * ROWS_PER_PAGE)

  // Reset page when filters change
  useEffect(() => { setPage(0) }, [search, serviceFilter, typeFilter])

  // Tab counts
  const tabs: { key: TabKey; label: string; count: number; badgeColor?: string }[] = [
    { key: 'active', label: 'Active SLOs', count: (slos.data ?? []).length },
    { key: 'proposals', label: 'Proposals', count: pendingProposals.length, badgeColor: pendingProposals.length > 0 ? 'bg-amber-100 text-amber-700' : undefined },
  ]

  if (slos.isLoading) return <Spinner label="Loading SLOs..." />

  if (slos.isError) return (
    <div className="space-y-6">
      <PageHeader title="SLO Dashboard" subtitle="Service Level Objectives managed by agents" />
      <div className="bg-red-50 border border-red-200 rounded-lg p-6 text-center">
        <h3 className="text-lg font-medium text-red-800 mb-2">Failed to load SLOs</h3>
        <p className="text-sm text-red-600 mb-4">
          {slos.error instanceof Error ? slos.error.message : 'Unknown error'}
        </p>
        <button
          onClick={() => slos.refetch()}
          className="px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500"
        >
          Retry
        </button>
      </div>
    </div>
  )

  const SortIcon = ({ col }: { col: SloSortKey }) => {
    if (sortKey !== col) return null
    return sortDir === 'asc'
      ? <ChevronUp className="w-3 h-3 inline ml-0.5" />
      : <ChevronDown className="w-3 h-3 inline ml-0.5" />
  }

  return (
    <div className="space-y-6">
      <PageHeader
        title="SLO Dashboard"
        subtitle="Service Level Objectives managed by agents"
        actions={
          <button
            onClick={() => setShowCreateForm(true)}
            className="px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500 transition-colors"
          >
            Create SLO
          </button>
        }
      />

      {/* Create SLO Modal */}
      <Modal
        open={showCreateForm}
        onClose={() => setShowCreateForm(false)}
        title="Create SLO"
        description="Define a new Service Level Objective"
        width="2xl"
      >
        <CreateSloForm onClose={() => setShowCreateForm(false)} />
      </Modal>

      {/* Summary Stats */}
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
        <div className="rounded-lg border border-blue-200 border-l-4 border-l-blue-500 p-4">
          <p className="text-2xl font-bold text-surface-800">{stats.total}</p>
          <p className="text-xs text-surface-500">Total SLOs</p>
        </div>
        <div className="rounded-lg border border-red-200 border-l-4 border-l-red-500 p-4">
          <p className="text-2xl font-bold text-red-700">{stats.burning}</p>
          <p className="text-xs text-surface-500">Burning (&gt;1x)</p>
        </div>
        <div className="rounded-lg border border-green-200 border-l-4 border-l-green-500 p-4">
          <p className="text-2xl font-bold text-green-700">{stats.healthy}</p>
          <p className="text-xs text-surface-500">Healthy</p>
        </div>
        <div className="rounded-lg border border-amber-200 border-l-4 border-l-amber-500 p-4">
          <p className="text-2xl font-bold text-amber-700">{stats.proposals}</p>
          <p className="text-xs text-surface-500">Proposals</p>
        </div>
      </div>

      {/* Tab Bar */}
      <div className="border-b border-surface-200">
        <div className="flex gap-0" role="tablist">
          {tabs.map(tab => (
            <button
              key={tab.key}
              role="tab"
              aria-selected={activeTab === tab.key}
              onClick={() => setActiveTab(tab.key)}
              className={`px-4 py-2.5 text-sm font-medium border-b-2 transition-colors ${
                activeTab === tab.key
                  ? 'border-primary-600 text-primary-700'
                  : 'border-transparent text-surface-500 hover:text-surface-700 hover:border-surface-300'
              }`}
            >
              {tab.label}
              {tab.count > 0 && (
                <span className={`ml-1.5 text-[10px] px-1.5 py-0.5 rounded-full ${
                  tab.badgeColor
                    ? tab.badgeColor
                    : activeTab === tab.key
                      ? 'bg-primary-100 text-primary-700'
                      : 'bg-surface-100 text-surface-500'
                }`}>
                  {tab.count}
                </span>
              )}
            </button>
          ))}
        </div>
      </div>

      {activeTab === 'active' && (
        <>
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
                  placeholder="SLO or service name..."
                  className="bg-surface-50 border border-surface-200 rounded-md pl-8 pr-3 py-1.5 text-sm text-surface-700 min-w-[220px]"
                />
              </div>
            </div>
            <div className="flex flex-col gap-1">
              <label className="text-xs text-surface-500 font-medium">Service</label>
              <select
                value={serviceFilter}
                onChange={e => setServiceFilter(e.target.value)}
                className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 min-w-[180px]"
              >
                <option value="all">All services</option>
                {serviceNames.map(name => (
                  <option key={name} value={name}>{name}</option>
                ))}
              </select>
            </div>
            <div className="flex flex-col gap-1">
              <label className="text-xs text-surface-500 font-medium">Type</label>
              <select
                value={typeFilter}
                onChange={e => setTypeFilter(e.target.value)}
                className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 min-w-[140px]"
              >
                <option value="all">All types</option>
                <option value="availability">Availability</option>
                <option value="latency">Latency</option>
              </select>
            </div>
          </div>

          {(slos.data ?? []).length === 0 ? (
            <EmptyState
              icon="slos"
              title="No SLOs defined yet"
              description="Start the SLO Agent to automatically discover and propose SLOs, or create one manually."
            />
          ) : (
            <>
              {/* Table */}
              <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card overflow-hidden">
                <div className="overflow-x-auto">
                  <table className="w-full text-sm">
                    <thead>
                      <tr className="bg-surface-50 border-b border-surface-200">
                        <th onClick={() => toggleSort('name')} className="cursor-pointer select-none text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                          SLO Name <SortIcon col="name" />
                        </th>
                        <th onClick={() => toggleSort('service')} className="cursor-pointer select-none text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                          Service <SortIcon col="service" />
                        </th>
                        <th onClick={() => toggleSort('type')} className="cursor-pointer select-none text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                          Type <SortIcon col="type" />
                        </th>
                        <th onClick={() => toggleSort('target')} className="cursor-pointer select-none text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                          Target <SortIcon col="target" />
                        </th>
                        <th onClick={() => toggleSort('budget')} className="cursor-pointer select-none text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                          Budget <SortIcon col="budget" />
                        </th>
                        <th onClick={() => toggleSort('burn_rate')} className="cursor-pointer select-none text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                          Burn Rate <SortIcon col="burn_rate" />
                        </th>
                        <th onClick={() => toggleSort('window')} className="cursor-pointer select-none text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">
                          Window <SortIcon col="window" />
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      {paginated.map(slo => {
                        const budget = budgetMap.get(slo.id)
                        return (
                          <tr key={slo.id} onClick={() => navigate(`/slos/${slo.id}`)} className="border-b border-surface-100 last:border-b-0 hover:bg-surface-50 cursor-pointer transition-colors">
                            <td className="px-4 py-3">
                              <div>
                                <span className="font-medium text-surface-800">{slo.name}</span>
                                {slo.operation_name && (
                                  <p className="text-xs text-surface-500">{slo.operation_name}</p>
                                )}
                              </div>
                            </td>
                            <td className="px-4 py-3 text-surface-700">{slo.service_name}</td>
                            <td className="px-4 py-3">
                              <StatusBadge
                                variant={slo.slo_type === 'availability' ? 'availability' : 'latency'}
                                label={slo.slo_type}
                              />
                            </td>
                            <td className="px-4 py-3 text-right text-surface-800 font-medium">
                              {slo.slo_type === 'availability'
                                ? `${(slo.target * 100).toFixed(2)}%`
                                : `${slo.target}ms`}
                            </td>
                            <td className="px-4 py-3">
                              {budget ? (
                                <div className="flex items-center gap-2 min-w-[160px]">
                                  <span className="text-xs font-medium text-surface-700 w-10 shrink-0">
                                    {(budget.budget_remaining * 100).toFixed(1)}%
                                  </span>
                                  <div className="w-[120px]">
                                    <BudgetBar remaining={budget.budget_remaining} burnRate={budget.burn_rate} showLabel={false} />
                                  </div>
                                </div>
                              ) : (
                                <span className="text-xs text-surface-400">&mdash;</span>
                              )}
                            </td>
                            <td className="px-4 py-3 text-right">
                              {budget ? (
                                <span className="font-bold" style={{ color: burnRateColor(budget.burn_rate) }}>
                                  {budget.burn_rate.toFixed(2)}x
                                </span>
                              ) : (
                                <span className="text-surface-400">&mdash;</span>
                              )}
                            </td>
                            <td className="px-4 py-3 text-right text-surface-700">{slo.window_days}d</td>
                          </tr>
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
                    Showing {page * ROWS_PER_PAGE + 1}&ndash;{Math.min((page + 1) * ROWS_PER_PAGE, sorted.length)} of {sorted.length} SLOs
                  </p>
                  <div className="flex items-center gap-2">
                    <button
                      onClick={() => setPage(p => Math.max(0, p - 1))}
                      disabled={page === 0}
                      className="px-3 py-1.5 text-sm font-medium rounded-md border border-surface-200 text-surface-700 bg-white hover:bg-surface-50 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
                    >
                      Previous
                    </button>
                    <span className="text-sm text-surface-500">Page {page + 1} of {totalPages}</span>
                    <button
                      onClick={() => setPage(p => Math.min(totalPages - 1, p + 1))}
                      disabled={page >= totalPages - 1}
                      className="px-3 py-1.5 text-sm font-medium rounded-md border border-surface-200 text-surface-700 bg-white hover:bg-surface-50 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
                    >
                      Next
                    </button>
                  </div>
                </div>
              )}
            </>
          )}
        </>
      )}

      {activeTab === 'proposals' && (
        <ProposalsTab proposals={proposals.data ?? []} serviceNames={serviceNames} />
      )}
    </div>
  )
}

/* ---------- Proposals Tab with Filters ---------- */

function ProposalsTab({ proposals, serviceNames }: { proposals: SloProposalInfo[]; serviceNames: string[] }) {
  const acceptProposal = useAcceptProposal()
  const rejectProposal = useRejectProposal()
  const acceptAll = useAcceptAllProposals()
  const [expandedId, setExpandedId] = useState<string | null>(null)

  // Filters
  const [search, setSearch] = useState('')
  const [statusFilter, setStatusFilter] = useState('all')
  const [serviceFilter, setServiceFilter] = useState('all')
  const [typeFilter, setTypeFilter] = useState('all')

  // Pagination
  const ROWS_PER_PAGE = 20
  const [page, setPage] = useState(0)

  const filtered = useMemo(() => {
    return proposals.filter(p => {
      if (search) {
        const q = search.toLowerCase()
        if (!p.service_name.toLowerCase().includes(q) && !p.operation_name.toLowerCase().includes(q)) return false
      }
      if (statusFilter !== 'all' && p.status !== statusFilter) return false
      if (serviceFilter !== 'all' && p.service_name !== serviceFilter) return false
      if (typeFilter !== 'all' && p.slo_type !== typeFilter) return false
      return true
    })
  }, [proposals, search, statusFilter, serviceFilter, typeFilter])

  // Reset page when filters change
  useEffect(() => { setPage(0) }, [search, statusFilter, serviceFilter, typeFilter])

  const totalPages = Math.ceil(filtered.length / ROWS_PER_PAGE)
  const paginated = filtered.slice(page * ROWS_PER_PAGE, (page + 1) * ROWS_PER_PAGE)
  const allPending = proposals.filter(p => p.status === 'pending')

  if (proposals.length === 0) {
    return (
      <EmptyState
        icon="slos"
        title="No proposals yet"
        description="The SLO Agent will propose SLOs when it discovers uncovered services and operations."
      />
    )
  }

  return (
    <div className="space-y-4">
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
              placeholder="Service or operation..."
              className="bg-surface-50 border border-surface-200 rounded-md pl-8 pr-3 py-1.5 text-sm text-surface-700 min-w-[220px]"
            />
          </div>
        </div>
        <div className="flex flex-col gap-1">
          <label className="text-xs text-surface-500 font-medium">Status</label>
          <select
            value={statusFilter}
            onChange={e => setStatusFilter(e.target.value)}
            className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 min-w-[140px]"
          >
            <option value="all">All statuses</option>
            <option value="pending">Pending</option>
            <option value="approved">Approved</option>
            <option value="rejected">Rejected</option>
          </select>
        </div>
        <div className="flex flex-col gap-1">
          <label className="text-xs text-surface-500 font-medium">Service</label>
          <select
            value={serviceFilter}
            onChange={e => setServiceFilter(e.target.value)}
            className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 min-w-[180px]"
          >
            <option value="all">All services</option>
            {serviceNames.map(name => (
              <option key={name} value={name}>{name}</option>
            ))}
          </select>
        </div>
        <div className="flex flex-col gap-1">
          <label className="text-xs text-surface-500 font-medium">Type</label>
          <select
            value={typeFilter}
            onChange={e => setTypeFilter(e.target.value)}
            className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 min-w-[140px]"
          >
            <option value="all">All types</option>
            <option value="availability">Availability</option>
            <option value="latency">Latency</option>
          </select>
        </div>

        {/* Accept All — right-aligned */}
        {allPending.length > 1 && (
          <div className="ml-auto">
            <button
              onClick={() => {
                acceptAll.mutate(undefined, {
                  onSuccess: (data) => toast.success(`Accepted ${data.created} proposals`),
                  onError: (err) => toast.error(`Failed: ${err instanceof Error ? err.message : 'Unknown error'}`),
                })
              }}
              disabled={acceptAll.isPending}
              className="px-4 py-1.5 text-sm font-medium rounded-md bg-green-600 text-white hover:bg-green-500 disabled:opacity-40 transition-colors flex items-center gap-2"
            >
              {acceptAll.isPending && <SmallSpinner className="text-white" />}
              Accept All ({allPending.length})
            </button>
          </div>
        )}
      </div>

      {/* Proposals Table */}
      <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card overflow-hidden">
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="bg-surface-50 border-b border-surface-200">
                <th className="text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Service / Operation</th>
                <th className="text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Type</th>
                <th className="text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Target</th>
                <th className="text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Status</th>
                <th className="text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Actions</th>
              </tr>
            </thead>
            <tbody>
              {paginated.map(p => {
                const isExpanded = expandedId === p.id
                return (
                  <ProposalRow
                    key={p.id}
                    proposal={p}
                    isExpanded={isExpanded}
                    onToggle={() => setExpandedId(isExpanded ? null : p.id)}
                    onAccept={() => {
                      acceptProposal.mutate(p.id, {
                        onSuccess: () => toast.success(`Accepted: ${p.service_name}/${p.operation_name}`),
                        onError: (err) => toast.error(`Failed: ${err instanceof Error ? err.message : 'Unknown error'}`),
                      })
                    }}
                    onReject={() => {
                      rejectProposal.mutate({ proposalId: p.id }, {
                        onSuccess: () => toast.success(`Rejected: ${p.service_name}/${p.operation_name}`),
                        onError: (err) => toast.error(`Failed: ${err instanceof Error ? err.message : 'Unknown error'}`),
                      })
                    }}
                  />
                )
              })}
              {filtered.length === 0 && (
                <tr>
                  <td colSpan={5} className="px-4 py-8 text-center text-sm text-surface-500">
                    No proposals match the current filters.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* Pagination */}
      {totalPages > 1 && (
        <div className="flex items-center justify-between">
          <p className="text-sm text-surface-500">
            Showing {page * ROWS_PER_PAGE + 1}&ndash;{Math.min((page + 1) * ROWS_PER_PAGE, filtered.length)} of {filtered.length} proposals
          </p>
          <div className="flex items-center gap-2">
            <button
              onClick={() => setPage(p => Math.max(0, p - 1))}
              disabled={page === 0}
              className="px-3 py-1.5 text-sm font-medium rounded-md border border-surface-200 text-surface-700 bg-white hover:bg-surface-50 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
            >
              Previous
            </button>
            <span className="text-sm text-surface-500">Page {page + 1} of {totalPages}</span>
            <button
              onClick={() => setPage(p => Math.min(totalPages - 1, p + 1))}
              disabled={page >= totalPages - 1}
              className="px-3 py-1.5 text-sm font-medium rounded-md border border-surface-200 text-surface-700 bg-white hover:bg-surface-50 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
            >
              Next
            </button>
          </div>
        </div>
      )}
    </div>
  )
}

function ProposalRow({ proposal, isExpanded, onToggle, onAccept, onReject }: {
  proposal: SloProposalInfo
  isExpanded: boolean
  onToggle: () => void
  onAccept: () => void
  onReject: () => void
}) {
  const isPending = proposal.status === 'pending'

  return (
    <>
      <tr
        onClick={isPending ? onToggle : undefined}
        className={`border-b border-surface-100 last:border-b-0 hover:bg-surface-50 transition-colors ${isPending ? 'cursor-pointer' : ''}`}
      >
        <td className="px-4 py-3">
          <div className="flex items-center gap-2">
            {isPending && (
              <ChevronRight className={`w-3.5 h-3.5 text-surface-400 transition-transform ${isExpanded ? 'rotate-90' : ''}`} />
            )}
            <div>
              <span className="font-medium text-surface-800">{proposal.service_name}</span>
              <p className="text-xs text-surface-500">{proposal.operation_name}</p>
            </div>
          </div>
        </td>
        <td className="px-4 py-3">
          <StatusBadge
            variant={proposal.slo_type === 'availability' ? 'availability' : 'latency'}
            label={proposal.slo_type}
          />
        </td>
        <td className="px-4 py-3 text-right text-surface-800 font-medium">
          {proposal.slo_type === 'availability'
            ? `${(proposal.proposed_target * 100).toFixed(2)}%`
            : `${proposal.proposed_target}ms`}
        </td>
        <td className="px-4 py-3">
          <StatusBadge variant={proposal.status as 'pending' | 'approved' | 'rejected'} />
        </td>
        <td className="px-4 py-3 text-right">
          {isPending && (
            <div className="flex items-center justify-end gap-2">
              <button
                onClick={(e) => { e.stopPropagation(); onAccept() }}
                className="inline-flex items-center gap-1 px-2.5 py-1 text-xs font-medium rounded-md bg-green-50 text-green-700 border border-green-200 hover:bg-green-100 transition-colors"
              >
                <Check className="w-3 h-3" /> Accept
              </button>
              <button
                onClick={(e) => { e.stopPropagation(); onReject() }}
                className="inline-flex items-center gap-1 px-2.5 py-1 text-xs font-medium rounded-md bg-red-50 text-red-700 border border-red-200 hover:bg-red-100 transition-colors"
              >
                <X className="w-3 h-3" /> Reject
              </button>
            </div>
          )}
        </td>
      </tr>
      {isExpanded && isPending && (
        <tr>
          <td colSpan={5} className="px-0 py-0">
            <div className="bg-surface-50 px-8 py-4 border-b border-surface-200">
              <p className="text-xs text-surface-500 uppercase font-medium mb-2">Agent Reasoning</p>
              <AgentMarkdown>{proposal.reasoning}</AgentMarkdown>
              <div className="flex gap-4 mt-3 text-xs text-surface-500">
                <span>Baseline: {proposal.slo_type === 'availability'
                  ? `${(proposal.observed_baseline * 100).toFixed(2)}%`
                  : `${proposal.observed_baseline.toFixed(0)}ms`}
                </span>
                <span>Headroom: {proposal.headroom_pct.toFixed(1)}%</span>
                <span>Agent: {proposal.agent_id}</span>
              </div>
            </div>
          </td>
        </tr>
      )}
    </>
  )
}

/* ---------- Create SLO Form — Datadog-style stepped wizard ---------- */

const NINES_TABLE = [
  { label: '99%', value: 99, target: 0.99, downtime: '7h 18m / month' },
  { label: '99.9%', value: 99.9, target: 0.999, downtime: '43m 50s / month' },
  { label: '99.95%', value: 99.95, target: 0.9995, downtime: '21m 55s / month' },
  { label: '99.99%', value: 99.99, target: 0.9999, downtime: '4m 23s / month' },
  { label: '99.999%', value: 99.999, target: 0.99999, downtime: '26s / month' },
] as const

const LATENCY_PRESETS = [
  { label: '100ms', value: 100 },
  { label: '200ms', value: 200 },
  { label: '500ms', value: 500 },
  { label: '1s', value: 1000 },
  { label: '2s', value: 2000 },
] as const

const WINDOW_OPTIONS = [
  { label: '7 days', value: 7 },
  { label: '30 days', value: 30 },
  { label: '90 days', value: 90 },
] as const

function CreateSloForm({ onClose }: { onClose: () => void }) {
  const queryClient = useQueryClient()
  const servicesQuery = useServices()
  const [saving, setSaving] = useState(false)

  // Step 1: SLI definition
  const [serviceName, setServiceName] = useState('')
  const [operationName, setOperationName] = useState('')
  const [sloType, setSloType] = useState<'availability' | 'latency'>('availability')

  // Fetch operations for selected service
  const serviceDetail = useService(serviceName)
  const operations = useMemo(
    () => (serviceDetail.data?.operations ?? []).map(op => op.name).sort(),
    [serviceDetail.data],
  )

  // Step 2: Target
  const [target, setTarget] = useState<string>('99.9')
  const [windowDays, setWindowDays] = useState<number>(30)

  // Step 3: Name
  const [name, setName] = useState('')

  const autoName = name || (serviceName ? `${serviceName}-${sloType}${operationName ? `-${operationName}` : ''}` : '')

  // Nines downtime reference for current target
  const currentNines = useMemo(() => {
    if (sloType !== 'availability') return null
    const val = parseFloat(target)
    if (isNaN(val)) return null
    return NINES_TABLE.find(n => n.value === val) ?? null
  }, [sloType, target])

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!serviceName) {
      toast.error('Service name is required')
      return
    }

    const targetValue = parseFloat(target)
    if (isNaN(targetValue)) {
      toast.error('Target must be a valid number')
      return
    }

    const normalizedTarget = sloType === 'availability' ? targetValue / 100 : targetValue

    setSaving(true)
    try {
      const sloId = crypto.randomUUID?.() ?? `slo-${Date.now()}`
      await api.createSlo({
        id: sloId,
        name: autoName,
        service_name: serviceName,
        operation_name: operationName || serviceName,
        slo_type: sloType,
        target: normalizedTarget,
        window_days: windowDays,
      })
      toast.success(`SLO "${autoName}" created successfully`)
      queryClient.invalidateQueries({ queryKey: ['slos'] })
      onClose()
    } catch (err) {
      toast.error(`Failed to create SLO: ${err instanceof Error ? err.message : 'Unknown error'}`)
    } finally {
      setSaving(false)
    }
  }

  const inputCls = 'w-full bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 focus:outline-none focus:border-primary-600'
  const labelCls = 'text-sm font-medium text-surface-700 block mb-1'
  const hintCls = 'text-xs text-surface-500 mt-1'
  const stepCls = 'rounded-lg border border-surface-200 p-4'
  const stepNumCls = 'inline-flex items-center justify-center w-5 h-5 rounded-full bg-primary-600 text-white text-xs font-bold mr-2'
  const stepTitleCls = 'text-sm font-semibold text-surface-800'

  return (
    <form onSubmit={handleSubmit} className="space-y-5">
      {/* Step 1: Define the SLI */}
      <div className={stepCls}>
        <div className="flex items-center mb-3">
          <span className={stepNumCls}>1</span>
          <span className={stepTitleCls}>Define the SLI</span>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <div>
            <label className={labelCls}>Service</label>
            {servicesQuery.data && servicesQuery.data.length > 0 ? (
              <select
                value={serviceName}
                onChange={e => { setServiceName(e.target.value); setOperationName('') }}
                className={inputCls}
                required
              >
                <option value="">Select a service...</option>
                {servicesQuery.data.map(s => (
                  <option key={s.name} value={s.name}>{s.name}</option>
                ))}
              </select>
            ) : (
              <input
                type="text"
                value={serviceName}
                onChange={e => setServiceName(e.target.value)}
                placeholder="e.g. payment-service"
                className={inputCls + ' placeholder-surface-400'}
                required
              />
            )}
          </div>
          <div>
            <label className={labelCls}>Operation</label>
            {operations.length > 0 ? (
              <select
                value={operationName}
                onChange={e => setOperationName(e.target.value)}
                className={inputCls}
              >
                <option value="">All operations (service-wide)</option>
                {operations.map(op => (
                  <option key={op} value={op}>{op}</option>
                ))}
              </select>
            ) : (
              <input
                type="text"
                value={operationName}
                onChange={e => setOperationName(e.target.value)}
                placeholder={serviceName ? 'Loading operations...' : 'Select a service first'}
                className={inputCls + ' placeholder-surface-400'}
                disabled={!serviceName}
              />
            )}
            <p className={hintCls}>Leave empty for a service-wide SLO</p>
          </div>
          <div className="md:col-span-2">
            <label className={labelCls}>SLO Type</label>
            <div className="flex gap-3">
              <button
                type="button"
                onClick={() => { setSloType('availability'); setTarget('99.9') }}
                className={`flex-1 px-4 py-2.5 text-sm font-medium rounded-md border transition-all ${
                  sloType === 'availability'
                    ? 'bg-emerald-50 border-emerald-300 text-emerald-700 ring-1 ring-emerald-300'
                    : 'bg-white border-surface-200 text-surface-600 hover:border-surface-300'
                }`}
              >
                <span className="block font-semibold">Availability</span>
                <span className="block text-xs mt-0.5 opacity-70">% of successful requests</span>
              </button>
              <button
                type="button"
                onClick={() => { setSloType('latency'); setTarget('200') }}
                className={`flex-1 px-4 py-2.5 text-sm font-medium rounded-md border transition-all ${
                  sloType === 'latency'
                    ? 'bg-violet-50 border-violet-300 text-violet-700 ring-1 ring-violet-300'
                    : 'bg-white border-surface-200 text-surface-600 hover:border-surface-300'
                }`}
              >
                <span className="block font-semibold">Latency</span>
                <span className="block text-xs mt-0.5 opacity-70">P99 response time threshold</span>
              </button>
            </div>
          </div>
        </div>
      </div>

      {/* Step 2: Set Target */}
      <div className={stepCls}>
        <div className="flex items-center mb-3">
          <span className={stepNumCls}>2</span>
          <span className={stepTitleCls}>Set Target</span>
        </div>

        {sloType === 'availability' ? (
          <div className="space-y-3">
            <label className={labelCls}>Availability Target</label>
            <div className="flex flex-wrap gap-2">
              {NINES_TABLE.map(n => (
                <button
                  key={n.value}
                  type="button"
                  onClick={() => setTarget(String(n.value))}
                  className={`px-3 py-1.5 text-sm rounded-md border transition-all ${
                    target === String(n.value)
                      ? 'bg-primary-50 border-primary-300 text-primary-700 ring-1 ring-primary-300 font-medium'
                      : 'bg-white border-surface-200 text-surface-600 hover:border-surface-300'
                  }`}
                >
                  {n.label}
                </button>
              ))}
              <div className="relative">
                <input
                  type="number"
                  value={target}
                  onChange={e => setTarget(e.target.value)}
                  step="0.01"
                  min="0"
                  max="100"
                  className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 w-28"
                  placeholder="Custom"
                />
                <span className="absolute right-3 top-1/2 -translate-y-1/2 text-xs text-surface-400">%</span>
              </div>
            </div>
            {currentNines && (
              <div className="flex items-center gap-1.5 text-xs text-surface-500 bg-surface-50 rounded-md px-3 py-2">
                <Info className="w-3.5 h-3.5 text-primary-500 shrink-0" />
                <span>{currentNines.label} allows <strong className="text-surface-700">{currentNines.downtime}</strong> of downtime</span>
              </div>
            )}
          </div>
        ) : (
          <div className="space-y-3">
            <label className={labelCls}>P99 Latency Threshold</label>
            <div className="flex flex-wrap gap-2">
              {LATENCY_PRESETS.map(p => (
                <button
                  key={p.value}
                  type="button"
                  onClick={() => setTarget(String(p.value))}
                  className={`px-3 py-1.5 text-sm rounded-md border transition-all ${
                    target === String(p.value)
                      ? 'bg-primary-50 border-primary-300 text-primary-700 ring-1 ring-primary-300 font-medium'
                      : 'bg-white border-surface-200 text-surface-600 hover:border-surface-300'
                  }`}
                >
                  {p.label}
                </button>
              ))}
              <div className="relative">
                <input
                  type="number"
                  value={target}
                  onChange={e => setTarget(e.target.value)}
                  step="1"
                  min="1"
                  className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 w-28"
                  placeholder="Custom"
                />
                <span className="absolute right-3 top-1/2 -translate-y-1/2 text-xs text-surface-400">ms</span>
              </div>
            </div>
          </div>
        )}

        <div className="mt-4">
          <label className={labelCls}>Window</label>
          <div className="flex gap-2">
            {WINDOW_OPTIONS.map(w => (
              <button
                key={w.value}
                type="button"
                onClick={() => setWindowDays(w.value)}
                className={`px-3 py-1.5 text-sm rounded-md border transition-all ${
                  windowDays === w.value
                    ? 'bg-primary-50 border-primary-300 text-primary-700 ring-1 ring-primary-300 font-medium'
                    : 'bg-white border-surface-200 text-surface-600 hover:border-surface-300'
                }`}
              >
                {w.label}
              </button>
            ))}
          </div>
        </div>
      </div>

      {/* Step 3: Name & Review */}
      <div className={stepCls}>
        <div className="flex items-center mb-3">
          <span className={stepNumCls}>3</span>
          <span className={stepTitleCls}>Name & Review</span>
        </div>

        <div>
          <label className={labelCls}>SLO Name</label>
          <input
            type="text"
            value={name}
            onChange={e => setName(e.target.value)}
            placeholder={autoName || 'Auto-generated from service + type'}
            className={inputCls + ' placeholder-surface-400'}
          />
          {autoName && !name && (
            <p className={hintCls}>Will be: <span className="font-medium text-surface-600">{autoName}</span></p>
          )}
        </div>

        {/* Summary preview */}
        {serviceName && (
          <div className="mt-3 bg-surface-50 rounded-md p-3 text-sm">
            <p className="text-xs text-surface-500 uppercase font-medium mb-2">Summary</p>
            <div className="grid grid-cols-2 gap-x-4 gap-y-1 text-surface-700">
              <span className="text-surface-500">Service:</span>
              <span className="font-medium">{serviceName}</span>
              <span className="text-surface-500">Operation:</span>
              <span className="font-medium">{operationName || 'All (service-wide)'}</span>
              <span className="text-surface-500">Type:</span>
              <span className="font-medium">{sloType}</span>
              <span className="text-surface-500">Target:</span>
              <span className="font-medium">
                {sloType === 'availability' ? `${target}%` : `${target}ms P99`}
              </span>
              <span className="text-surface-500">Window:</span>
              <span className="font-medium">{windowDays} days</span>
            </div>
          </div>
        )}
      </div>

      {/* Actions */}
      <div className="flex items-center gap-3 pt-1">
        <button
          type="submit"
          disabled={saving || !serviceName}
          className="px-5 py-2 text-sm font-medium rounded-md bg-primary-600 text-white hover:bg-primary-500 disabled:opacity-40 disabled:cursor-not-allowed transition-all flex items-center gap-2"
        >
          {saving && <SmallSpinner className="text-white" />}
          {saving ? 'Creating...' : 'Create SLO'}
        </button>
        <button
          type="button"
          onClick={onClose}
          className="px-4 py-2 text-sm rounded-md border border-surface-200 text-surface-700 hover:bg-surface-100 transition-colors"
        >
          Cancel
        </button>
      </div>
    </form>
  )
}
