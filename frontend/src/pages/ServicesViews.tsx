import { useMemo } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import type { ServiceInfo, TopologyNode } from '@/api/client'
import { ServiceMap } from '@/components/services/ServiceMap'
import { useTimeRange } from '@/contexts/TimeRangeContext'
import { useServices } from '@/hooks/useServices'
import { useTopology } from '@/hooks/useTopology'
import { cn } from '@/lib/utils'
import { Button, Count, EmptyState, PageHeading, STATUS_LABEL, type StatusWord } from '@/ui'
import { keepRange, serviceStatus, ServicesList } from './Services'

export type ServicesView = 'list' | 'map'

/** The URL keys only the map uses: its selected node. */
const MAP_PARAMS = ['node']
const ORDER: StatusWord[] = ['breached', 'at_risk', 'warming_up', 'healthy', 'no_slo', 'no_data']
const NEEDS_YOU: StatusWord[] = ['breached', 'at_risk']

/**
 * Services as a list or a map: one page, one set of filters, one time
 * range and one status, from the service summary. The view, filters and the map's
 * selection are kept in the URL; the list leaves it clean.
 */
export function ServicesViews() {
  const [params, setParams] = useSearchParams()
  const navigate = useNavigate()
  const { label } = useTimeRange()
  const view: ServicesView = params.get('view') === 'map' ? 'map' : 'list'
  const filter = params.get('q') ?? ''
  const attention = params.get('attention') === '1'
  const services = useServices({ refetchInterval: 30_000 })
  const topology = useTopology()

  const all = useMemo(() => services.data ?? [], [services.data])
  const visible = useMemo(() => {
    const q = filter.trim().toLowerCase()
    return (s: Pick<ServiceInfo, 'name' | 'status'>) =>
      (!attention || NEEDS_YOU.includes(serviceStatus(s))) && (!q || s.name.toLowerCase().includes(q))
  }, [filter, attention])

  const counts = useMemo(() => {
    const c: Partial<Record<StatusWord, number>> = {}
    for (const s of all) c[serviceStatus(s)] = (c[serviceStatus(s)] ?? 0) + 1
    return c
  }, [all])
  const needYou = NEEDS_YOU.reduce((n, s) => n + (counts[s] ?? 0), 0)

  const set = (key: string, value: string | null) =>
    setParams(
      p => {
        if (value) p.set(key, value)
        else p.delete(key)
        return p
      },
      { replace: true },
    )

  // Databases, queues and external APIs aren't filtered: they have no status
  const mapNodes = useMemo(
    () => (topology.data?.nodes ?? []).filter(n => (n.kind ?? 'service') !== 'service' || visible(nodeStatus(n))),
    [topology.data, visible],
  )
  const open = (name: string) => navigate(`/services/${encodeURIComponent(name)}${keepRange(params)}`)

  // The map needs both: the summary for the header and filters, the topology for the drawing
  const loading = services.isLoading || (view === 'map' && topology.isLoading)
  const failed = services.isError || (view === 'map' && topology.isError)
  const retry = () => {
    if (services.isError) void services.refetch()
    if (view === 'map' && topology.isError) void topology.refetch()
  }
  const filtering = !!filter.trim() || attention
  const matching = useMemo(() => all.filter(visible), [all, visible])
  const clearFilters = () =>
    setParams(
      p => {
        p.delete('q')
        p.delete('attention')
        return p
      },
      { replace: true },
    )

  return (
    <div className="space-y-4">
      <header className="flex flex-wrap items-start justify-between gap-x-4 gap-y-3">
        <div className="min-w-0">
          <PageHeading text="Services" className="text-[22px] font-semibold tracking-[-0.01em] text-text" />
          {all.length > 0 && (
            <p className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[13px] text-text-2">
              <b className="font-semibold text-text">
                {all.length} {all.length === 1 ? 'service' : 'services'}
              </b>
              <span aria-hidden="true" className="text-line-strong">
                |
              </span>
              {ORDER.filter(s => counts[s]).map((s, i) => (
                <span
                  key={s}
                  className={cn(s === 'breached' && 'font-semibold text-bad-text', s === 'at_risk' && 'font-semibold text-warn-text')}
                >
                  {i > 0 && <span className="mr-2 font-normal text-text-3">·</span>}
                  {counts[s]} {s === 'no_slo' ? 'with no SLO' : STATUS_LABEL[s].toLowerCase()}
                </span>
              ))}
              <span className="text-text-3">· {label.replace(/^Last/, 'last')}</span>
            </p>
          )}
        </div>
        <ViewSwitch view={view} />
      </header>

      {all.length > 0 && (
        <div role="search" className="flex flex-wrap items-center gap-2">
          <input
            type="search"
            value={filter}
            onChange={e => set('q', e.target.value || null)}
            placeholder="Filter services"
            aria-label="Filter services"
            className="h-control w-full rounded-lg border border-line-strong bg-surface px-3 text-[13px] text-text focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent sm:w-64"
          />
          <button
            type="button"
            aria-pressed={attention}
            onClick={() => set('attention', attention ? null : '1')}
            className={cn(
              'inline-flex h-control items-center gap-1.5 rounded-full border px-3 text-[13px] focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent',
              attention ? 'border-accent bg-accent-soft font-medium text-accent-text' : 'border-line-strong bg-surface text-text-2 hover:bg-surface-2',
            )}
          >
            Needs attention <Count value={needYou} />
          </button>
        </div>
      )}

      {loading ? (
        <div aria-busy="true" aria-label="Loading services" className="h-64 animate-pulse rounded-token bg-surface-2" />
      ) : failed ? (
        <EmptyState title="Couldn't load services" action={<Button onClick={retry}>Try again</Button>} />
      ) : all.length === 0 ? (
        <EmptyState
          title="No services yet"
          action={
            <Link to="/settings/connect" className="text-[13px] font-medium text-accent-text hover:underline">
              Connect your app
            </Link>
          }
        >
          Services appear here seconds after the first span arrives. Point any OpenTelemetry SDK at this server.
        </EmptyState>
      ) : filtering && matching.length === 0 ? (
        <EmptyState title="No services match these filters" action={<Button onClick={clearFilters}>Clear filters</Button>}>
          {attention ? 'Nothing is breached or at risk.' : null}
        </EmptyState>
      ) : view === 'list' ? (
        <ServicesList services={matching} label="Services" />
      ) : (
        <ServiceMap
          nodes={mapNodes}
          edges={topology.data?.edges ?? []}
          selected={params.get('node')}
          onSelect={id => set('node', id)}
          onOpen={open}
          onClearFilters={filtering ? clearFilters : undefined}
          rangeLabel={label}
        />
      )}
    </div>
  )
}

/** A map node as the filters read it: services by their status, the rest always shown. */
function nodeStatus(node: TopologyNode): Pick<ServiceInfo, 'name' | 'status'> {
  return { name: node.name, status: node.status as ServiceInfo['status'] }
}

function ViewSwitch({ view }: { view: ServicesView }) {
  const [, setParams] = useSearchParams()
  const pick = (next: ServicesView) =>
    setParams(p => {
      if (next === 'list') {
        p.delete('view')
        // The map's selection doesn't apply to the list; filters and range do
        for (const key of MAP_PARAMS) p.delete(key)
      } else p.set('view', next)
      return p
    })

  return (
    <div role="group" aria-label="View" className="inline-flex rounded-lg border border-line-strong bg-surface p-0.5">
      {(['list', 'map'] as const).map(v => (
        <button
          key={v}
          type="button"
          aria-pressed={view === v}
          onClick={() => pick(v)}
          className={cn(
            'h-[26px] rounded-md px-3 text-xs capitalize',
            'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent',
            view === v ? 'bg-accent-soft font-medium text-accent-text' : 'text-text-2 hover:text-text',
          )}
        >
          {v}
        </button>
      ))}
    </div>
  )
}
