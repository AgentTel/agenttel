import { useMemo, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import type { ColumnDef, SortingState } from '@tanstack/react-table'
import type { SloInfo, SloStatusCode } from '@/api/client'
import { CreateSloDialog } from '@/components/slo/CreateSloDialog'
import { sloKind, sloTargetText, sloTitle } from '@/components/slo/sloText'
import { useSloProposals, useSlos } from '@/hooks/useSlos'
import { formatBurn, formatSince } from '@/lib/format'
import { cn } from '@/lib/utils'
import { BudgetCell, Button, Count, DataTable, EmptyState, STATUS_LABEL, STATUS_RANK, StatusPill } from '@/ui'

const ORDER: SloStatusCode[] = ['breached', 'at_risk', 'warming_up', 'healthy', 'no_data']
const SORTS = ['slo', 'status', 'budget', 'burn'] as const
type SortId = (typeof SORTS)[number]

const FIELD =
  'h-control rounded-lg border border-line-strong bg-surface px-3 text-[13px] text-text ' +
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent'

function statusOf(slo: SloInfo): SloStatusCode {
  return slo.budget_status ?? 'no_data'
}

/** Latency SLOs are p99 against a target: no budget or burn yet (mock 3, C15). */
const isLatency = (slo: SloInfo) => sloKind(slo) === 'latency'

/** Every SLO, worst first; filters and sort live in the URL so a link shows the same list. */
export function Slos() {
  const navigate = useNavigate()
  const [params, setParams] = useSearchParams()
  const [creating, setCreating] = useState(false)
  const slos = useSlos({ refetchInterval: 30_000 })
  const proposals = useSloProposals({ refetchInterval: 60_000 })
  const pending = (proposals.data ?? []).filter(p => p.status === 'pending').length

  const search = params.get('q') ?? ''
  const service = params.get('service') ?? ''
  const type = params.get('type') ?? ''
  const sortParam = params.get('sort') as SortId | null
  const sorting: SortingState = [
    { id: sortParam && SORTS.includes(sortParam) ? sortParam : 'status', desc: params.get('order') !== 'asc' },
  ]

  const setParam = (key: string, value: string) =>
    setParams(
      p => {
        if (value) p.set(key, value)
        else p.delete(key)
        return p
      },
      { replace: true },
    )

  const all = useMemo(() => slos.data ?? [], [slos.data])
  const services = useMemo(() => [...new Set(all.map(s => s.service_name))].sort(), [all])
  const rows = useMemo(() => {
    const q = search.trim().toLowerCase()
    return all.filter(
      s =>
        (!service || s.service_name === service) &&
        (!type || sloKind(s) === type) &&
        (!q || `${sloTitle(s)} ${s.service_name} ${s.name}`.toLowerCase().includes(q)),
    )
  }, [all, search, service, type])

  const counts = useMemo(() => {
    const c: Partial<Record<SloStatusCode, number>> = {}
    for (const s of all) c[statusOf(s)] = (c[statusOf(s)] ?? 0) + 1
    return c
  }, [all])

  // The design system's SLO table (gallery: Tables): wide values in the left column of a phone card
  const columns = useMemo<ColumnDef<SloInfo, unknown>[]>(
    () => [
      {
        id: 'slo',
        header: 'SLO',
        accessorFn: sloTitle,
        meta: { primary: true },
        cell: ({ row }) => (
          <span className="inline-flex max-w-[26rem] items-baseline gap-2 truncate">
            <span className="truncate font-medium text-text">{sloTitle(row.original)}</span>
            <span className="text-xs text-text-3">{row.original.service_name}</span>
          </span>
        ),
      },
      {
        id: 'status',
        header: 'Status',
        accessorFn: s => STATUS_RANK[statusOf(s)],
        sortDescFirst: true,
        cell: ({ row }) => {
          const since = row.original.budget_status_since
          return (
            <span className="inline-flex flex-wrap items-center gap-x-2 gap-y-0.5">
              <StatusPill status={statusOf(row.original)} />
              {since && <span className="text-xs text-text-3">{formatSince(since)}</span>}
            </span>
          )
        },
      },
      // Percentages and milliseconds don't sort against each other
      {
        id: 'target',
        header: 'Target',
        enableSorting: false,
        meta: { align: 'right' },
        cell: ({ row }) => {
          const slo = row.original
          return (
            <span>
              {sloTargetText(slo)}
              {!isLatency(slo) && <span className="text-text-3"> · {slo.window_days} d</span>}
            </span>
          )
        },
      },
      {
        id: 'budget',
        header: 'Budget left',
        // Latency and no-data rows have no budget to rank: they stay last either way
        accessorFn: s => (isLatency(s) || statusOf(s) === 'no_data' ? undefined : (s.budget_remaining ?? undefined)),
        sortUndefined: 'last',
        cell: ({ row }) => {
          const slo = row.original
          if (isLatency(slo)) {
            return (
              <span className="text-text-3" title="Not for latency yet: a latency SLO is the last hour's p99 against its target">
                —
              </span>
            )
          }
          const status = statusOf(slo)
          return <BudgetCell status={status} remaining={status === 'no_data' ? null : slo.budget_remaining} windowDays={slo.window_days} />
        },
      },
      {
        id: 'burn',
        header: 'Burn 1 h',
        meta: { align: 'right' },
        accessorFn: s => (isLatency(s) || statusOf(s) === 'no_data' ? undefined : (s.burn_rate ?? undefined)),
        sortUndefined: 'last',
        sortDescFirst: true,
        cell: ({ getValue }) => {
          const burn = getValue() as number | undefined
          return burn == null ? <span className="text-text-3">—</span> : formatBurn(burn)
        },
      },
    ],
    [],
  )

  return (
    <div className="space-y-4">
      <header className="flex flex-wrap items-start justify-between gap-x-4 gap-y-3">
        <div className="min-w-0">
          <h1 className="text-[22px] font-semibold tracking-[-0.01em] text-text">SLOs</h1>
          {all.length > 0 && (
            <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[13px] text-text-2">
              <b className="font-semibold text-text">
                {all.length} {all.length === 1 ? 'SLO' : 'SLOs'}
              </b>
              <span aria-hidden="true" className="text-line-strong">
                |
              </span>
              {ORDER.filter(s => counts[s]).map((s, i) => (
                <span key={s} className={cn(s === 'breached' && 'font-semibold text-bad-text', s === 'at_risk' && 'font-semibold text-warn-text')}>
                  {i > 0 && <span className="mr-2 font-normal text-text-3">·</span>}
                  {counts[s]} {STATUS_LABEL[s].toLowerCase()}
                </span>
              ))}
            </p>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-3">
          {pending > 0 && (
            <Link to="/decisions" className="inline-flex items-center gap-1.5 text-[13px] font-medium text-accent-text hover:underline">
              <Count value={pending} />
              {pending === 1 ? 'proposal' : 'proposals'} waiting in Decisions
            </Link>
          )}
          <Button write onClick={() => setCreating(true)}>
            Create SLO
          </Button>
        </div>
      </header>

      {all.length > 0 && (
        <div role="search" className="flex flex-wrap items-center gap-2">
          <input
            type="search"
            value={search}
            onChange={e => setParam('q', e.target.value)}
            placeholder="Filter SLOs"
            aria-label="Filter SLOs by operation or service"
            className={cn(FIELD, 'w-full sm:w-64')}
          />
          <select value={service} onChange={e => setParam('service', e.target.value)} aria-label="Service" className={FIELD}>
            <option value="">All services</option>
            {services.map(name => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
          <select value={type} onChange={e => setParam('type', e.target.value)} aria-label="Type" className={FIELD}>
            <option value="">Availability and latency</option>
            <option value="availability">Availability</option>
            <option value="latency">Latency</option>
          </select>
        </div>
      )}

      {slos.isLoading ? (
        <div aria-busy="true" aria-label="Loading SLOs" className="h-64 animate-pulse rounded-token bg-surface-2" />
      ) : slos.isError ? (
        <EmptyState title="Couldn't load SLOs" action={<Button onClick={() => slos.refetch()}>Try again</Button>}>
          {slos.error instanceof Error ? slos.error.message : undefined}
        </EmptyState>
      ) : all.length === 0 ? (
        <EmptyState
          title="No SLOs yet"
          action={
            pending > 0 ? (
              <Link to="/decisions" className="text-[13px] font-medium text-accent-text hover:underline">
                Review {pending} {pending === 1 ? 'proposal' : 'proposals'} in Decisions
              </Link>
            ) : undefined
          }
        >
          {pending > 0
            ? 'The SLO agent has proposals waiting for you.'
            : 'The SLO agent proposes SLOs for your entry operations once it has seen about 2 minutes of traffic. You can also create one by hand.'}
        </EmptyState>
      ) : (
        <DataTable
          data={rows}
          columns={columns}
          getRowId={s => s.id}
          label="SLOs"
          onOpen={s => navigate(`/slos/${s.id}`)}
          sorting={sorting}
          onSortingChange={updater => {
            const next = typeof updater === 'function' ? updater(sorting) : updater
            const first = next[0]
            if (!first) return
            setParams(
              p => {
                p.set('sort', first.id)
                p.set('order', first.desc ? 'desc' : 'asc')
                return p
              },
              { replace: true },
            )
          }}
          empty="No SLOs match these filters."
        />
      )}

      <CreateSloDialog open={creating} onClose={() => setCreating(false)} />
    </div>
  )
}
