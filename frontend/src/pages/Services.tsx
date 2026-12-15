import { useMemo } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import type { ColumnDef, SortingState } from '@tanstack/react-table'
import type { ServiceInfo, SloStatus } from '@/api/client'
import { formatMs, formatPercent, formatRequests, formatSince } from '@/lib/format'
import { DEFAULT_FROM, MAX_TRACE_RANGE_MS, NOW, capRange, effectiveRange, relativeFrom } from '@/lib/time-range'
import { cn } from '@/lib/utils'
import { DataTable, STATUS_LABEL, STATUS_RANK, StatusPill, type StatusWord } from '@/ui'

const SORTS = ['name', 'status', 'rps', 'errors', 'p99', 'health'] as const
type SortId = (typeof SORTS)[number]

const SLO_ORDER: SloStatus[] = ['breached', 'at_risk', 'warming_up', 'healthy', 'no_data']

export function serviceStatus(service: Pick<ServiceInfo, 'status'>): StatusWord {
  return service.status ?? 'no_data'
}

/** "1 at risk · 1 healthy", or "No SLO": the service's SLOs by the status the API serves. */
export function sloSummary(service: Pick<ServiceInfo, 'slo_counts'>): string {
  const counts = service.slo_counts ?? {}
  const parts = SLO_ORDER.filter(s => counts[s]).map(s => `${counts[s]} ${STATUS_LABEL[s].toLowerCase()}`)
  return parts.length ? parts.join(' · ') : 'No SLO'
}

/** The services you run (no databases or external APIs: they're on the map), worst first. */
export function ServicesList({ services, label }: { services: ServiceInfo[]; label: string }) {
  const navigate = useNavigate()
  const [params, setParams] = useSearchParams()
  const sortParam = params.get('sort') as SortId | null
  const sorting: SortingState = [
    { id: sortParam && SORTS.includes(sortParam) ? sortParam : 'status', desc: params.get('order') !== 'asc' },
  ]

  const columns = useMemo<ColumnDef<ServiceInfo, unknown>[]>(
    () => [
      {
        id: 'name',
        header: 'Service',
        accessorKey: 'name',
        meta: { primary: true },
        cell: ({ row }) => (
          <span className="inline-flex items-baseline gap-1.5">
            <b className="font-semibold text-text">{row.original.name}</b>
            {row.original.tier && <span className="text-xs text-text-3">· {row.original.tier}</span>}
          </span>
        ),
      },
      {
        id: 'status',
        header: 'Status',
        accessorFn: s => STATUS_RANK[serviceStatus(s)],
        sortDescFirst: true,
        cell: ({ row }) => {
          const status = serviceStatus(row.original)
          const since = status !== 'no_slo' ? row.original.status_since : null
          return (
            <span className="inline-flex flex-wrap items-center gap-x-2 gap-y-0.5">
              <StatusPill status={status} />
              {since && <span className="text-xs text-text-3">{formatSince(since)}</span>}
            </span>
          )
        },
      },
      {
        id: 'slos',
        header: 'SLOs',
        enableSorting: false,
        cell: ({ row }) => {
          const s = row.original
          const summary = sloSummary(s)
          const waiting = s.pending_proposals ?? 0
          if (summary !== 'No SLO' || waiting === 0) {
            return <span className={cn(summary === 'No SLO' && 'text-text-3')}>{summary}</span>
          }
          return (
            <span className="text-text-3">
              No SLO ·{' '}
              <Link to="/decisions" className="text-accent-text hover:underline">
                {waiting} {waiting === 1 ? 'proposal' : 'proposals'} waiting
              </Link>
            </span>
          )
        },
      },
      {
        id: 'rps',
        header: 'Requests',
        meta: { align: 'right' },
        accessorFn: s => s.requests_per_second ?? undefined,
        sortUndefined: 'last',
        sortDescFirst: true,
        cell: ({ row }) => formatRequests(row.original.requests_per_second, row.original.requests),
      },
      {
        id: 'errors',
        header: 'Errors',
        meta: { align: 'right' },
        accessorFn: s => s.error_rate ?? undefined,
        sortUndefined: 'last',
        sortDescFirst: true,
        cell: ({ row }) => formatPercent(row.original.error_rate),
      },
      {
        id: 'p99',
        header: 'P99',
        meta: { align: 'right' },
        accessorFn: s => s.p99_ms ?? undefined,
        sortUndefined: 'last',
        sortDescFirst: true,
        cell: ({ row }) => formatMs(row.original.p99_ms),
      },
      {
        // A neutral number: colour means SLO state only. The breakdown is on the service page.
        // No score with no requests in the range (No data), or too few to judge and none failed.
        id: 'health',
        header: 'Health',
        meta: { align: 'right' },
        accessorFn: s => s.health_score ?? undefined,
        sortUndefined: 'last',
        cell: ({ row }) => {
          const score = row.original.health_score
          if (score != null) return Math.round(score)
          return <span className="text-text-3">{row.original.requests === 0 ? STATUS_LABEL.no_data : '—'}</span>
        },
      },
    ],
    [],
  )

  return (
    <DataTable
      data={services}
      columns={columns}
      getRowId={s => s.name}
      label={label}
      onOpen={s => navigate(`/services/${encodeURIComponent(s.name)}${keepRange(params)}`)}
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
      empty="No services match these filters."
    />
  )
}

/** The time range travels with a link to a service, so its page shows the same window. */
export function keepRange(params: URLSearchParams): string {
  const keep = new URLSearchParams()
  for (const key of ['from', 'to']) {
    const value = params.get(key)
    if (value) keep.set(key, value)
  }
  const qs = keep.toString()
  return qs ? `?${qs}` : ''
}

/**
 * A service's traces. The range travels with the link, as far as Traces can look. With no
 * range chosen it's all that Traces can look at, so rows just seen on the service page,
 * which reads the newest traces however old, are still there.
 */
export function tracesLink(service: string, params: URLSearchParams, now = new Date()): string {
  const { from, to, fromUrl } = effectiveRange(params.get('from'), params.get('to'), DEFAULT_FROM, now)
  const range = fromUrl ? capRange(from, to, MAX_TRACE_RANGE_MS, now) : { from: relativeFrom(MAX_TRACE_RANGE_MS), to: NOW }
  return `/traces?${new URLSearchParams({ service, ...range })}`
}

/** A node selected on the map, in the same time range. */
export function mapLink(node: string, params: URLSearchParams): string {
  const query = new URLSearchParams({ view: 'map', node })
  for (const key of ['from', 'to']) {
    const value = params.get(key)
    if (value) query.set(key, value)
  }
  return `/services?${query}`
}
