import { useMemo, useState } from 'react'
import { useParams, useNavigate } from 'react-router-dom'
import { useTrace } from '../hooks/useTraces'
import { PageHeader } from '../components/PageHeader'
import { StatusBadge } from '../components/StatusBadge'
import { ChartPageSkeleton } from '../components/Spinner'
import { WaterfallChart } from '../components/WaterfallChart'
import { SpanDetailPanel } from '../components/SpanDetailPanel'
import type { SpanDetail } from '../components/SpanDetailPanel'
import type { SpanInfo } from '../api/client'
import { spanIsError } from '../lib/spans'
import { ChevronLeft, ArrowRight, Link as LinkIcon } from 'lucide-react'

export function TraceDetail() {
  const { traceId } = useParams<{ traceId: string }>()
  const navigate = useNavigate()
  const trace = useTrace(traceId ?? '')
  const [selectedSpan, setSelectedSpan] = useState<SpanDetail | null>(null)

  if (!traceId) {
    return (
      <div className="space-y-6">
        <PageHeader title="Trace Detail" subtitle="Missing trace ID" />
        <div className="bg-red-50 border border-red-200 rounded-lg p-6 text-center">
          <p className="text-sm text-red-600">No trace ID provided in URL.</p>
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
        <div className="bg-red-50 border border-red-200 rounded-lg p-6 text-center">
          <h3 className="text-lg font-medium text-red-800 mb-2">Failed to load trace</h3>
          <p className="text-sm text-red-600 mb-4">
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
        <div className="bg-amber-50 border border-amber-200 rounded-lg p-6 text-center">
          <p className="text-sm text-amber-700">Trace not found.</p>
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

  function handleSpanClick(span: SpanInfo) {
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
      status_code: span.status_code ?? 0,
      is_error: span.is_error,
      status_message: (raw.status_message as string) ?? '',
      attributes: (span.attributes as Record<string, string | number | boolean>) ?? {},
      events: (span.events as SpanDetail['events']) ?? [],
      resource_attributes: (raw.resource_attributes as Record<string, string>) ?? {},
      links: (raw.links as SpanDetail['links']) ?? [],
    }
    setSelectedSpan(detail)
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
          value={formatDuration(summary.total_duration_ms)}
        />
        <div className={`rounded-lg border p-4 ${hasErrors ? 'border-red-200 bg-red-50' : 'border-green-200 bg-green-50'}`}>
          <p className="text-xs text-surface-600 mb-1">Status</p>
          <StatusBadge variant={hasErrors ? 'error' : 'success'} label={hasErrors ? 'HAS ERRORS' : 'OK'} size="md" />
        </div>
      </div>

      {/* Call chain flow direction */}
      {callChain.length > 1 && (
        <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-4">
          <h3 className="text-xs text-surface-500 uppercase tracking-wider font-medium mb-3">
            Call Flow
          </h3>
          <CallChainFlow services={callChain} spans={spans} rootCauseService={summary.root_cause_service ?? undefined} />
        </div>
      )}

      {/* Correlated backend trace */}
      {correlatedTraceId && (
        <div className="bg-indigo-50 border border-indigo-200 rounded-lg p-4">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-3">
              <div className="flex items-center gap-1.5 text-indigo-700">
                <LinkIcon className="w-4 h-4" />
                <span className="text-sm font-medium">Correlated Backend Trace</span>
              </div>
              <span className="font-mono text-xs text-indigo-600">{correlatedTraceId.slice(0, 24)}...</span>
            </div>
            <button
              onClick={() => navigate(`/traces/${correlatedTraceId}`)}
              className="px-3 py-1.5 text-xs font-medium rounded-md bg-indigo-600 text-white hover:bg-indigo-500 transition-colors"
            >
              View Backend Trace
            </button>
          </div>
        </div>
      )}

      {/* Services involved */}
      {summary.services.length > 0 && (
        <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-4">
          <h3 className="text-xs text-surface-500 uppercase tracking-wider font-medium mb-3">
            Services Involved ({summary.services.length})
          </h3>
          <div className="flex flex-wrap gap-2">
            {summary.services.map(svc => (
              <span
                key={svc}
                className={`inline-flex items-center gap-1.5 text-sm px-2.5 py-1 rounded-md border ${
                  isFrontendService(svc)
                    ? 'bg-violet-50 text-violet-700 border-violet-200'
                    : 'bg-primary-50 text-primary-700 border-primary-200'
                }`}
              >
                {isFrontendService(svc) && (
                  <span className="text-[10px] font-semibold bg-violet-200 text-violet-800 px-1 py-0.5 rounded">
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
      <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-4">
        <h3 className="text-xs text-surface-500 uppercase tracking-wider font-medium mb-4">
          Span Waterfall
        </h3>
        <WaterfallChart spans={spans} />
      </div>

      {/* Span details table */}
      <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card overflow-hidden">
        <div className="px-4 py-3 border-b border-surface-200">
          <h3 className="text-xs text-surface-500 uppercase tracking-wider font-medium">
            All Spans ({spans.length})
          </h3>
        </div>
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <thead>
              <tr className="bg-surface-50 border-b border-surface-200">
                <th className="text-left px-4 py-2 text-xs font-medium text-surface-500 uppercase">Service</th>
                <th className="text-left px-4 py-2 text-xs font-medium text-surface-500 uppercase">Operation</th>
                <th className="text-left px-4 py-2 text-xs font-medium text-surface-500 uppercase">Kind</th>
                <th className="text-right px-4 py-2 text-xs font-medium text-surface-500 uppercase">Duration</th>
                <th className="text-center px-4 py-2 text-xs font-medium text-surface-500 uppercase">Status</th>
              </tr>
            </thead>
            <tbody>
              {spans.map(span => {
                const isError = spanIsError(span)
                const isFE = isFrontendService(span.service_name)
                return (
                  <tr
                    key={span.span_id ?? span.id}
                    onClick={() => handleSpanClick(span)}
                    className={`border-b border-surface-100 last:border-b-0 hover:bg-surface-50 cursor-pointer ${
                      isError ? 'bg-red-50/50' : ''
                    } ${(span.span_id ?? span.id) === selectedSpan?.span_id ? 'bg-primary-50' : ''}`}
                  >
                    <td className="px-4 py-2.5">
                      <div className="flex items-center gap-1.5">
                        {isFE && (
                          <span className="text-[9px] font-semibold bg-violet-200 text-violet-800 px-1 py-0.5 rounded shrink-0">
                            FE
                          </span>
                        )}
                        <span className="text-surface-700">{span.service_name}</span>
                      </div>
                    </td>
                    <td className="px-4 py-2.5 text-surface-700 truncate max-w-[250px]">{span.operation_name}</td>
                    <td className="px-4 py-2.5 text-xs text-surface-500">{span.span_kind || 'INTERNAL'}</td>
                    <td className="px-4 py-2.5 text-right font-mono text-xs">{formatDuration(span.duration_ms || 0)}</td>
                    <td className="px-4 py-2.5 text-center">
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
        span={selectedSpan}
        onClose={() => setSelectedSpan(null)}
        traceStartTime={spans[0]?.start_time}
      />
    </div>
  )
}

/** Check if a service name represents a frontend/browser service. */
function isFrontendService(serviceName: string): boolean {
  return serviceName.endsWith('-web') || serviceName.endsWith('-frontend') || serviceName.endsWith('-browser')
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
                  ? 'bg-red-100 text-red-800 border-red-300 ring-1 ring-red-300'
                  : hasError
                  ? 'bg-red-50 text-red-700 border-red-200'
                  : isFE
                  ? 'bg-violet-50 text-violet-700 border-violet-200'
                  : 'bg-surface-100 text-surface-700 border-surface-200'
              }`}
            >
              {isFE && (
                <span className="text-[8px] font-bold bg-violet-200 text-violet-800 px-0.5 rounded">FE</span>
              )}
              {svc}
              {isRootCause && (
                <span className="text-[8px] font-bold bg-red-200 text-red-800 px-0.5 rounded ml-0.5">ROOT CAUSE</span>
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
    <div className="rounded-lg border border-surface-200 bg-[var(--color-card-bg,#ffffff)] p-4">
      <p className="text-xs text-surface-600 mb-1">{label}</p>
      <p className={`text-lg font-semibold text-surface-800 ${mono ? 'font-mono text-sm' : ''}`}>{value}</p>
    </div>
  )
}

function formatDuration(ms: number): string {
  if (ms < 1) return '<1ms'
  if (ms < 1000) return `${ms.toFixed(0)}ms`
  return `${(ms / 1000).toFixed(2)}s`
}
