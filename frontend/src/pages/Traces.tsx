import { useState, useMemo } from 'react'
import { useNavigate } from 'react-router-dom'
import { useTraces, useSlowTraces, useErrorTraces } from '../hooks/useTraces'
import { useServices } from '../hooks'
import { PageHeader, EmptyState, Spinner, StatusBadge } from '../components'
import { timeAgo } from '../utils'
import type { TraceSummary, SpanInfo } from '../api/client'

type TabKey = 'all' | 'slow' | 'errors'

export default function Traces() {
  const navigate = useNavigate()
  const [activeTab, setActiveTab] = useState<TabKey>('all')

  // Filter state
  const [serviceName, setServiceName] = useState<string>('')
  const [minDuration, setMinDuration] = useState<number>(1000)
  const [limit, setLimit] = useState<number>(50)

  // Fetch services for the dropdown
  const services = useServices()
  const serviceNames = useMemo(
    () => (services.data ?? []).map(s => s.name).sort(),
    [services.data],
  )

  // Data hooks
  const allTraces = useTraces({
    service_name: serviceName || undefined,
    limit,
  })
  const slowTraces = useSlowTraces(minDuration)
  const errorTraces = useErrorTraces()

  // Select data based on active tab
  const activeQuery = activeTab === 'all' ? allTraces : activeTab === 'slow' ? slowTraces : errorTraces

  const tabs: { key: TabKey; label: string; count?: number }[] = [
    { key: 'all', label: 'All Traces', count: allTraces.data?.length },
    { key: 'slow', label: 'Slow Traces', count: slowTraces.data?.length },
    { key: 'errors', label: 'Error Traces', count: errorTraces.data?.length },
  ]

  return (
    <div className="space-y-6">
      <PageHeader
        title="Traces"
        subtitle="Distributed traces from AgentTel-instrumented services"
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
      <div className="flex flex-wrap items-end gap-4 bg-white rounded-lg border border-surface-200 shadow-card p-4">
        <div className="flex flex-col gap-1">
          <label className="text-xs text-surface-500 font-medium">Service</label>
          <select
            value={serviceName}
            onChange={e => setServiceName(e.target.value)}
            className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm min-w-[180px]"
          >
            <option value="">All services</option>
            {serviceNames.map(name => (
              <option key={name} value={name}>{name}</option>
            ))}
          </select>
        </div>

        {activeTab === 'slow' && (
          <div className="flex flex-col gap-1">
            <label className="text-xs text-surface-500 font-medium">
              Min Duration: {minDuration}ms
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
              className="bg-surface-50 border border-surface-200 rounded-md px-3 py-1.5 text-sm w-24"
            />
          </div>
        )}
      </div>

      {/* Content */}
      {activeQuery.isLoading && <Spinner label="Loading traces..." />}

      {activeQuery.isError && (
        <div className="bg-red-50 border border-red-200 rounded-lg p-6 text-center">
          <h3 className="text-lg font-medium text-red-800 mb-2">Failed to load traces</h3>
          <p className="text-sm text-red-600 mb-4">
            {activeQuery.error instanceof Error ? activeQuery.error.message : 'Unknown error'}
          </p>
          <button
            onClick={() => activeQuery.refetch()}
            className="px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500"
          >
            Retry
          </button>
        </div>
      )}

      {!activeQuery.isLoading && !activeQuery.isError && activeQuery.data?.length === 0 && (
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
              ? 'Traces appear when AgentTel-instrumented services send span data.'
              : activeTab === 'slow'
              ? `No traces exceeding ${minDuration}ms. Try lowering the threshold.`
              : 'No traces with error spans detected.'
          }
        />
      )}

      {!activeQuery.isLoading && !activeQuery.isError && activeQuery.data && activeQuery.data.length > 0 && (
        activeTab === 'all'
          ? <TraceTable traces={activeQuery.data as TraceSummary[]} onSelect={id => navigate(`/traces/${id}`)} />
          : <SpanTable spans={activeQuery.data as SpanInfo[]} onSelect={span => navigate(`/traces/${span.trace_id}`)} />
      )}
    </div>
  )
}

/** Arrow icon for call chain visualization. */
function ChainArrow() {
  return (
    <svg className="w-3.5 h-3.5 text-surface-400 shrink-0 mx-0.5" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2.5}>
      <path strokeLinecap="round" strokeLinejoin="round" d="M13.5 4.5L21 12m0 0l-7.5 7.5M21 12H3" />
    </svg>
  )
}

