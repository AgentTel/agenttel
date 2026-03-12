import { useParams, useNavigate } from 'react-router-dom'
import { useTrace } from '../hooks/useTraces'
import { PageHeader, Spinner, StatusBadge } from '../components'
import WaterfallChart from '../components/WaterfallChart'

export default function TraceDetail() {
  const { traceId } = useParams<{ traceId: string }>()
  const navigate = useNavigate()
  const trace = useTrace(traceId ?? '')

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

  if (trace.isLoading) return <Spinner label="Loading trace..." />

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

  return (
    <div className="space-y-6">
      {/* Header with back button */}
      <div className="flex items-start gap-4">
        <button
          onClick={() => navigate('/traces')}
          className="mt-1 p-1.5 rounded-md text-surface-400 hover:text-surface-600 hover:bg-surface-100 transition-colors"
          title="Back to Traces"
        >
          <svg className="w-5 h-5" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
            <path strokeLinecap="round" strokeLinejoin="round" d="M15.75 19.5L8.25 12l7.5-7.5" />
          </svg>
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

      {/* Services involved */}
      {summary.services.length > 0 && (
        <div className="bg-white rounded-lg border border-surface-200 shadow-card p-4">
          <h3 className="text-xs text-surface-500 uppercase tracking-wider font-medium mb-3">
            Services Involved ({summary.services.length})
          </h3>
          <div className="flex flex-wrap gap-2">
            {summary.services.map(svc => (
              <span
                key={svc}
                className="inline-block bg-primary-50 text-primary-700 text-sm px-2.5 py-1 rounded-md border border-primary-200"
              >
                {svc}
              </span>
            ))}
          </div>
        </div>
      )}

      {/* Waterfall chart */}
      <div className="bg-white rounded-lg border border-surface-200 shadow-card p-4">
        <h3 className="text-xs text-surface-500 uppercase tracking-wider font-medium mb-4">
          Span Waterfall
        </h3>
        <WaterfallChart spans={spans} />
      </div>

      {/* Span details table */}
      <div className="bg-white rounded-lg border border-surface-200 shadow-card overflow-hidden">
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
                const isError = span.status_code === 2
                return (
                  <tr
                    key={span.span_id ?? span.id}
                    className="border-b border-surface-100 last:border-b-0 hover:bg-surface-50"
                  >
                    <td className="px-4 py-2.5 text-surface-700">{span.service_name}</td>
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
    </div>
  )
}

function SummaryCard({ label, value, mono }: { label: string; value: string; mono?: boolean }) {
  return (
    <div className="rounded-lg border border-surface-200 bg-white p-4">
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
