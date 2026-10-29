import { useState } from 'react'
import { X, Copy, ChevronDown, ChevronRight } from 'lucide-react'
import { StatusBadge } from './StatusBadge'
import { formatTimestampFull } from '../lib/format'
import { spanIsError } from '../lib/spans'
import { copyWithToast } from '../lib/clipboard'

// --- Types ---

export interface SpanEvent {
  timestamp: string
  name: string
  attributes: Record<string, string>
}

export interface SpanLink {
  trace_id: string
  span_id: string
  attributes?: Record<string, string>
}

export interface SpanDetail {
  span_id: string
  trace_id: string
  parent_span_id: string | null
  service_name: string
  operation_name: string
  span_kind: 'INTERNAL' | 'SERVER' | 'CLIENT' | 'PRODUCER' | 'CONSUMER'
  start_time: string
  end_time: string
  duration_ms: number
  status_code: number
  /** Server-side error flag; see spanIsError. */
  is_error?: boolean
  status_message: string
  attributes: Record<string, string | number | boolean>
  events: SpanEvent[]
  resource_attributes: Record<string, string>
  links: SpanLink[]
}

export interface SpanDetailPanelProps {
  span: SpanDetail | null
  onClose: () => void
  traceStartTime?: string
  childDurationMs?: number
  className?: string
}

// --- Main component ---

export function SpanDetailPanel({
  span,
  onClose,
  traceStartTime: _traceStartTime,
  childDurationMs = 0,
  className = '',
}: SpanDetailPanelProps) {
  const [showJson, setShowJson] = useState(false)

  if (!span) return null

  const isError = spanIsError(span)
  const selfTime = Math.max(0, span.duration_ms - childDurationMs)
  const selfPct = span.duration_ms > 0 ? (selfTime / span.duration_ms) * 100 : 100

  return (
    <div
      className={`fixed top-12 right-0 bottom-0 w-[420px] z-30 flex flex-col
        bg-[var(--color-card-bg,#ffffff)] border-l border-[var(--color-border-primary,#e5e7eb)]
        shadow-xl overflow-hidden ${className}
      `}
    >
      {/* Header */}
      <div className="shrink-0 border-b border-surface-200 px-4 py-3">
        <div className="flex items-center justify-between mb-1">
          <h3 className="text-base font-semibold text-surface-900 truncate">
            {span.operation_name}
          </h3>
          <button
            onClick={onClose}
            className="p-1 text-surface-500 hover:text-surface-700 transition-colors"
            aria-label="Close span detail"
          >
            <X className="w-4 h-4" />
          </button>
        </div>
        <div className="flex items-center gap-2">
          <span className="text-sm text-surface-600">{span.service_name}</span>
          <span className="text-surface-300">|</span>
          <span className={`text-sm font-mono tabular-nums font-semibold ${isError ? 'text-red-600 dark:text-red-400' : 'text-surface-800'}`}>
            {span.duration_ms.toFixed(0)}ms
          </span>
          <StatusBadge
            variant={isError ? 'error' : 'success'}
            label={isError ? 'ERROR' : 'OK'}
            size="sm"
          />
        </div>
      </div>

      {/* Scrollable content */}
      <div className="flex-1 overflow-y-auto divide-y divide-surface-100">
        {/* Timing */}
        <SpanSection title="Timing">
          <KVRow label="Start" value={formatTimestampFull(span.start_time)} mono />
          <KVRow label="End" value={formatTimestampFull(span.end_time)} mono />
          <KVRow label="Self time" value={`${selfTime.toFixed(0)}ms`} mono />
          <KVRow label="Child time" value={`${childDurationMs.toFixed(0)}ms`} mono />
          <div className="mt-2 h-2 rounded-full bg-surface-100 overflow-hidden">
            <div
              className="h-full bg-primary-500 rounded-full"
              style={{ width: `${selfPct}%` }}
              title={`Self: ${selfPct.toFixed(0)}%`}
            />
          </div>
          <div className="flex justify-between text-[10px] text-surface-400 mt-0.5">
            <span>Self ({selfPct.toFixed(0)}%)</span>
            <span>Children ({(100 - selfPct).toFixed(0)}%)</span>
          </div>
        </SpanSection>

        {/* Attributes */}
        {Object.keys(span.attributes).length > 0 && (
          <SpanSection title="Attributes">
            <AttributeTable attributes={span.attributes} />
          </SpanSection>
        )}

        {/* Events */}
        {span.events.length > 0 && (
          <SpanSection title={`Events (${span.events.length})`}>
            {span.events.map((evt, i) => (
              <EventItem key={i} event={evt} />
            ))}
          </SpanSection>
        )}

        {/* Resource */}
        {Object.keys(span.resource_attributes).length > 0 && (
          <SpanSection title="Resource">
            <AttributeTable attributes={span.resource_attributes} />
          </SpanSection>
        )}

        {/* Links */}
        {span.links.length > 0 && (
          <SpanSection title={`Links (${span.links.length})`}>
            {span.links.map((link, i) => (
              <div key={i} className="text-xs text-surface-600 font-mono py-1">
                Trace: {link.trace_id.substring(0, 12)}... / Span: {link.span_id.substring(0, 8)}...
              </div>
            ))}
          </SpanSection>
        )}

        {/* JSON */}
        {showJson && (
          <SpanSection title="Raw JSON">
            <pre className="text-[10px] text-surface-600 bg-surface-50 rounded p-2 overflow-x-auto max-h-60">
              {JSON.stringify(span, null, 2)}
            </pre>
          </SpanSection>
        )}
      </div>

      {/* Footer */}
      <div className="shrink-0 border-t border-surface-200 px-4 py-2 flex items-center gap-2">
        <button
          onClick={() => void copyWithToast(span.span_id, 'span ID', { hint: 'Open View as JSON and select it there.' })}
          className="inline-flex items-center gap-1 text-xs text-surface-600 hover:text-surface-800 transition-colors"
        >
          <Copy className="w-3 h-3" /> Copy Span ID
        </button>
        <button
          onClick={() => setShowJson(!showJson)}
          className="text-xs text-surface-600 hover:text-surface-800 transition-colors"
        >
          {showJson ? 'Hide JSON' : 'View as JSON'}
        </button>
      </div>
    </div>
  )
}

