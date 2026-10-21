import { useState, useMemo, useEffect, useCallback } from 'react'
import { createPortal } from 'react-dom'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useQueryClient } from '@tanstack/react-query'
import { useSlosPaginated, useSloProposals } from '../hooks/useSlos'
import { useServices, useService } from '../hooks/useServices'
import { useAcceptProposal, useRejectProposal, useAcceptAllProposals, useUpdateProposal } from '../hooks/useAgentInsights'
import { PageHeader } from '../components/PageHeader'
import { StatusBadge } from '../components/StatusBadge'
import { EmptyState } from '../components/EmptyState'
import { BudgetBar } from '../components/BudgetBar'
import { SmallSpinner, TablePageSkeleton } from '../components/Spinner'
import { Modal } from '../components/Modal'
import { SloImpactCalculator } from '../components/SloImpactCalculator'
import { burnRateColor } from '../lib/design-tokens'
import { useTableKeyboardNav } from '../hooks/useTableKeyboardNav'
import { toast } from 'sonner'
import { api } from '../api/client'
import { AgentMarkdown } from '../components/AgentMarkdown'
import { Search, ChevronUp, ChevronDown, ChevronRight, Check, X, Info, SlidersHorizontal, AlertTriangle } from 'lucide-react'
import type { SloProposalInfo, SloInfo, SloSortKey as ApiSloSortKey } from '../api/client'

type SortDir = 'asc' | 'desc'
// UI sort key — maps 1:1 onto backend ApiSloSortKey via SORT_KEY_MAP below.
type SloSortKey = 'name' | 'service' | 'type' | 'target' | 'budget' | 'burn_rate' | 'window'
type TabKey = 'active' | 'proposals'

const ROWS_PER_PAGE = 50 // page size matches backend default; aligns server pagination

const SORT_KEY_MAP: Record<SloSortKey, ApiSloSortKey> = {
  name: 'name',
  service: 'service_name',
  type: 'slo_type',
  target: 'target',
  budget: 'budget_remaining',
  burn_rate: 'burn_rate',
  // 'window' has no server column; we accept the UI label and let the backend
  // fall back to its default sort if this is selected.
  window: 'created_at',
}

