import { useIngestionStats } from '../hooks/useIngestion'

export default function IngestionWidget() {
  const stats = useIngestionStats()

  if (!stats.data) return null

  const { spans, metrics, logs } = stats.data
  const hasData = spans.total > 0 || metrics.total > 0 || logs.total > 0

  if (!hasData) return null

  return (
    <div className="bg-white rounded-lg border border-surface-200 shadow-card p-4">
      <div className="flex items-center gap-2 mb-3">
        <div className="w-6 h-6 rounded-md bg-teal-50 flex items-center justify-center">
          <svg className="w-3.5 h-3.5 text-teal-600" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={1.5}>
            <path strokeLinecap="round" strokeLinejoin="round" d="M3 16.5v2.25A2.25 2.25 0 005.25 21h13.5A2.25 2.25 0 0021 18.75V16.5M16.5 12L12 16.5m0 0L7.5 12m4.5 4.5V3" />
          </svg>
        </div>
        <h3 className="text-xs font-semibold text-surface-800">Telemetry Ingestion</h3>
      </div>
      <div className="grid grid-cols-4 gap-3">
        <div>
          <p className="text-lg font-bold text-surface-900">{spans.total.toLocaleString()}</p>
          <p className="text-[10px] text-surface-500">Spans</p>
        </div>
        <div>
          <p className="text-lg font-bold text-surface-900">{metrics.total.toLocaleString()}</p>
          <p className="text-[10px] text-surface-500">Metrics</p>
        </div>
        <div>
          <p className="text-lg font-bold text-surface-900">{logs.total.toLocaleString()}</p>
          <p className="text-[10px] text-surface-500">Logs</p>
        </div>
        <div>
          <p className={`text-lg font-bold ${spans.error_rate_pct > 5 ? 'text-red-600' : 'text-green-600'}`}>
            {spans.per_second}/s
          </p>
          <p className="text-[10px] text-surface-500">Throughput</p>
        </div>
      </div>
    </div>
  )
}
