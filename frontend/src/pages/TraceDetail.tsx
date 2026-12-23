import { useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import type { KeyboardEvent } from 'react'
import { useParams, useNavigate } from 'react-router-dom'
import { useTrace } from '../hooks/useTraces'
import { PageHeader } from '../components/PageHeader'
import { StatusBadge } from '../components/StatusBadge'
import { ChartPageSkeleton } from '../components/Spinner'
import { WaterfallChart } from '../components/WaterfallChart'
import { SpanDetailPanel } from '../components/SpanDetailPanel'
import type { SpanDetail } from '../components/SpanDetailPanel'
import type { SpanInfo, TraceSpan } from '../api/client'
import { spanIsError } from '../lib/spans'
import { formatMs } from '../lib/format'
import { takesFocus } from '../lib/focus'
import { FRONTEND_MARK, isFrontendService } from '../lib/frontend-service'
import { ChevronLeft, ArrowRight, Link as LinkIcon } from 'lucide-react'

/** A panel saying the page couldn't show the trace, in the bad status tokens. */
const BAD_PANEL = 'bg-bad-soft border border-[color-mix(in_srgb,var(--bad)_30%,transparent)]'

export function TraceDetail() {
  const { traceId } = useParams<{ traceId: string }>()
  const navigate = useNavigate()
  const trace = useTrace(traceId ?? '')
  const [selectedSpan, setSelectedSpan] = useState<SpanDetail | null>(null)
  // The span panel shows the selected span. It shares the window's right edge with the chat, one open at a time: the
  // chat opening closes it and leaves the span selected, and the chat closing with nowhere of its own to go back to
  // sends focus to the span's row, where the reader was. Its own X closes it and selects none
  const [panelOpen, setPanelOpen] = useState(false)
  const selectedRow = useRef<HTMLTableRowElement>(null)
  // All spans is a grid with one Tab stop (ARIA APG's grid pattern), held on the rows themselves, a roving tabindex: the
  // span whose row last had focus, else the first. The rows take focus, not the table with
  // aria-activedescendant, as the chat already gives focus back to the selected span's row, and the ring is the
  // row's own :focus-visible one
  const [spanInFocus, setSpanInFocus] = useState<string | null>(null)
  // A new number each time a key opens a span, 0 when a click does: the panel takes focus on its heading when a key
  // opened it
  const [keyOpens, setKeyOpens] = useState(0)
  const spanRows = useRef<HTMLTableSectionElement>(null)
  const spansHeading = useId()
  // The row with focus as the page draws again: if a refetch takes its span from the list, focus goes to the row now in
  // its place, not to the page's top
  const rowsNow = spanRows.current?.rows
  const rowInFocus = rowsNow ? Array.prototype.indexOf.call(rowsNow, document.activeElement) : -1
  useLayoutEffect(() => {
    if (rowInFocus < 0 || (document.activeElement != null && document.activeElement !== document.body)) return
    const rows = spanRows.current?.rows
    if (rows?.length) rows[Math.min(rowInFocus, rows.length - 1)]!.focus({ preventScroll: true })
  })

  if (!traceId) {
    return (
      <div className="space-y-6">
        <PageHeader title="Trace Detail" subtitle="Missing trace ID" />
        <div className={`${BAD_PANEL} rounded-lg p-6 text-center`}>
          <p className="text-sm text-bad-text">No trace ID provided in URL.</p>
          <button
            onClick={() => navigate('/traces')}
            className="mt-4 px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500"
          >
            Back to Traces
          </button>
        </div>
      </div>
    )
  }

  if (trace.isLoading) return <ChartPageSkeleton />

  if (trace.isError) {
    return (
      <div className="space-y-6">
        <PageHeader title="Trace Detail" />
        <div className={`${BAD_PANEL} rounded-lg p-6 text-center`}>
          <h3 className="text-lg font-medium text-bad-text mb-2">Failed to load trace</h3>
          <p className="text-sm text-bad-text mb-4">
            {trace.error instanceof Error ? trace.error.message : 'Unknown error'}
          </p>
          <div className="flex justify-center gap-3">
            <button
              onClick={() => trace.refetch()}
              className="px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500"
            >
              Retry
            </button>
            <button
              onClick={() => navigate('/traces')}
              className="px-4 py-2 text-sm rounded-md border border-surface-300 text-surface-700 hover:bg-surface-50"
            >
              Back to Traces
            </button>
          </div>
        </div>
      </div>
    )
  }

  const data = trace.data
  if (!data) {
    return (
      <div className="space-y-6">
        <PageHeader title="Trace Detail" />
        <div className="bg-warn-soft border border-[color-mix(in_srgb,var(--warn)_30%,transparent)] rounded-lg p-6 text-center">
          <p className="text-sm text-warn-text">Trace not found.</p>
          <button
            onClick={() => navigate('/traces')}
            className="mt-4 px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500"
          >
            Back to Traces
          </button>
        </div>
      </div>
    )
  }

  const { summary, spans } = data
  const hasErrors = summary.has_errors

  // Check for correlated backend trace via span attributes
  const correlatedTraceId = findCorrelatedBackendTraceId(spans)
  const callChain = summary.call_chain ?? []

  const spanKey = (span: TraceSpan) => span.span_id ?? span.id
  const tabStop = spans.some(span => spanKey(span) === spanInFocus) ? spanInFocus : spans[0] && spanKey(spans[0])

  // Up and Down move between rows, Home and End (Ctrl too, as the grid pattern has it) to the first and last, each row
  // drawing the ring as it takes focus; Enter or Space opens the span, as a click does
  function onRowKeyDown(e: KeyboardEvent<HTMLTableRowElement>, index: number, span: TraceSpan) {
    if (e.altKey || e.metaKey || e.shiftKey) return
    const last = spans.length - 1
    const moves: Partial<Record<string, number>> = e.ctrlKey
      ? { Home: 0, End: last }
      : { ArrowDown: Math.min(index + 1, last), ArrowUp: Math.max(index - 1, 0), Home: 0, End: last }
    const to = moves[e.key]
    if (to != null) {
      e.preventDefault()
      takesFocus(spanRows.current?.rows[to], true)
    } else if (!e.ctrlKey && (e.key === 'Enter' || e.key === ' ')) {
      e.preventDefault()
      // A key held down opens once: Enter held on the panel's X closes it, and its repeats then land on this row
      if (!e.repeat) handleSpanClick(span, true)
    }
  }

  function handleSpanClick(span: TraceSpan, byKey = false) {
    const raw = span as unknown as Record<string, unknown>
    const detail: SpanDetail = {
      span_id: span.span_id ?? span.id ?? '',
      trace_id: span.trace_id ?? traceId ?? '',
      parent_span_id: span.parent_span_id ?? null,
      service_name: span.service_name,
      operation_name: span.operation_name,
      span_kind: (span.span_kind as SpanDetail['span_kind']) || 'INTERNAL',
      start_time: span.start_time ?? '',
      end_time: span.end_time ?? '',
      duration_ms: span.duration_ms ?? 0,
      self_time_ms: span.self_time_ms,
      child_time_ms: span.child_time_ms,
      status_code: span.status_code ?? 0,
      is_error: span.is_error,
      status_message: (raw.status_message as string) ?? '',
      attributes: (span.attributes as Record<string, string | number | boolean>) ?? {},
      events: (span.events as SpanDetail['events']) ?? [],
      resource_attributes: (raw.resource_attributes as Record<string, string>) ?? {},
      links: (raw.links as SpanDetail['links']) ?? [],
    }
    setSelectedSpan(detail)
    setPanelOpen(true)
    setKeyOpens(n => (byKey ? n + 1 : 0))
  }

  return (
    <div className="space-y-6">
      {/* Header with back button */}
      <div className="flex items-start gap-4">
        <button
          onClick={() => navigate('/traces')}
          className="mt-1 p-1.5 rounded-md text-surface-400 hover:text-surface-600 hover:bg-surface-100 transition-colors"
          title="Back to Traces"
        >
          <ChevronLeft className="w-5 h-5" />
        </button>
        <PageHeader
          title="Trace Detail"
          subtitle={`Trace ${traceId}`}
        />
      </div>

      {/* Summary cards */}
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
        <SummaryCard label="Trace ID" value={traceId.slice(0, 20) + '...'} mono />
        <SummaryCard label="Total Spans" value={String(summary.span_count)} />
        <SummaryCard
          label="Duration"
          value={formatMs(summary.total_duration_ms)}
        />
        <div
          className={`rounded-lg border p-4 ${
            hasErrors
              ? 'border-[color-mix(in_srgb,var(--bad)_30%,transparent)] bg-bad-soft'
              : 'border-[color-mix(in_srgb,var(--ok)_30%,transparent)] bg-ok-soft'
          }`}
        >
          <p className="text-xs text-surface-600 mb-1">Status</p>
          <StatusBadge variant={hasErrors ? 'error' : 'success'} label={hasErrors ? 'HAS ERRORS' : 'OK'} size="md" />
        </div>
      </div>

      {/* Call chain flow direction */}
      {callChain.length > 1 && (
        <div className="bg-surface rounded-lg border border-surface-200 shadow-card p-4">
          <h3 className="text-xs text-surface-500 uppercase tracking-wider font-medium mb-3">
            Call Flow
          </h3>
          <CallChainFlow services={callChain} spans={spans} rootCauseService={summary.root_cause_service ?? undefined} />
        </div>
      )}

      {/* Correlated backend trace */}
      {correlatedTraceId && (
        <div className="bg-accent-soft border border-[color-mix(in_srgb,var(--accent)_35%,transparent)] rounded-lg p-4">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-3">
              <div className="flex items-center gap-1.5 text-accent-text">
                <LinkIcon className="w-4 h-4" />
                <span className="text-sm font-medium">Correlated Backend Trace</span>
              </div>
              <span className="font-mono text-xs text-accent-text">{correlatedTraceId.slice(0, 24)}...</span>
            </div>
            <button
              onClick={() => navigate(`/traces/${correlatedTraceId}`)}
              className="px-3 py-1.5 text-xs font-medium rounded-md bg-primary-600 text-white hover:bg-primary-500 transition-colors"
            >
              View Backend Trace
            </button>
          </div>
        </div>
      )}

      {/* Services involved */}
      {summary.services.length > 0 && (
        <div className="bg-surface rounded-lg border border-surface-200 shadow-card p-4">
          <h3 className="text-xs text-surface-500 uppercase tracking-wider font-medium mb-3">
            Services Involved ({summary.services.length})
          </h3>
          <div className="flex flex-wrap gap-2">
            {summary.services.map(svc => (
              <span
                key={svc}
                className={`inline-flex items-center gap-1.5 text-sm px-2.5 py-1 rounded-md border ${
                  isFrontendService(svc)
                    ? `${FRONTEND_MARK.chip} ${FRONTEND_MARK.edge}`
                    : 'bg-primary-50 text-primary-700 border-primary-200'
                }`}
              >
                {isFrontendService(svc) && (
                  <span className={`text-[10px] font-semibold ${FRONTEND_MARK.label} px-1 py-0.5 rounded`}>
                    FE
                  </span>
                )}
                {svc}
              </span>
            ))}
          </div>
        </div>
      )}

      {/* Waterfall chart */}
      <div className="bg-surface rounded-lg border border-surface-200 shadow-card p-4">
        <h3 className="text-xs text-surface-500 uppercase tracking-wider font-medium mb-4">
          Span Waterfall
        </h3>
        <WaterfallChart spans={spans} />
      </div>

      {/* Span details table */}
      <div className="bg-surface rounded-lg border border-surface-200 shadow-card overflow-hidden">
        <div className="px-4 py-3 border-b border-surface-200">
          <h3 id={spansHeading} className="text-xs text-surface-500 uppercase tracking-wider font-medium">
            All Spans ({spans.length})
          </h3>
        </div>
        <div className="overflow-x-auto">
          <table role="grid" aria-labelledby={spansHeading} className="w-full text-sm">
            <thead>
              <tr className="bg-surface-50 border-b border-surface-200">
                <th className="text-left px-4 py-2 text-xs font-medium text-surface-500 uppercase">Service</th>
                <th className="text-left px-4 py-2 text-xs font-medium text-surface-500 uppercase">Operation</th>
                <th className="text-left px-4 py-2 text-xs font-medium text-surface-500 uppercase">Kind</th>
                <th className="text-right px-4 py-2 text-xs font-medium text-surface-500 uppercase">Duration</th>
                <th className="text-center px-4 py-2 text-xs font-medium text-surface-500 uppercase">Status</th>
              </tr>
            </thead>
            <tbody ref={spanRows}>
              {spans.map((span, index) => {
                const isError = spanIsError(span)
                const isFE = isFrontendService(span.service_name)
                const isSelected = spanKey(span) === selectedSpan?.span_id
                return (
                  <tr
                    key={spanKey(span)}
                    ref={isSelected ? selectedRow : undefined}
                    tabIndex={spanKey(span) === tabStop ? 0 : -1}
                    aria-selected={isSelected}
                    onFocus={() => setSpanInFocus(spanKey(span))}
                    onKeyDown={e => onRowKeyDown(e, index, span)}
                    onClick={() => handleSpanClick(span)}
                    // A row with focus draws the 2px accent ring inside its edges, the app's focus ring, from the keyboard;
                    // a row a key brings into view comes in clear of the fixed top bar, as SloDetail's charts do
                    className={`border-b border-surface-100 last:border-b-0 hover:bg-surface-50 cursor-pointer scroll-mt-14 focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent ${
                      // An error span keeps its tint when it's the one selected
                      isError
                        ? 'bg-[color-mix(in_srgb,var(--bad-soft)_50%,transparent)]'
                        : isSelected ? 'bg-primary-50' : ''
                    } ${
                      // The selected span's accent edge, as the ui DataTable marks a row, so an error span shows it too. On the
                      // selected row the ring stands in for the accent edge, and the tint stays: the edge goes while the ring shows
                      isSelected
                        ? '[&>td:first-child]:shadow-[inset_2px_0_0_var(--accent)] [&:focus-visible>td:first-child]:shadow-none'
                        : ''
                    }`}
                  >
                    <td role="gridcell" className="px-4 py-2.5">
                      <div className="flex items-center gap-1.5">
                        {isFE && (
                          <span className={`text-[9px] font-semibold ${FRONTEND_MARK.label} px-1 py-0.5 rounded shrink-0`}>
                            FE
                          </span>
                        )}
                        <span className="text-surface-700">{span.service_name}</span>
                      </div>
                    </td>
                    <td role="gridcell" className="px-4 py-2.5 text-surface-700 truncate max-w-[250px]">{span.operation_name}</td>
                    <td role="gridcell" className="px-4 py-2.5 text-xs text-surface-500">{span.span_kind || 'INTERNAL'}</td>
                    <td role="gridcell" className="px-4 py-2.5 text-right font-mono text-xs">{formatMs(span.duration_ms)}</td>
                    <td role="gridcell" className="px-4 py-2.5 text-center">
                      <StatusBadge
                        variant={isError ? 'error' : 'success'}
                        label={isError ? 'ERROR' : 'OK'}
                      />
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      </div>

      <SpanDetailPanel
        span={panelOpen ? selectedSpan : null}
        onClose={() => {
          setSelectedSpan(null)
          setPanelOpen(false)
        }}
        onGiveWay={() => setPanelOpen(false)}
        // The selected span's row; with that span gone from the list (a refetch), All spans' Tab stop
        returnFocus={() => selectedRow.current ?? spanRows.current?.querySelector<HTMLElement>(':scope > tr[tabindex="0"]') ?? null}
        headingFocus={keyOpens}
        traceStartTime={spans[0]?.start_time}
      />
    </div>
  )
}

/** Find the backend trace ID correlated via AgentTel attributes. */
function findCorrelatedBackendTraceId(spans: SpanInfo[]): string | null {
  for (const span of spans) {
    if (!span.attributes || typeof span.attributes !== 'object') continue
    const backendTraceId = span.attributes['agenttel.client.correlation.backend_trace_id']
    if (typeof backendTraceId === 'string' && backendTraceId.length > 0) {
      return backendTraceId
    }
  }
  return null
}

/** Visual call chain flow showing Frontend -> Backend direction. */
function CallChainFlow({
  services,
  spans,
  rootCauseService,
}: {
  services: string[]
  spans: SpanInfo[]
  rootCauseService?: string
}) {
  // Determine which services are frontend
  const feServices = useMemo(
    () => new Set(services.filter(isFrontendService)),
    [services],
  )
  // Determine which services have errors
  const errorServices = useMemo(
    () => new Set(spans.filter(spanIsError).map(s => s.service_name)),
    [spans],
  )

  return (
    <div className="flex items-center flex-wrap gap-1">
      {services.map((svc, idx) => {
        const isFE = feServices.has(svc)
        const hasError = errorServices.has(svc)
        const isRootCause = svc === rootCauseService

        return (
          <div key={svc} className="flex items-center gap-1">
            {idx > 0 && (
              <ArrowRight className="w-4 h-4 text-surface-400 shrink-0" />
            )}
            <span
              className={`inline-flex items-center gap-1 text-xs font-medium px-2 py-1 rounded-md border ${
                isRootCause
                  ? 'bg-bad-soft text-bad-text border-[color-mix(in_srgb,var(--bad)_45%,transparent)] ring-1 ring-[color-mix(in_srgb,var(--bad)_45%,transparent)]'
                  : hasError
                  ? 'bg-bad-soft text-bad-text border-[color-mix(in_srgb,var(--bad)_30%,transparent)]'
                  : isFE
                  ? `${FRONTEND_MARK.chip} ${FRONTEND_MARK.edge}`
                  : 'bg-surface-100 text-surface-700 border-surface-200'
              }`}
            >
              {isFE && (
                <span className={`text-[8px] font-bold ${FRONTEND_MARK.label} px-0.5 rounded`}>FE</span>
              )}
              {svc}
              {isRootCause && (
                <span className="text-[8px] font-bold bg-[color-mix(in_srgb,var(--bad)_20%,var(--surface))] text-bad-text px-0.5 rounded ml-0.5">ROOT CAUSE</span>
              )}
            </span>
          </div>
        )
      })}
    </div>
  )
}

function SummaryCard({ label, value, mono }: { label: string; value: string; mono?: boolean }) {
  return (
    <div className="rounded-lg border border-surface-200 bg-surface p-4">
      <p className="text-xs text-surface-600 mb-1">{label}</p>
      <p className={`text-lg font-semibold text-surface-800 ${mono ? 'font-mono text-sm break-all' : ''}`}>{value}</p>
    </div>
  )
}