/** Check if a service name represents a frontend/browser service. */
function isFrontendService(serviceName: string): boolean {
  return serviceName.endsWith('-web') || serviceName.endsWith('-frontend') || serviceName.endsWith('-browser')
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
                  ? 'bg-red-100 text-red-800 ring-1 ring-red-300'
                  : isFE
                  ? 'bg-violet-50 text-violet-700'
                  : 'bg-surface-100 text-surface-600'
              }`}
            >
              {isFE && (
                <span className="text-[8px] font-bold text-violet-500">FE</span>
              )}
              {svc}
            </span>
          </div>
        )
      })}
    </div>
  )
}

/** Table for the "All Traces" tab showing aggregated trace rows. */
function TraceTable({ traces, onSelect }: { traces: TraceSummary[]; onSelect: (traceId: string) => void }) {
  return (
    <div className="bg-white rounded-lg border border-surface-200 shadow-card overflow-hidden">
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
            {traces.map(trace => {
              const hasError = (trace.has_error ?? 0) >= 2
              const callChain = trace.call_chain ?? []
              const rootCause = trace.root_cause_service

              // Fallback: parse services if call_chain is not available
              const displayChain = callChain.length > 0
                ? callChain
                : typeof trace.services === 'string'
                  ? trace.services.split(',').map(s => s.trim()).filter(Boolean)
                  : Array.isArray(trace.services) ? trace.services : []

              return (
                <tr
                  key={trace.trace_id}
                  onClick={() => onSelect(trace.trace_id)}
                  className="border-b border-surface-100 last:border-b-0 hover:bg-surface-50 cursor-pointer transition-colors"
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
                    {formatDurationMs(trace.root_duration_ms)}
                  </td>
                  <td className="px-4 py-3 text-center">
                    <StatusBadge
                      variant={hasError ? 'error' : 'success'}
                      label={hasError ? 'ERROR' : 'OK'}
                    />
                  </td>
                  <td className="px-4 py-3">
                    {hasError && rootCause ? (
                      <span className="inline-flex items-center gap-1 text-xs font-medium text-red-700 bg-red-50 px-2 py-0.5 rounded border border-red-200">
                        <svg className="w-3 h-3" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
                          <path strokeLinecap="round" strokeLinejoin="round" d="M12 9v3.75m-9.303 3.376c-.866 1.5.217 3.374 1.948 3.374h14.71c1.73 0 2.813-1.874 1.948-3.374L13.949 3.378c-.866-1.5-3.032-1.5-3.898 0L2.697 16.126zM12 15.75h.007v.008H12v-.008z" />
                        </svg>
                        {rootCause}
                      </span>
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
          </tbody>
        </table>
      </div>
    </div>
  )
}

/** Table for "Slow Traces" and "Error Traces" tabs, which return individual span records. */
function SpanTable({ spans, onSelect }: { spans: SpanInfo[]; onSelect: (span: SpanInfo) => void }) {
  return (
    <div className="bg-white rounded-lg border border-surface-200 shadow-card overflow-hidden">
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
            {spans.map(span => {
              const isError = span.status_code === 2
              return (
                <tr
                  key={span.id ?? span.span_id}
                  onClick={() => onSelect(span)}
                  className={`border-b border-surface-100 last:border-b-0 hover:bg-surface-50 cursor-pointer transition-colors ${
                    isError ? 'bg-red-50/30' : ''
                  }`}
                >
                  <td className="px-4 py-3">
                    <span className="font-mono text-xs text-primary-600">{(span.trace_id || '').slice(0, 16)}...</span>
                  </td>
                  <td className="px-4 py-3">
                    <div className="flex items-center gap-1">
                      {isFrontendService(span.service_name) && (
                        <span className="text-[8px] font-bold bg-violet-200 text-violet-800 px-0.5 rounded">FE</span>
                      )}
                      <span className="text-surface-700">{span.service_name}</span>
                    </div>
                  </td>
                  <td className="px-4 py-3 text-surface-700 truncate max-w-[200px]">{span.operation_name}</td>
                  <td className="px-4 py-3 text-right font-mono text-xs">
                    {formatDurationMs(span.duration_ms)}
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
          </tbody>
        </table>
      </div>
    </div>
  )
}

function formatDurationMs(ms: number | undefined): string {
  if (ms === undefined || ms === null) return '--'
  if (ms < 1) return '<1ms'
  if (ms < 1000) return `${ms.toFixed(0)}ms`
  return `${(ms / 1000).toFixed(2)}s`
}
