import { useState, useMemo, useEffect, useCallback, useId, useRef, type ReactNode } from 'react'
import { Link, useNavigate, useSearchParams } from 'react-router-dom'
import { tracePollMs, useTraces, useSlowTraces, useErrorTraces } from '../hooks/useTraces'
import { useServices } from '../hooks/useServices'
import { useMediaQuery } from '../hooks/useMediaQuery'
import { PageHeader } from '../components/PageHeader'
import { EmptyState } from '../components/EmptyState'
import { StatusBadge } from '../components/StatusBadge'
import { TablePageSkeleton } from '../components/Spinner'
import { useTableKeyboardNav } from '../hooks/useTableKeyboardNav'
import { useTimeRangeDefault } from '../contexts/TimeRangeContext'
import { DEFAULT_FROM, MAX_TRACE_RANGE_MS, pagePreset, type PagePreset } from '../lib/time-range'
import { timeAgo } from '../utils'
import type { TraceSummary, SpanInfo } from '../api/client'
import { spanIsError } from '../lib/spans'
import { formatMs } from '../lib/format'
import { FRONTEND_MARK, isFrontendService } from '../lib/frontend-service'
import { filtersSpans, readTracesView, writeTracesView, type TracesEntry, type TracesTab } from '../lib/traces-url'
import {
  TRACES_CLEAR_OPERATION,
  TRACES_CLEAR_SERVED_ONLY,
  TRACES_OPERATION,
  TRACES_SERVED_ONLY,
  tracesFromOperation,
} from '../lib/drillWords'
import { ArrowRight, AlertTriangle, Search, X } from 'lucide-react'

const ROWS_PER_PAGE = 30

/** Tailwind's sm: from there up All Traces is a table; below it each trace is a stacked row. */
const SM_UP = '(min-width: 640px)'

/** Raw spans are kept 7 days and the server looks up no more than that, so no longer choices. */
const TRACE_PRESETS: PagePreset[] = ['now-15m', 'now-1h', 'now-6h', 'now-24h', 'now-7d'].map(from => pagePreset(from))