// --- Sub-components ---

function SpanSection({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="px-4 py-3">
      <h4 className="text-xs font-medium text-surface-500 uppercase tracking-wider mb-2">{title}</h4>
      {children}
    </div>
  )
}

function KVRow({ label, value, mono = false }: { label: string; value: string; mono?: boolean }) {
  return (
    <div className="flex items-center justify-between py-0.5">
      <span className="text-xs text-surface-500">{label}</span>
      <span className={`text-xs text-surface-800 ${mono ? 'font-mono tabular-nums' : ''}`}>
        {value}
      </span>
    </div>
  )
}

function AttributeTable({ attributes }: { attributes: Record<string, string | number | boolean> }) {
  const sorted = Object.entries(attributes).sort(([a], [b]) => a.localeCompare(b))

  return (
    <div className="space-y-0.5">
      {sorted.map(([key, value]) => {
        const isError = key.startsWith('error')
        return (
          <div key={key} className="flex items-start gap-2 py-0.5 text-xs">
            <span className={`text-surface-500 shrink-0 ${isError ? 'text-red-600 dark:text-red-400' : ''}`}>
              {key}:
            </span>
            <span
              className={`font-mono break-all ${isError ? 'text-red-700 dark:text-red-400' : 'text-surface-700'}`}
              title={String(value)}
            >
              {String(value).length > 100 ? `${String(value).substring(0, 100)}...` : String(value)}
            </span>
          </div>
        )
      })}
    </div>
  )
}

function EventItem({ event }: { event: SpanEvent }) {
  const [expanded, setExpanded] = useState(false)
  const isException = event.name === 'exception'
  const stacktrace = event.attributes?.['exception.stacktrace']

  return (
    <div className={`py-1.5 ${isException ? 'bg-red-50/50 dark:bg-red-900/20 -mx-4 px-4 rounded' : ''}`}>
      <div className="flex items-center gap-2">
        <span className="text-[10px] text-surface-400 font-mono tabular-nums shrink-0">
          {formatTimestampFull(event.timestamp)}
        </span>
        <span className={`text-xs font-medium ${isException ? 'text-red-700 dark:text-red-400' : 'text-surface-700'}`}>
          {event.name}
        </span>
      </div>
      {isException && (
        <div className="mt-1 space-y-0.5 text-xs">
          {event.attributes?.['exception.type'] && (
            <p className="text-red-700 dark:text-red-400 font-medium">{event.attributes['exception.type']}</p>
          )}
          {event.attributes?.['exception.message'] && (
            <p className="text-red-600 dark:text-red-400">{event.attributes['exception.message']}</p>
          )}
          {stacktrace && (
            <button
              onClick={() => setExpanded(!expanded)}
              className="inline-flex items-center gap-1 text-[10px] text-surface-500 hover:text-surface-700"
            >
              {expanded ? <ChevronDown className="w-3 h-3" /> : <ChevronRight className="w-3 h-3" />}
              stacktrace
            </button>
          )}
          {expanded && stacktrace && (
            <pre className="text-[10px] text-surface-600 bg-surface-50 rounded p-2 overflow-x-auto max-h-40 mt-1">
              {stacktrace}
            </pre>
          )}
        </div>
      )}
      {!isException && Object.keys(event.attributes).length > 0 && (
        <div className="mt-0.5 text-[10px] text-surface-500">
          {Object.entries(event.attributes).map(([k, v]) => (
            <span key={k} className="mr-2">{k}={v}</span>
          ))}
        </div>
      )}
    </div>
  )
}