export function Slos() {
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const services = useServices()
  const proposals = useSloProposals({ refetchInterval: 30000 })
  const [showCreateForm, setShowCreateForm] = useState(false)
  const [activeTab, setActiveTab] = useState<TabKey>('active')

  // URL-synced state — bookmarkable views.
  const page = Math.max(0, Number(searchParams.get('page') ?? '0'))
  const sortKey = (searchParams.get('sort') as SloSortKey | null) ?? 'burn_rate'
  const sortDir = (searchParams.get('order') as SortDir | null) ?? 'desc'
  const search = searchParams.get('search') ?? ''
  const serviceFilter = searchParams.get('service') ?? 'all'
  const typeFilter = searchParams.get('type') ?? 'all'

  function setParam(key: string, value: string | null) {
    setSearchParams(prev => {
      const next = new URLSearchParams(prev)
      if (value === null || value === '' || value === 'all') next.delete(key)
      else next.set(key, value)
      // Reset to page 0 whenever filters/sort change (but not when paginating).
      if (key !== 'page') next.delete('page')
      return next
    }, { replace: true })
  }

  function toggleSort(key: SloSortKey) {
    if (sortKey === key) {
      setParam('order', sortDir === 'asc' ? 'desc' : 'asc')
    } else {
      setParam('sort', key)
      setParam('order', 'desc')
    }
  }

  // Single batched fetch via /api/slos — replaces the prior useSlos + N+1
  // useQueries(getSlobudget) pattern. Server applies search/filters/sort
  // and returns budget data joined.
  const slos = useSlosPaginated(
    {
      limit: ROWS_PER_PAGE,
      offset: page * ROWS_PER_PAGE,
      sort_by: SORT_KEY_MAP[sortKey],
      sort_order: sortDir,
      search: search || undefined,
      service_name: serviceFilter !== 'all' ? serviceFilter : undefined,
      slo_type: typeFilter !== 'all' ? typeFilter : undefined,
    },
    { refetchInterval: 30000 },
  )

  // Summary stats come from the server-side aggregate (`summary`), so they
  // reflect the GLOBAL counts across the entire filtered set — not just the
  // current page. Without this, paginating would flicker the stat cards.
  const pendingProposals = useMemo(
    () => (proposals.data ?? []).filter(p => p.status === 'pending'),
    [proposals.data],
  )

  const totalSlos = slos.data?.meta.total ?? 0
  const currentPageRows = slos.data?.data ?? []
  const summary = slos.data?.summary
  const stats = useMemo(() => ({
    total: totalSlos,
    // `burning` counts SLOs with burn_rate > 1 across the filtered set.
    // `healthy` counts those with burn_rate <= 1 (excludes no_data).
    burning: summary?.burning ?? 0,
    healthy: summary?.healthy ?? 0,
    proposals: pendingProposals.length,
  }), [totalSlos, summary, pendingProposals])

  // Service names for filter dropdown
  const serviceNames = useMemo(
    () => (services.data ?? []).map(s => s.name).sort(),
    [services.data],
  )

  // Server returns already-sorted, already-filtered, already-paginated rows.
  // No client-side sort/filter — that's the source of the divergence we're fixing.
  const paginated = currentPageRows
  const totalPages = Math.max(1, Math.ceil(totalSlos / ROWS_PER_PAGE))

  const handleSloTableEnter = useCallback(
    (index: number) => {
      const slo = paginated[index]
      if (slo) navigate(`/slos/${slo.id}`)
    },
    [paginated, navigate],
  )

  const { tableProps: kbTableProps, getRowProps: kbGetRowProps } = useTableKeyboardNav({
    rowCount: paginated.length,
    onEnter: handleSloTableEnter,
  })

  // Tab counts (Active SLOs count = filtered total from the server, not just current page).
  const tabs: { key: TabKey; label: string; count: number; badgeColor?: string }[] = [
    { key: 'active', label: 'Active SLOs', count: totalSlos },
    { key: 'proposals', label: 'Proposals', count: pendingProposals.length, badgeColor: pendingProposals.length > 0 ? 'bg-amber-100 text-amber-700' : undefined },
  ]

  if (slos.isLoading) return <TablePageSkeleton rows={8} cols={7} />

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
                  onChange={e => setParam('search', e.target.value || null)}
                  placeholder="SLO or service name..."
                  aria-label="Search SLOs"
                  className="bg-surface-50 border border-surface-200 rounded-md pl-8 pr-3 py-1.5 text-sm text-surface-700 min-w-[220px]"
                />
              </div>
            </div>
            <div className="flex flex-col gap-1">
              <label className="text-xs text-surface-500 font-medium">Service</label>
              <select
                value={serviceFilter}
                onChange={e => setParam('service', e.target.value)}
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
                onChange={e => setParam('type', e.target.value)}
                className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 min-w-[140px]"
              >
                <option value="all">All types</option>
                <option value="availability">Availability</option>
                <option value="latency">Latency</option>
              </select>
            </div>
          </div>

          {totalSlos === 0 ? (
            <EmptyState
              icon="slos"
              title="No SLOs defined yet"
              description="Start the SLO Agent to automatically discover and propose SLOs, or create one manually."
            />
          ) : (
            <>
              {/* Table */}
              <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card overflow-hidden" {...kbTableProps} ref={kbTableProps.ref as React.RefObject<HTMLDivElement>}>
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
                      {paginated.map((slo, idx) => {
                        // Budget data now lives directly on the SLO row (LEFT JOIN'd server-side).
                        const burnRate = slo.burn_rate ?? 0
                        const budgetRem = slo.budget_remaining ?? 1
                        const budget = slo.burn_rate != null && slo.budget_remaining != null
                          ? { burn_rate: burnRate, budget_remaining: budgetRem }
                          : undefined
                        const isBurning = burnRate > 1.0
                        const exhaustionHours = isBurning && budgetRem > 0
                          ? (budgetRem * 100) / burnRate
                          : 0
                        return (
                          <SloRowWithInsight
                            key={slo.id}
                            slo={slo}
                            budget={budget}
                            isBurning={isBurning}
                            exhaustionHours={exhaustionHours}
                            onNavigate={() => navigate(`/slos/${slo.id}`)}
                            kbRowProps={kbGetRowProps(idx)}
                          />
                        )
                      })}
                    </tbody>
                  </table>
                </div>
              </div>

              {/* Pagination — server-side, driven via URL params */}
              {totalPages > 1 && (
                <div className="flex items-center justify-between">
                  <p className="text-sm text-surface-500">
                    Showing {page * ROWS_PER_PAGE + 1}&ndash;{Math.min((page + 1) * ROWS_PER_PAGE, totalSlos)} of {totalSlos} SLOs
                  </p>
                  <div className="flex items-center gap-2">
                    <button
                      onClick={() => setParam('page', String(Math.max(0, page - 1)))}
                      disabled={page === 0 || slos.isFetching}
                      className="px-3 py-1.5 text-sm font-medium rounded-md border border-surface-200 text-surface-700 bg-[var(--color-card-bg,#ffffff)] hover:bg-surface-50 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
                    >
                      Previous
                    </button>
                    <span className="text-sm text-surface-500">Page {page + 1} of {totalPages}</span>
                    <button
                      onClick={() => setParam('page', String(page + 1))}
                      disabled={!(slos.data?.meta.has_more ?? false) || slos.isFetching}
                      className="px-3 py-1.5 text-sm font-medium rounded-md border border-surface-200 text-surface-700 bg-[var(--color-card-bg,#ffffff)] hover:bg-surface-50 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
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

/* ---------- SLO Row with Burning Insight ---------- */

function buildInsightDetails(
  slo: SloInfo,
  budget: { budget_remaining: number; burn_rate: number },
  exhaustionHours: number,
): { projectedBreach: string; recommendation: string; suggestedAction: string } {
  const projectedBreach = exhaustionHours <= 0
    ? 'Budget exhausted'
    : exhaustionHours < 1
      ? `~${Math.round(exhaustionHours * 60)}m at current burn rate`
      : exhaustionHours < 48
        ? `~${Math.round(exhaustionHours)}h at current burn rate`
        : `~${Math.round(exhaustionHours / 24)}d at current burn rate`

  // Build recommendation based on severity of burn
  let recommendation: string
  let suggestedAction: string
  if (budget.burn_rate > 5) {
    recommendation = `Critical: ${slo.name} is burning budget at ${budget.burn_rate.toFixed(1)}x. Immediate action required to prevent target breach.`
    suggestedAction = 'Investigate root cause and consider incident declaration'
  } else if (budget.burn_rate > 2) {
    recommendation = `${slo.name} has an elevated burn rate. Budget remaining: ${(budget.budget_remaining * 100).toFixed(1)}%. Review recent changes or traffic patterns.`
    suggestedAction = 'Review recent deployments and error trends'
  } else {
    recommendation = `${slo.name} is slightly above sustainable burn rate. Monitor closely.`
    suggestedAction = 'Continue monitoring; consider tightening alert thresholds'
  }

  return { projectedBreach, recommendation, suggestedAction }
}

function SloRowWithInsight({
  slo,
  budget,
  isBurning,
  exhaustionHours,
  onNavigate,
  kbRowProps,
}: {
  slo: SloInfo
  budget: { budget_remaining: number; burn_rate: number } | undefined
  isBurning: boolean
  exhaustionHours: number
  onNavigate: () => void
  kbRowProps?: { id: string; 'aria-selected': boolean; className: string }
}) {
  const navigate = useNavigate()
  const [ctxMenu, setCtxMenu] = useState<{ x: number; y: number } | null>(null)
  const [insightExpanded, setInsightExpanded] = useState(false)

  const insightDetails = useMemo(() => {
    if (!isBurning || !budget) return null
    return buildInsightDetails(slo, budget, exhaustionHours)
  }, [slo, budget, isBurning, exhaustionHours])

  // Close context menu on outside click or scroll
  useEffect(() => {
    if (!ctxMenu) return
    const close = () => setCtxMenu(null)
    document.addEventListener('click', close)
    document.addEventListener('scroll', close, true)
    return () => {
      document.removeEventListener('click', close)
      document.removeEventListener('scroll', close, true)
    }
  }, [ctxMenu])

  return (
    <>
      {/* Context menu — rendered via portal to avoid table DOM constraints */}
      {ctxMenu && createPortal(
        <div
          className="fixed z-50 min-w-[160px] bg-[var(--color-card-bg,#ffffff)] border border-surface-200 rounded-lg shadow-lg py-1 text-sm"
          style={{ top: ctxMenu.y, left: ctxMenu.x }}
        >
          <button
            onClick={(e) => {
              e.stopPropagation()
              setCtxMenu(null)
              navigate(`/services/${encodeURIComponent(slo.service_name)}`)
            }}
            className="w-full text-left px-3 py-1.5 hover:bg-surface-50 text-surface-700 transition-colors"
          >
            View Service
          </button>
        </div>,
        document.body,
      )}
      <tr
        {...kbRowProps}
        onClick={onNavigate}
        onContextMenu={(e) => {
          e.preventDefault()
          setCtxMenu({ x: e.clientX, y: e.clientY })
        }}
        className={`border-b border-surface-100 last:border-b-0 hover:bg-surface-50 cursor-pointer transition-colors ${kbRowProps?.className ?? ''}`}
      >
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
            <span className="text-xs text-surface-400">No data</span>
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
      {isBurning && insightDetails && (
        <tr className="border-b border-surface-100">
          <td colSpan={7} className="px-0 py-0">
            <div className="bg-amber-50 border-l-4 border-l-amber-400">
              {/* Collapsible header */}
              <button
                type="button"
                onClick={(e) => { e.stopPropagation(); setInsightExpanded(prev => !prev) }}
                className="w-full flex items-center gap-2 px-4 py-2 text-left hover:bg-amber-100/50 transition-colors"
              >
                <AlertTriangle className="w-3.5 h-3.5 text-amber-600 shrink-0" />
                <span className="text-xs text-amber-800">
                  <span className="font-semibold">SLO Agent:</span>
                  {' '}Projected breach {insightDetails.projectedBreach}
                </span>
                <ChevronDown className={`w-3.5 h-3.5 text-amber-500 ml-auto shrink-0 transition-transform ${insightExpanded ? 'rotate-180' : ''}`} />
              </button>
              {/* Expanded insight details */}
              {insightExpanded && (
                <div className="px-4 pb-3 pt-0 space-y-2">
                  <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                    <div className="bg-amber-100/50 rounded-md p-2.5">
                      <p className="text-[10px] text-amber-600 uppercase font-medium mb-0.5">Projected Breach</p>
                      <p className="text-xs text-amber-900 font-semibold">{insightDetails.projectedBreach}</p>
                    </div>
                    <div className="bg-amber-100/50 rounded-md p-2.5">
                      <p className="text-[10px] text-amber-600 uppercase font-medium mb-0.5">Recommendation</p>
                      <p className="text-xs text-amber-900">{insightDetails.recommendation}</p>
                    </div>
                    <div className="bg-amber-100/50 rounded-md p-2.5">
                      <p className="text-[10px] text-amber-600 uppercase font-medium mb-0.5">Suggested Action</p>
                      <p className="text-xs text-amber-900">{insightDetails.suggestedAction}</p>
                    </div>
                  </div>
                </div>
              )}
            </div>
          </td>
        </tr>
      )}
    </>
  )
}

/* ---------- Proposals Tab with Filters ---------- */

function ProposalsTab({ proposals, serviceNames }: { proposals: SloProposalInfo[]; serviceNames: string[] }) {
  const acceptProposal = useAcceptProposal()
  const rejectProposal = useRejectProposal()
  const updateProposal = useUpdateProposal()
  const acceptAll = useAcceptAllProposals()
  const [expandedId, setExpandedId] = useState<string | null>(null)

  // Filters
  const [search, setSearch] = useState('')
  const [statusFilter, setStatusFilter] = useState('all')
  const [serviceFilter, setServiceFilter] = useState('all')
  const [typeFilter, setTypeFilter] = useState('all')

  // Pagination
  const ROWS_PER_PAGE = 30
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
                    onModifyAndAccept={(newTarget: number) => {
                      updateProposal.mutate(
                        { proposalId: p.id, proposed_target: newTarget },
                        {
                          onSuccess: () => {
                            acceptProposal.mutate(p.id, {
                              onSuccess: () => toast.success(`Modified target and accepted: ${p.service_name}/${p.operation_name}`),
                              onError: (err) => toast.error(`Accept failed: ${err instanceof Error ? err.message : 'Unknown error'}`),
                            })
                          },
                          onError: (err) => toast.error(`Update failed: ${err instanceof Error ? err.message : 'Unknown error'}`),
                        },
                      )
                    }}
                    isModifying={updateProposal.isPending || acceptProposal.isPending}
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

function ProposalRow({ proposal, isExpanded, onToggle, onAccept, onReject, onModifyAndAccept, isModifying }: {
  proposal: SloProposalInfo
  isExpanded: boolean
  onToggle: () => void
  onAccept: () => void
  onReject: () => void
  onModifyAndAccept: (newTarget: number) => void
  isModifying: boolean
}) {
  const isPending = proposal.status === 'pending'
  const [showModify, setShowModify] = useState(false)

  // Default window for proposals (not on the SloProposalInfo type)
  const windowDays = 30

  // Modified target state: for availability, stored as percentage (e.g. 99.9); for latency, as ms
  const originalDisplay = proposal.slo_type === 'availability'
    ? proposal.proposed_target * 100
    : proposal.proposed_target
  const [modifiedValue, setModifiedValue] = useState<number>(originalDisplay)

  // Reset modified value when proposal changes or modify panel opens
  useEffect(() => {
    setModifiedValue(originalDisplay)
  }, [originalDisplay, showModify])

  // Compute the normalized target (0-1 for availability, ms for latency)
  const modifiedTarget = proposal.slo_type === 'availability'
    ? modifiedValue / 100
    : modifiedValue

  // Check if user has changed the target
  const isModified = Math.abs(modifiedTarget - proposal.proposed_target) > 1e-8

  // Compute impact for modified target (used in the modify panel)
  const modifiedAllowedDowntime = proposal.slo_type === 'availability'
    ? (1 - modifiedTarget) * windowDays * 24 * 60
    : 0
  const originalAllowedDowntime = proposal.slo_type === 'availability'
    ? (1 - proposal.proposed_target) * windowDays * 24 * 60
    : 0

  const handleSaveAndAccept = useCallback(() => {
    onModifyAndAccept(modifiedTarget)
    setShowModify(false)
  }, [modifiedTarget, onModifyAndAccept])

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
            <div className="bg-surface-50 px-8 py-4 border-b border-surface-200 space-y-5">
              {/* Agent Reasoning */}
              <div>
                <p className="text-xs text-surface-500 uppercase font-medium mb-2">Agent Reasoning</p>
                <AgentMarkdown>{proposal.reasoning}</AgentMarkdown>
              </div>

              {/* What This Means -- SLO Impact Calculator */}
              <div className="border-t border-surface-200 pt-4">
                <SloImpactCalculator
                  sloType={proposal.slo_type as 'availability' | 'latency'}
                  proposedTarget={proposal.proposed_target}
                  observedBaseline={proposal.observed_baseline}
                  windowDays={windowDays}
                  headroomPct={proposal.headroom_pct}
                />
              </div>

              {/* Budget Math Calculation */}
              <div className="border-t border-surface-200 pt-4">
                <h4 className="text-sm font-semibold text-surface-900 mb-3">Budget Math</h4>
                {proposal.slo_type === 'availability' ? (
                  <AvailabilityBudgetMath
                    target={proposal.proposed_target}
                    baseline={proposal.observed_baseline}
                    windowDays={windowDays}
                  />
                ) : (
                  <LatencyBudgetMath
                    target={proposal.proposed_target}
                    baseline={proposal.observed_baseline}
                  />
                )}
              </div>

              {/* Details row */}
              <div className="flex gap-4 text-xs text-surface-500 border-t border-surface-200 pt-3">
                <span>Baseline: {proposal.slo_type === 'availability'
                  ? `${(proposal.observed_baseline * 100).toFixed(2)}%`
                  : `${proposal.observed_baseline.toFixed(0)}ms`}
                </span>
                <span>Headroom: {proposal.headroom_pct.toFixed(1)}%</span>
                <span>Agent: {proposal.agent_id}</span>
              </div>

              {/* Modify Target inline editor */}
              {showModify && (
                <div className="border border-primary-200 rounded-lg bg-[var(--color-card-bg,#ffffff)] p-4 space-y-3">
                  <h4 className="text-sm font-semibold text-surface-900 flex items-center gap-2">
                    <SlidersHorizontal className="w-4 h-4 text-primary-600" />
                    Modify Target
                  </h4>

                  <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                    <div>
                      <label className="text-xs font-medium text-surface-600 block mb-1">
                        Original proposal
                      </label>
                      <p className="text-sm font-mono tabular-nums text-surface-500">
                        {proposal.slo_type === 'availability'
                          ? `${(proposal.proposed_target * 100).toFixed(2)}%`
                          : `${proposal.proposed_target}ms`}
                      </p>
                    </div>
                    <div>
                      <label className="text-xs font-medium text-surface-600 block mb-1">
                        New target
                      </label>
                      <div className="flex items-center gap-2">
                        <input
                          type="number"
                          value={modifiedValue}
                          onChange={(e) => setModifiedValue(parseFloat(e.target.value) || 0)}
                          step={proposal.slo_type === 'availability' ? '0.01' : '10'}
                          min={proposal.slo_type === 'availability' ? '90' : '10'}
                          max={proposal.slo_type === 'availability' ? '99.999' : '10000'}
                          className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm font-mono tabular-nums text-surface-700 w-32 focus:outline-none focus:border-primary-500 focus:ring-1 focus:ring-primary-500"
                        />
                        <span className="text-xs text-surface-500">
                          {proposal.slo_type === 'availability' ? '%' : 'ms'}
                        </span>
                      </div>
                      {proposal.slo_type === 'availability' && (
                        <input
                          type="range"
                          value={modifiedValue}
                          onChange={(e) => setModifiedValue(parseFloat(e.target.value))}
                          min={99}
                          max={99.999}
                          step={0.001}
                          className="w-full mt-2 accent-primary-600"
                        />
                      )}
                    </div>
                  </div>

                  {/* Real-time impact of modified target */}
                  {isModified && (
                    <div className="bg-surface-50 rounded-md p-3 space-y-2">
                      <p className="text-xs font-medium text-surface-600 uppercase">Impact of Change</p>
                      {proposal.slo_type === 'availability' ? (
                        <div className="text-sm text-surface-700 space-y-1">
                          <p>
                            Allowed downtime changes from{' '}
                            <span className="font-mono tabular-nums font-medium">{originalAllowedDowntime.toFixed(1)} min</span>
                            {' '}to{' '}
                            <span className="font-mono tabular-nums font-medium">{modifiedAllowedDowntime.toFixed(1)} min</span>
                            {' '}per {windowDays} days
                          </p>
                          <p className="text-xs text-surface-500">
                            Error budget: {((1 - modifiedTarget) * 100).toFixed(3)}%
                            {' = '}
                            {modifiedAllowedDowntime.toFixed(1)} min/month
                          </p>
                        </div>
                      ) : (
                        <div className="text-sm text-surface-700">
                          <p>
                            P99 threshold changes from{' '}
                            <span className="font-mono tabular-nums font-medium">{proposal.proposed_target}ms</span>
                            {' '}to{' '}
                            <span className="font-mono tabular-nums font-medium">{modifiedValue}ms</span>
                          </p>
                          <p className="text-xs text-surface-500 mt-1">
                            Headroom: {(modifiedValue - proposal.observed_baseline).toFixed(0)}ms
                            ({modifiedValue > 0 ? ((modifiedValue - proposal.observed_baseline) / modifiedValue * 100).toFixed(0) : 0}%)
                          </p>
                        </div>
                      )}

                      {/* Live preview of comfort level for modified target */}
                      <div className="mt-2">
                        <SloImpactCalculator
                          sloType={proposal.slo_type as 'availability' | 'latency'}
                          proposedTarget={modifiedTarget}
                          observedBaseline={proposal.observed_baseline}
                          windowDays={windowDays}
                          headroomPct={proposal.headroom_pct}
                          className="text-xs"
                        />
                      </div>
                    </div>
                  )}

                  <div className="flex items-center gap-2 pt-1">
                    <button
                      onClick={handleSaveAndAccept}
                      disabled={!isModified || isModifying}
                      className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md bg-primary-600 text-white hover:bg-primary-500 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
                    >
                      {isModifying && <SmallSpinner className="text-white" />}
                      Save &amp; Accept
                    </button>
                    <button
                      onClick={() => { setShowModify(false); setModifiedValue(originalDisplay) }}
                      className="px-3 py-1.5 text-xs font-medium rounded-md border border-surface-200 text-surface-600 hover:bg-surface-100 transition-colors"
                    >
                      Cancel
                    </button>
                  </div>
                </div>
              )}

              {/* Action buttons row */}
              <div className="flex items-center gap-2 border-t border-surface-200 pt-3">
                <button
                  onClick={onAccept}
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md bg-green-600 text-white hover:bg-green-500 transition-colors"
                >
                  <Check className="w-3.5 h-3.5" /> Accept
                </button>
                {!showModify && (
                  <button
                    onClick={(e) => { e.stopPropagation(); setShowModify(true) }}
                    className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md bg-primary-50 text-primary-700 border border-primary-200 hover:bg-primary-100 transition-colors"
                  >
                    <SlidersHorizontal className="w-3.5 h-3.5" /> Modify Target
                  </button>
                )}
                <button
                  onClick={onReject}
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md bg-red-50 text-red-700 border border-red-200 hover:bg-red-100 transition-colors"
                >
                  <X className="w-3.5 h-3.5" /> Reject
                </button>
              </div>
            </div>
          </td>
        </tr>
      )}
    </>
  )
}

/* ---------- Budget Math sub-components ---------- */

function AvailabilityBudgetMath({ target, baseline, windowDays }: {
  target: number
  baseline: number
  windowDays: number
}) {
  const errorBudgetPct = (1 - target) * 100
  const allowedDowntime = (1 - target) * windowDays * 24 * 60
  const currentErrorRate = (1 - baseline) * 100
  const allowedBurnRate = 1
  const currentBurnRate = target > 0 && target < 1
    ? currentErrorRate / errorBudgetPct
    : 0
  const daysUntilExhaustion = currentBurnRate > 0
    ? (windowDays / currentBurnRate)
    : Infinity

  return (
    <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
      <div className="bg-[var(--color-card-bg,#ffffff)] rounded-md border border-surface-100 p-3">
        <p className="text-xs text-surface-500 mb-1">Error Budget</p>
        <p className="text-sm font-mono tabular-nums text-surface-800">
          {errorBudgetPct.toFixed(3)}%
        </p>
        <p className="text-xs text-surface-500 mt-0.5">
          = {allowedDowntime.toFixed(1)} min / {windowDays}d
        </p>
      </div>
      <div className="bg-[var(--color-card-bg,#ffffff)] rounded-md border border-surface-100 p-3">
        <p className="text-xs text-surface-500 mb-1">Burn Rate</p>
        <p className="text-sm font-mono tabular-nums text-surface-800">
          Current: <span className={currentBurnRate > 1 ? 'text-red-600 font-bold' : 'text-green-600 font-bold'}>
            {currentBurnRate.toFixed(2)}x
          </span>
        </p>
        <p className="text-xs text-surface-500 mt-0.5">
          Allowed: {allowedBurnRate.toFixed(1)}x
        </p>
      </div>
      <div className="bg-[var(--color-card-bg,#ffffff)] rounded-md border border-surface-100 p-3">
        <p className="text-xs text-surface-500 mb-1">Budget Exhaustion</p>
        <p className="text-sm font-mono tabular-nums text-surface-800">
          {daysUntilExhaustion === Infinity
            ? 'No burn'
            : daysUntilExhaustion > windowDays
              ? `${windowDays}+ days`
              : `${daysUntilExhaustion.toFixed(0)} days`}
        </p>
        <p className="text-xs text-surface-500 mt-0.5">
          at current error rate
        </p>
      </div>
    </div>
  )
}

function LatencyBudgetMath({ target, baseline }: {
  target: number
  baseline: number
}) {
  const headroomMs = target - baseline
  const headroomPct = target > 0 ? (headroomMs / target) * 100 : 0

  return (
    <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
      <div className="bg-[var(--color-card-bg,#ffffff)] rounded-md border border-surface-100 p-3">
        <p className="text-xs text-surface-500 mb-1">P99 Target</p>
        <p className="text-sm font-mono tabular-nums text-surface-800">{target}ms</p>
        <p className="text-xs text-surface-500 mt-0.5">99% of requests under this</p>
      </div>
      <div className="bg-[var(--color-card-bg,#ffffff)] rounded-md border border-surface-100 p-3">
        <p className="text-xs text-surface-500 mb-1">Current P99</p>
        <p className="text-sm font-mono tabular-nums text-surface-800">{baseline.toFixed(0)}ms</p>
        <p className="text-xs text-surface-500 mt-0.5">observed baseline</p>
      </div>
      <div className="bg-[var(--color-card-bg,#ffffff)] rounded-md border border-surface-100 p-3">
        <p className="text-xs text-surface-500 mb-1">Headroom</p>
        <p className={`text-sm font-mono tabular-nums font-bold ${headroomMs > 0 ? 'text-green-600' : 'text-red-600'}`}>
          {headroomMs.toFixed(0)}ms ({headroomPct.toFixed(0)}%)
        </p>
        <p className="text-xs text-surface-500 mt-0.5">
          {headroomMs > 0 ? 'within budget' : 'exceeds target'}
        </p>
      </div>
    </div>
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

/**
 * Number input with explicit +/- buttons. Replaces native <input type="number">
 * spinner arrows, which were tiny click targets on macOS (issue #62 K).
 *
 * Buttons are 32x32, clamp to min/max, and the input itself remains editable
 * for direct typing of custom values.
 */
function StepperInput({
  value,
  onChange,
  step,
  min,
  max,
  unit,
  ariaLabel,
}: {
  value: string
  onChange: (next: string) => void
  step: number
  min?: number
  max?: number
  unit: string
  ariaLabel: string
}) {
  const adjust = (delta: number) => {
    const parsed = Number(value)
    const base = Number.isFinite(parsed) ? parsed : (min ?? 0)
    let next = base + delta
    if (min !== undefined && next < min) next = min
    if (max !== undefined && next > max) next = max
    // Round to step's precision so 99.89 + 0.01 = 99.90 not 99.89999…
    const precision = Math.max(0, -Math.floor(Math.log10(step)))
    onChange(next.toFixed(precision))
  }
  return (
    <div className="inline-flex items-center gap-1">
      <button
        type="button"
        aria-label={`Decrease ${ariaLabel}`}
        onClick={() => adjust(-step)}
        className="w-8 h-8 rounded-md border border-surface-200 bg-[var(--color-card-bg,#ffffff)] text-surface-600 hover:bg-surface-100 hover:border-surface-300 transition-colors flex items-center justify-center text-base leading-none select-none"
      >
        −
      </button>
      <div className="relative">
        <input
          type="text"
          inputMode="decimal"
          value={value}
          onChange={e => onChange(e.target.value)}
          aria-label={ariaLabel}
          className="bg-surface-50 border border-surface-200 rounded-md pl-3 pr-7 py-1.5 text-sm text-surface-700 w-24 tabular-nums"
          placeholder="Custom"
        />
        <span className="absolute right-2 top-1/2 -translate-y-1/2 text-xs text-surface-400 pointer-events-none">{unit}</span>
      </div>
      <button
        type="button"
        aria-label={`Increase ${ariaLabel}`}
        onClick={() => adjust(step)}
        className="w-8 h-8 rounded-md border border-surface-200 bg-[var(--color-card-bg,#ffffff)] text-surface-600 hover:bg-surface-100 hover:border-surface-300 transition-colors flex items-center justify-center text-base leading-none select-none"
      >
        +
      </button>
    </div>
  )
}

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
      // Server assigns the SLO id (ULID) so all SLOs share one id format — see #61.
      await api.createSlo({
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
                    : 'bg-[var(--color-card-bg,#ffffff)] border-surface-200 text-surface-600 hover:border-surface-300'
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
                    : 'bg-[var(--color-card-bg,#ffffff)] border-surface-200 text-surface-600 hover:border-surface-300'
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
                      : 'bg-[var(--color-card-bg,#ffffff)] border-surface-200 text-surface-600 hover:border-surface-300'
                  }`}
                >
                  {n.label}
                </button>
              ))}
              <StepperInput
                value={target}
                onChange={setTarget}
                step={0.01}
                min={0}
                max={100}
                unit="%"
                ariaLabel="availability target"
              />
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
                      : 'bg-[var(--color-card-bg,#ffffff)] border-surface-200 text-surface-600 hover:border-surface-300'
                  }`}
                >
                  {p.label}
                </button>
              ))}
              <StepperInput
                value={target}
                onChange={setTarget}
                step={1}
                min={1}
                unit="ms"
                ariaLabel="latency target"
              />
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
                    : 'bg-[var(--color-card-bg,#ffffff)] border-surface-200 text-surface-600 hover:border-surface-300'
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