export function Traces() {
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  // The tab and filters the URL opened the page on; from then on they're the page's, and it writes them back
  const [opened] = useState(() => readTracesView(searchParams))
  const [activeTab, setActiveTab] = useState<TracesTab>(opened.tab)

  // Filter state
  const [serviceName, setServiceName] = useState<string>(opened.service)
  // Open in Traces narrows the slow and errors tabs to what an SLO counts: one operation, and the requests it served
  const [operation, setOperation] = useState<string>(opened.operation)
  const [entry, setEntry] = useState<TracesEntry | null>(opened.entry)
  const [traceIdSearch, setTraceIdSearch] = useState<string>(opened.traceId)
  const [minDuration, setMinDuration] = useState<number>(opened.minDuration)
  const [limit, setLimit] = useState<number>(50)
  const serviceSelect = useRef<HTMLSelectElement>(null)

  // Pagination
  const [page, setPage] = useState(0)

  // The top bar's range, in the URL
  const { from, to, start, end, live, label: rangeLabel } = useTimeRangeDefault(DEFAULT_FROM, {
    presets: TRACE_PRESETS,
    maxRangeMs: MAX_TRACE_RANGE_MS,
  })
  const filters = { service_name: serviceName || undefined, from, to }
  // Only the span tabs filter by operation and entry span: All Traces lists whole traces
  const spanFilters = { ...filters, operation: operation || undefined, entry: entry ?? undefined }
  const pollMs = tracePollMs(end.getTime() - start.getTime(), live)

  // Fetch services for the dropdown
  const services = useServices()
  const serviceNames = useMemo(
    () => (services.data ?? []).map(s => s.name).sort(),
    [services.data],
  )

  // Data hooks
  const allTraces = useTraces({ ...filters, limit }, { active: activeTab === 'all', pollMs })
  const slowTraces = useSlowTraces(minDuration, spanFilters, { active: activeTab === 'slow', pollMs })
  const errorTraces = useErrorTraces(spanFilters, { active: activeTab === 'errors', pollMs })

  // Select data based on active tab
  const activeQuery = activeTab === 'all' ? allTraces : activeTab === 'slow' ? slowTraces : errorTraces

  // Reset page on tab/filter change
  useEffect(() => { setPage(0) }, [activeTab, serviceName, operation, entry, traceIdSearch, minDuration, from, to])

  // Sync state to URL params. The range isn't this page's state: it stays as the URL has it.
  useEffect(() => {
    setSearchParams(current => {
      const params = new URLSearchParams()
      for (const key of ['from', 'to']) {
        const value = current.get(key)
        if (value) params.set(key, value)
      }
      return writeTracesView(params, {
        tab: activeTab,
        service: serviceName,
        operation,
        entry,
        traceId: traceIdSearch,
        minDuration,
      })
    }, { replace: true })
  }, [activeTab, serviceName, operation, entry, traceIdSearch, minDuration, setSearchParams])

  // A filter taken off leaves focus on the field before it, rather than on the page
  const clearOperation = () => {
    setOperation('')
    serviceSelect.current?.focus()
  }
  const clearEntry = () => {
    setEntry(null)
    serviceSelect.current?.focus()
  }

  // A poll that fails keeps what the list last answered, and says so
  const failed = activeQuery.isError && activeQuery.data === undefined
  const couldntRefresh = activeQuery.isError && activeQuery.data !== undefined
  const errorText = activeQuery.error instanceof Error ? activeQuery.error.message : 'Unknown error'

  // While the operation filter is on, nothing found is the operation's, not the whole service's: the lines name it
  const operationOn = filtersSpans(activeTab) && operation !== ''
  const scope = serviceName ? (operationOn ? tracesFromOperation(operation, serviceName) : `from ${serviceName}`) : ''
  const inScope = `${scope ? `${scope} ` : ''}in this range: ${rangeLabel}.`

  const tabs: { key: TracesTab; label: string; count?: number }[] = [
    { key: 'all', label: 'All Traces', count: allTraces.data?.length },
    { key: 'slow', label: 'Slow Traces', count: slowTraces.data?.length },
    { key: 'errors', label: 'Error Traces', count: errorTraces.data?.length },
  ]

  return (
    <div className="space-y-6">
      <PageHeader
        title="Traces"
        subtitle="Distributed traces from your services"
      />

      {/* Tab bar */}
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
              {tab.count !== undefined && tab.count > 0 && (
                <span className={`ml-1.5 text-[10px] px-1.5 py-0.5 rounded-full ${
                  activeTab === tab.key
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

      {/* Filters */}
      <div className="flex flex-wrap items-end gap-4 bg-surface rounded-lg border border-surface-200 shadow-card p-4">
        <div className="flex flex-col gap-1">
          <label className="text-xs text-surface-500 font-medium">Search</label>
          <div className="relative">
            <Search className="w-4 h-4 absolute left-2.5 top-1/2 -translate-y-1/2 text-surface-400" />
            <input
              type="text"
              value={traceIdSearch}
              onChange={e => setTraceIdSearch(e.target.value)}
              placeholder="Filter by trace ID..."
              aria-label="Search traces"
              className="bg-surface-50 border border-surface-200 rounded-md pl-8 pr-3 py-1.5 text-sm text-surface-700 min-w-[220px]"
            />
          </div>
        </div>
        <div className="flex flex-col gap-1">
          <label className="text-xs text-surface-500 font-medium">Service</label>
          <select
            ref={serviceSelect}
            value={serviceName}
            onChange={e => {
              setServiceName(e.target.value)
              // An operation is one service's: another service's list doesn't keep it
              setOperation('')
            }}
            className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 min-w-[180px]"
          >
            <option value="">All services</option>
            {serviceNames.map(name => (
              <option key={name} value={name}>{name}</option>
            ))}
          </select>
        </div>

        {operationOn && (
          <RemovableFilter label={TRACES_OPERATION} removeLabel={TRACES_CLEAR_OPERATION} onRemove={clearOperation}>
            {operation}
          </RemovableFilter>
        )}

        {filtersSpans(activeTab) && entry && (
          <RemovableFilter removeLabel={TRACES_CLEAR_SERVED_ONLY} onRemove={clearEntry}>
            {TRACES_SERVED_ONLY}
          </RemovableFilter>
        )}

        {activeTab === 'slow' && (
          <div className="flex flex-col gap-1">
            <label className="text-xs text-surface-500 font-medium">
              Min Duration: {formatMs(minDuration)}
            </label>
            <input
              type="range"
              min={100}
              max={10000}
              step={100}
              value={minDuration}
              onChange={e => setMinDuration(Number(e.target.value))}
              className="w-48 h-2 accent-primary-600"
            />
          </div>
        )}

        {activeTab === 'all' && (
          <div className="flex flex-col gap-1">
            <label className="text-xs text-surface-500 font-medium">Limit</label>
            <input
              type="number"
              min={1}
              max={500}
              value={limit}
              onChange={e => setLimit(Math.max(1, Math.min(500, Number(e.target.value))))}
              className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 w-24"
            />
          </div>
        )}
      </div>

      {/* Content */}
      {activeQuery.isLoading && <TablePageSkeleton rows={8} cols={6} />}

      {failed && (
        <div className="bg-bad-soft border border-[color-mix(in_srgb,var(--bad)_30%,transparent)] rounded-lg p-6 text-center">
          <h3 className="text-lg font-medium text-bad-text mb-2">Failed to load traces</h3>
          <p className="text-sm text-bad-text mb-4">
            {errorText}
          </p>
          <button
            onClick={() => activeQuery.refetch()}
            className="px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500"
          >
            Retry
          </button>
        </div>
      )}

      {couldntRefresh && (
        <p role="status" className="text-sm text-surface-500">
          Couldn&apos;t refresh, showing the last list: {errorText}
        </p>
      )}

      {!activeQuery.isLoading && !failed && activeQuery.data?.length === 0 && (
        <EmptyState
          icon="services"
          title={
            activeTab === 'all'
              ? 'No traces found'
              : activeTab === 'slow'
              ? 'No slow traces found'
              : 'No error traces found'
          }
          description={
            activeTab === 'all'
              ? `Nothing ${inScope} Try a longer range. Traces appear when your services send span data.`
              : activeTab === 'slow'
              ? `Nothing over ${formatMs(minDuration)} ${inScope} Try a longer range or a lower threshold.`
              : `No error spans ${inScope} Try a longer range.`
          }
        />
      )}

      {!activeQuery.isLoading && !failed && activeQuery.data && activeQuery.data.length > 0 && (
        activeTab === 'all'
          ? <TraceTable
              traces={activeQuery.data as TraceSummary[]}
              traceIdSearch={traceIdSearch}
              page={page}
              onPageChange={setPage}
              onSelect={id => navigate(`/traces/${id}`)}
            />
          : <SpanTable
              spans={activeQuery.data as SpanInfo[]}
              traceIdSearch={traceIdSearch}
              page={page}
              onPageChange={setPage}
              onSelect={span => navigate(`/traces/${span.trace_id}`)}
            />
      )}
    </div>
  )
}

/**
 * A filter the page was opened with and has no control for, as it applies, with a button that takes it off,
 * named for screen readers and on hover by the same words: Open in Traces brings an SLO's operation, and its
 * served requests. A chip in the accent's soft fill, as tall as the controls beside it. Its × answers a hover as
 * every control does: at full opacity, on a fill a step stronger than the chip's (--accent-soft-hover). With keyboard
 * focus it's at full opacity too, its ring the design system's, 2 px of accent 2 px off it, never faded with it.
 */
function RemovableFilter({ label, removeLabel, onRemove, children }: {
  label?: string; removeLabel: string; onRemove: () => void; children: string
}) {
  const labelId = useId()
  return (
    <div className="flex flex-col gap-1" role={label ? 'group' : undefined} aria-labelledby={label ? labelId : undefined}>
      {label && <span id={labelId} className="text-xs text-surface-500 font-medium">{label}</span>}
      <div className="flex max-w-[320px] items-center gap-2 rounded-[7px] border border-transparent bg-accent-soft py-1.5 pl-[11px] pr-1.5 text-[13px] font-medium leading-5 text-accent-text">
        <span className="truncate" title={children}>{children}</span>
        <button
          type="button"
          onClick={onRemove}
          aria-label={removeLabel}
          title={removeLabel}
          className="grid h-5 w-5 shrink-0 place-items-center rounded-[5px] opacity-[.85] transition-colors hover:bg-accent-soft-hover hover:opacity-100 focus-visible:opacity-100 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
        >
          <X className="w-3.5 h-3.5" aria-hidden="true" />
        </button>
      </div>
    </div>
  )
}

/** Arrow icon for call chain visualization. */
function ChainArrow() {
  return (
    <ArrowRight className="w-3.5 h-3.5 text-surface-400 shrink-0 mx-0.5" />
  )
}

/** Visual call chain showing service flow as arrows. */
function CallChain({ services, rootCauseService }: { services: string[]; rootCauseService?: string | null }) {
  if (services.length === 0) return <span className="text-surface-400 text-xs">--</span>

  return (
    <div className="flex items-center flex-wrap gap-0">
      {services.map((svc, idx) => {
        const isFE = isFrontendService(svc)
        const isRootCause = svc === rootCauseService

        return (
          <div key={`${svc}-${idx}`} className="flex items-center">
            {idx > 0 && <ChainArrow />}
            <span
              className={`inline-flex items-center gap-0.5 text-[11px] font-medium px-1.5 py-0.5 rounded ${
                isRootCause
                  ? 'bg-bad-soft text-bad-text ring-1 ring-[color-mix(in_srgb,var(--bad)_45%,transparent)]'
                  : isFE
                  ? FRONTEND_MARK.chip
                  : 'bg-surface-100 text-surface-600'
              }`}
            >
              {isFE && (
                <span className={`text-[8px] font-bold ${FRONTEND_MARK.text}`}>FE</span>
              )}
              {svc}
            </span>
          </div>
        )
      })}
    </div>
  )
}

/** The services a trace went through, in order: its call chain, else the services it lists. */
function traceChain(trace: TraceSummary): string[] {
  const callChain = trace.call_chain ?? []
  if (callChain.length > 0) return callChain
  if (typeof trace.services === 'string') return trace.services.split(',').map(s => s.trim()).filter(Boolean)
  return Array.isArray(trace.services) ? trace.services : []
}

/**
 * The service an error trace's failure started in. In a stacked row it `wraps`: it may shrink below its name's width
 * and wrap inside itself, so a name wider than the line stays beside its dot. A name with no break point at all may
 * break anywhere (a hyphen still breaks first), so it wraps rather than running past the row. Only the name gives
 * way: the icon keeps its size, since an SVG may otherwise shrink as a flex item, down to nothing.
 */
function RootCauseBadge({ service, wraps = false }: { service: string; wraps?: boolean }) {
  return (
    <span className={`inline-flex items-center gap-1 text-xs font-medium text-bad-text bg-bad-soft px-2 py-0.5 rounded border border-[color-mix(in_srgb,var(--bad)_30%,transparent)]${wraps ? ' min-w-0 whitespace-normal [overflow-wrap:anywhere]' : ''}`}>
      <AlertTriangle className={`w-3 h-3${wraps ? ' shrink-0' : ''}`} />
      {service}
    </span>
  )
}

/**
 * One of a stacked row's facts after the first, with the " · " before it. The dot is seen, not read out; the spaces
 * stay outside it, so the words either side are read apart. Dot and fact are one flex row that never wraps, no wider
 * than the line: a line that wraps breaks between facts, so it starts with its dot, and no dot is left alone at the
 * end of a line. A fact wider than the whole line (a long root cause) shrinks and wraps inside itself instead. A flex
 * row drops a bare space, so the space after the dot is an item of its own.
 */
function Fact({ children }: { children: ReactNode }) {
  return (
    <>
      {' '}
      <span className="inline-flex max-w-full items-baseline whitespace-nowrap">
        <span aria-hidden="true">·</span>
        <span className="whitespace-pre"> </span>
        {children}
      </span>
    </>
  )
}

/**
 * All Traces under sm: each trace a stacked row (trace ID and duration, then the call chain, then status, root cause
 * on errors, spans and time ago), with no column headers. A list of links rather than restyled table cells, so a
 * screen reader hears a list of rows in the order they're seen, and each row is one Tab stop that Enter opens.
 */
function TraceRows({ traces }: { traces: TraceSummary[] }) {
  return (
    <div className="bg-surface rounded-lg border border-surface-200 shadow-card overflow-hidden">
      {traces.length === 0 ? (
        <p className="px-4 py-8 text-center text-sm text-surface-500">No traces match the search filter.</p>
      ) : (
        // role="list": Safari drops a list's semantics once its bullets are styled away
        <ul role="list" className="divide-y divide-line">
          {traces.map(trace => {
            const hasError = (trace.has_error ?? 0) > 0  // 0 or 1 from the API
            const rootCause = trace.root_cause_service
            return (
              <li key={trace.trace_id}>
                <Link
                  to={`/traces/${trace.trace_id}`}
                  className="block px-3.5 py-2.5 hover:bg-surface-2 transition-colors focus-visible:rounded-lg focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent"
                >
                  <div className="flex items-baseline gap-2.5">
                    <span className="font-mono text-xs text-primary-600">{trace.trace_id.slice(0, 16)}...</span>
                    <span className="ml-auto font-mono text-xs tabular-nums">{formatMs(trace.root_duration_ms)}</span>
                  </div>
                  <div className="mt-1 mb-[3px]">
                    <CallChain services={traceChain(trace)} rootCauseService={rootCause} />
                  </div>
                  <div className="text-xs text-text-3">
                    <StatusBadge variant={hasError ? 'error' : 'success'} label={hasError ? 'ERROR' : 'OK'} />
                    {hasError && rootCause && <Fact><RootCauseBadge service={rootCause} wraps /></Fact>}
                    <Fact>{trace.span_count} span{trace.span_count !== 1 ? 's' : ''}</Fact>
                    {trace.start_time && <Fact>{timeAgo(trace.start_time)}</Fact>}
                  </div>
                </Link>
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}

/** Shared pagination component — always shows count, nav buttons only when multi-page */
function Pagination({ page, totalPages, totalItems, label, onPageChange }: {
  page: number; totalPages: number; totalItems: number; label: string; onPageChange: (p: number) => void
}) {
  if (totalItems === 0) return null
  return (
    <div className="flex items-center justify-between mt-4">
      <p className="text-sm text-surface-500">
        Showing {page * ROWS_PER_PAGE + 1}&ndash;{Math.min((page + 1) * ROWS_PER_PAGE, totalItems)} of {totalItems} {label}
      </p>
      {totalPages > 1 && (
        <div className="flex items-center gap-2">
          <button
            onClick={() => onPageChange(Math.max(0, page - 1))}
            disabled={page === 0}
            className="px-3 py-1.5 text-sm font-medium rounded-md border border-surface-200 text-surface-700 bg-surface hover:bg-surface-50 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
          >
            Previous
          </button>
          <span className="text-sm text-surface-500">Page {page + 1} of {totalPages}</span>
          <button
            onClick={() => onPageChange(Math.min(totalPages - 1, page + 1))}
            disabled={page >= totalPages - 1}
            className="px-3 py-1.5 text-sm font-medium rounded-md border border-surface-200 text-surface-700 bg-surface hover:bg-surface-50 disabled:opacity-40 disabled:cursor-not-allowed transition-all"
          >
            Next
          </button>
        </div>
      )}
    </div>
  )
}

/** Table for the "All Traces" tab showing aggregated trace rows. */
function TraceTable({ traces, traceIdSearch, page, onPageChange, onSelect }: {
  traces: TraceSummary[]; traceIdSearch: string; page: number; onPageChange: (p: number) => void; onSelect: (traceId: string) => void
}) {
  const filtered = useMemo(() => {
    if (!traceIdSearch) return traces
    const q = traceIdSearch.toLowerCase()
    return traces.filter(t => t.trace_id.toLowerCase().includes(q))
  }, [traces, traceIdSearch])

  const totalPages = Math.ceil(filtered.length / ROWS_PER_PAGE)
  const paginated = filtered.slice(page * ROWS_PER_PAGE, (page + 1) * ROWS_PER_PAGE)

  const handleEnter = useCallback(
    (index: number) => {
      const trace = paginated[index]
      if (trace) onSelect(trace.trace_id)
    },
    [paginated, onSelect],
  )

  const { tableProps: kbTableProps, getRowProps: kbGetRowProps } = useTableKeyboardNav({
    rowCount: paginated.length,
    onEnter: handleEnter,
  })
  const smUp = useMediaQuery(SM_UP)
  const pagination = (
    <Pagination page={page} totalPages={totalPages} totalItems={filtered.length} label="traces" onPageChange={onPageChange} />
  )

  if (!smUp) {
    return (
      <>
        <TraceRows traces={paginated} />
        {pagination}
      </>
    )
  }

  return (
    <>
      <div className="bg-surface rounded-lg border border-surface-200 shadow-card overflow-hidden" {...kbTableProps} ref={kbTableProps.ref as React.RefObject<HTMLDivElement>}>
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="bg-surface-50 border-b border-surface-200">
                <th className="text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Trace ID</th>
                <th className="text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Call Chain</th>
                <th className="text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Spans</th>
                <th className="text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Duration</th>
                <th className="text-center px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Status</th>
                <th className="text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Root Cause</th>
                <th className="text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Time</th>
              </tr>
            </thead>
            <tbody>
              {paginated.map((trace, idx) => {
                const hasError = (trace.has_error ?? 0) > 0  // 0 or 1 from the API
                const rootCause = trace.root_cause_service
                const displayChain = traceChain(trace)

                const rowProps = kbGetRowProps(idx)
                return (
                  <tr
                    key={trace.trace_id}
                    {...rowProps}
                    onClick={() => onSelect(trace.trace_id)}
                    className={`border-b border-surface-100 last:border-b-0 hover:bg-surface-50 cursor-pointer transition-colors ${rowProps.className}`}
                  >
                    <td className="px-4 py-3">
                      <span className="font-mono text-xs text-primary-600">{trace.trace_id.slice(0, 16)}...</span>
                    </td>
                    <td className="px-4 py-3">
                      <CallChain services={displayChain} rootCauseService={rootCause} />
                    </td>
                    <td className="px-4 py-3 text-right text-surface-700">
                      {trace.span_count}
                    </td>
                    <td className="px-4 py-3 text-right font-mono text-xs">
                      {formatMs(trace.root_duration_ms)}
                    </td>
                    <td className="px-4 py-3 text-center">
                      <StatusBadge
                        variant={hasError ? 'error' : 'success'}
                        label={hasError ? 'ERROR' : 'OK'}
                      />
                    </td>
                    <td className="px-4 py-3">
                      {hasError && rootCause ? (
                        <RootCauseBadge service={rootCause} />
                      ) : (
                        <span className="text-xs text-surface-400">--</span>
                      )}
                    </td>
                    <td className="px-4 py-3 text-right text-xs text-surface-500">
                      {trace.start_time ? timeAgo(trace.start_time) : '--'}
                    </td>
                  </tr>
                )
              })}
              {paginated.length === 0 && (
                <tr>
                  <td colSpan={7} className="px-4 py-8 text-center text-sm text-surface-500">
                    No traces match the search filter.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
      {pagination}
    </>
  )
}

/** Table for "Slow Traces" and "Error Traces" tabs, which return individual span records. */
function SpanTable({ spans, traceIdSearch, page, onPageChange, onSelect }: {
  spans: SpanInfo[]; traceIdSearch: string; page: number; onPageChange: (p: number) => void; onSelect: (span: SpanInfo) => void
}) {
  const filtered = useMemo(() => {
    if (!traceIdSearch) return spans
    const q = traceIdSearch.toLowerCase()
    return spans.filter(s => (s.trace_id || '').toLowerCase().includes(q))
  }, [spans, traceIdSearch])

  const totalPages = Math.ceil(filtered.length / ROWS_PER_PAGE)
  const paginated = filtered.slice(page * ROWS_PER_PAGE, (page + 1) * ROWS_PER_PAGE)

  const handleEnter = useCallback(
    (index: number) => {
      const span = paginated[index]
      if (span) onSelect(span)
    },
    [paginated, onSelect],
  )

  const { tableProps: kbTableProps, getRowProps: kbGetRowProps } = useTableKeyboardNav({
    rowCount: paginated.length,
    onEnter: handleEnter,
  })

  return (
    <>
      <div className="bg-surface rounded-lg border border-surface-200 shadow-card overflow-hidden" {...kbTableProps} ref={kbTableProps.ref as React.RefObject<HTMLDivElement>}>
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="bg-surface-50 border-b border-surface-200">
                <th className="text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Trace ID</th>
                <th className="text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Service</th>
                <th className="text-left px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Operation</th>
                <th className="text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Duration</th>
                <th className="text-center px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Status</th>
                <th className="text-right px-4 py-2.5 text-xs font-medium text-surface-500 uppercase tracking-wider">Time</th>
              </tr>
            </thead>
            <tbody>
              {paginated.map((span, idx) => {
                const isError = spanIsError(span)
                const rowProps = kbGetRowProps(idx)
                return (
                  <tr
                    key={span.id ?? span.span_id}
                    {...rowProps}
                    onClick={() => onSelect(span)}
                    className={`border-b border-surface-100 last:border-b-0 hover:bg-surface-50 cursor-pointer transition-colors ${
                      isError ? 'bg-[color-mix(in_srgb,var(--bad-soft)_30%,transparent)]' : ''
                    } ${rowProps.className}`}
                  >
                    <td className="px-4 py-3">
                      <span className="font-mono text-xs text-primary-600">{(span.trace_id || '').slice(0, 16)}...</span>
                    </td>
                    <td className="px-4 py-3">
                      <div className="flex items-center gap-1">
                        {isFrontendService(span.service_name) && (
                          <span className={`text-[8px] font-bold ${FRONTEND_MARK.label} px-0.5 rounded`}>FE</span>
                        )}
                        <span className="text-surface-700">{span.service_name}</span>
                      </div>
                    </td>
                    <td className="px-4 py-3 text-surface-700 truncate max-w-[200px]">{span.operation_name}</td>
                    <td className="px-4 py-3 text-right font-mono text-xs">
                      {formatMs(span.duration_ms)}
                    </td>
                    <td className="px-4 py-3 text-center">
                      <StatusBadge
                        variant={isError ? 'error' : 'success'}
                        label={isError ? 'ERROR' : 'OK'}
                      />
                    </td>
                    <td className="px-4 py-3 text-right text-xs text-surface-500">
                      {span.recorded_at ? timeAgo(span.recorded_at) : span.start_time ? timeAgo(span.start_time) : '--'}
                    </td>
                  </tr>
                )
              })}
              {paginated.length === 0 && (
                <tr>
                  <td colSpan={6} className="px-4 py-8 text-center text-sm text-surface-500">
                    No spans match the search filter.
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
      <Pagination page={page} totalPages={totalPages} totalItems={filtered.length} label="spans" onPageChange={onPageChange} />
    </>
  )
}
