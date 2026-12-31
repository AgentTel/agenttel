import { useMemo, useRef, useState } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import type { SortingState } from '@tanstack/react-table'
import type { SloStatusCode } from '@/api/client'
import { CreateSloDialog } from '@/components/slo/CreateSloDialog'
import { statusOf, useSloColumns } from '@/components/slo/sloColumns'
import { sloKind, sloTitle } from '@/components/slo/sloText'
import { useSloProposals, useSlos } from '@/hooks/useSlos'
import { cn } from '@/lib/utils'
import { Button, Count, DataTable, EmptyState, PageHeading, STATUS_LABEL, useWriteAccess } from '@/ui'

const ORDER: SloStatusCode[] = ['breached', 'at_risk', 'warming_up', 'healthy', 'no_data']
const SORTS = ['slo', 'status', 'budget', 'burn'] as const
type SortId = (typeof SORTS)[number]

const FIELD =
  'h-control rounded-lg border border-line-strong bg-surface px-3 text-[13px] text-text ' +
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent'
/** A select's ring sits on its edge; the search field's sits 2 px in, as Tailwind's preflight has every search field's. */
const SELECT = `${FIELD} focus-visible:outline-offset-0`

/**
 * Every SLO, worst first; filters and sort live in the URL so a link shows the same list. A link with create=1 opens
 * Create SLO, for someone who may write, with its service and operation filled in.
 */
export function Slos() {
  const navigate = useNavigate()
  const [params, setParams] = useSearchParams()
  const [creating, setCreating] = useState(false)
  // Where focus goes back when Create SLO closes: when a link opened it on arrival, nothing on the page had focus
  const createButton = useRef<HTMLButtonElement>(null)
  const canCreate = useWriteAccess().check().allowed
  const slos = useSlos({ refetchInterval: 30_000 })
  const proposals = useSloProposals({ refetchInterval: 60_000 })
  const pending = (proposals.data ?? []).filter(p => p.status === 'pending').length

  const search = params.get('q') ?? ''
  const service = params.get('service') ?? ''
  const type = params.get('type') ?? ''
  const sortParam = params.get('sort') as SortId | null
  const linked = canCreate && params.get('create') === '1'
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

  const columns = useSloColumns()

  // A close takes the link's create and operation out of the URL in its place, so neither a reload nor Back opens it
  // again. Service stays as the list's filter when an SLO is on it; one no SLO is on goes too, as a filter the Service
  // field can't show or clear would hide every row
  const closeCreate = () => {
    setCreating(false)
    const unlisted = !!service && slos.data != null && !services.includes(service)
    if (!params.has('create') && !params.has('operation') && !unlisted) return
    setParams(
      p => {
        p.delete('create')
        p.delete('operation')
        if (unlisted) p.delete('service')
        return p
      },
      { replace: true },
    )
  }

  return (
    <div className="space-y-4">
      <header className="flex flex-wrap items-start justify-between gap-x-4 gap-y-3">
        <div className="min-w-0">
          <PageHeading text="SLOs" className="text-[22px] font-semibold tracking-[-0.01em] text-text" />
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
          <Button ref={createButton} write onClick={() => setCreating(true)}>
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
          <select value={service} onChange={e => setParam('service', e.target.value)} aria-label="Service" className={SELECT}>
            <option value="">All services</option>
            {services.map(name => (
              <option key={name} value={name}>
                {name}
              </option>
            ))}
          </select>
          <select value={type} onChange={e => setParam('type', e.target.value)} aria-label="Type" className={SELECT}>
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
            : 'The SLO agent proposes an availability SLO for each of your entry operations once its requests show what target they support, and a latency SLO once it has 5 hours with requests. You can also create one by hand.'}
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

      <CreateSloDialog
        open={creating || linked}
        onClose={closeCreate}
        returnFocus={createButton}
        initial={linked ? { service: service || undefined, operation: params.get('operation') || undefined } : undefined}
      />
    </div>
  )
}
