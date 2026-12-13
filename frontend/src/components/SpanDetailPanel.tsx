import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { X, Copy, ChevronDown, ChevronRight } from 'lucide-react'
import { StatusBadge } from './StatusBadge'
import { formatMs, formatTimestampFull } from '../lib/format'
import { spanIsError } from '../lib/spans'
import { copyWithToast } from '../lib/clipboard'
import { useRightPanel } from '../contexts/ChatPanelContext'
import { takesFocus } from '../lib/focus'
import { clickedBy, focusBack, type ClosedBy } from './drill/DrillPanel'

// --- Types ---

export interface SpanEvent {
  /** ISO 8601 in UTC, as ingest stores it; '' when the event had no time. */
  time: string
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
  /** The server's split of duration_ms (GET /api/traces/{id}): the two add up to it. */
  self_time_ms: number
  child_time_ms: number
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
  /**
   * What the chat opening does to it, when that isn't onClose: the two share the window's right edge, one open at a
   * time (useRightPanel). The trace page closes it and leaves the span selected.
   */
  onGiveWay?: () => void
  /**
   * Its way back (the selected span's row): where its X sends focus, and Escape with focus in it, as a chart's drill-down
   * sends it back to the chart; and where the chat that opened in its place sends focus as it closes.
   */
  returnFocus?: () => HTMLElement | null
  /**
   * A new number each time a key opens a span: the panel takes focus on its heading, as a chart's drill-down does.
   * 0 or left out, a click's open, leaves focus where it is.
   */
  headingFocus?: number
  traceStartTime?: string
  className?: string
}

// --- Main component ---

export function SpanDetailPanel(props: SpanDetailPanelProps) {
  // Kept from one span to the next, and as it closes and opens again
  const [showJson, setShowJson] = useState(false)
  return props.span ? <OpenSpanPanel {...props} span={props.span} showJson={showJson} onShowJson={setShowJson} /> : null
}

/**
 * The panel with a span in it, on the window's right edge, where the chat opens: the two are never open together.
 * Opening it closes the chat, and the chat opening closes it (useRightPanel).
 */
function OpenSpanPanel({
  span,
  onClose,
  onGiveWay,
  returnFocus,
  headingFocus = 0,
  className = '',
  showJson,
  onShowJson,
}: SpanDetailPanelProps & { span: SpanDetail; showJson: boolean; onShowJson: (shown: boolean) => void }) {
  useRightPanel(onGiveWay ?? onClose, true, returnFocus)
  const panel = useRef<HTMLDivElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)

  // Opened by a key, focus on its heading, with the ring
  useEffect(() => {
    if (headingFocus) takesFocus(heading.current, true, { preventScroll: true })
  }, [headingFocus])

  // Escape closes the span panel wherever focus is. Focus goes back to the span's row only when it was inside the
  // panel; otherwise it stays where it was. A click on the panel's X puts focus on the span's row, with no ring and no
  // scroll: mouse use is as it was, the page staying where it was read. A key's close, Escape or Enter or Space on the
  // X, gives the row its ring (focusBack, as the drill-down's)
  const dismiss = (by: ClosedBy, fromPanel: boolean) => {
    if (fromPanel) {
      const back = returnFocus?.() ?? null
      if (by === 'pointer') takesFocus(back, false, { preventScroll: true })
      else focusBack(back, by)
    }
    onClose()
  }
  const latestDismiss = useRef(dismiss)
  useLayoutEffect(() => {
    latestDismiss.current = dismiss
  })
  // Unless something nearer took the key: a menu, a dialog, the toasts with focus in them
  useEffect(() => {
    const onKeyDown = (e: globalThis.KeyboardEvent) => {
      if (e.key !== 'Escape' || e.defaultPrevented) return
      e.preventDefault()
      latestDismiss.current('escape', !!panel.current?.contains(document.activeElement))
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [])

  const isError = spanIsError(span)
  const selfTime = span.self_time_ms
  const childTime = span.child_time_ms
  const selfPct = span.duration_ms > 0 && Number.isFinite(selfTime)
    ? Math.min(100, Math.max(0, (selfTime / span.duration_ms) * 100))
    : 100
  // Rounded once, so the two shares add up to 100: 99.5% would read 100% and 1% rounded apart
  const selfShare = Math.round(selfPct)

  return (
    <div
      ref={panel}
      className={`fixed top-12 right-0 bottom-0 w-[420px] z-30 flex flex-col
        bg-surface border-l border-line
        shadow-xl overflow-hidden ${className}
      `}
    >
      {/* Header */}
      <div className="shrink-0 border-b border-surface-200 px-4 py-3">
        <div className="flex items-center justify-between mb-1">
          {/* The ring as the drill-down's heading draws it, hugging the words: 2px of padding each side, taken back */}
          <h3
            ref={heading}
            tabIndex={-1}
            className="-mx-0.5 px-0.5 rounded-token-sm text-base font-semibold text-surface-900 truncate focus:outline-none focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent"
          >
            {span.operation_name}
          </h3>
          <button
            onClick={e => dismiss(clickedBy(e), true)}
            className="p-1 text-surface-500 hover:text-surface-700 transition-colors"
            aria-label="Close span detail"
          >
            <X className="w-4 h-4" />
          </button>
        </div>
        <div className="flex items-center gap-2">
          <span className="text-sm text-surface-600">{span.service_name}</span>
          <span className="text-surface-300">|</span>
          <span className={`text-sm font-mono tabular-nums font-semibold ${isError ? 'text-bad-text' : 'text-surface-800'}`}>
            {formatMs(span.duration_ms)}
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
          <KVRow label="Self time" value={formatMs(selfTime)} mono />
          <KVRow label="Child time" value={formatMs(childTime)} mono />
          <div className="mt-2 h-2 rounded-full bg-surface-100 overflow-hidden">
            <div
              className="h-full bg-primary-500 rounded-full"
              style={{ width: `${selfPct}%` }}
              title={`Self: ${selfShare}%`}
            />
          </div>
          <div className="flex justify-between text-[10px] text-text-3 mt-0.5">
            <span>Self ({selfShare}%)</span>
            <span>Children ({100 - selfShare}%)</span>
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
          onClick={() => onShowJson(!showJson)}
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
            <span className="text-surface-500 shrink-0">
              {key}:
            </span>
            <span
              className={`font-mono break-all ${isError ? 'text-bad-text' : 'text-surface-700'}`}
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
    <div className={`py-1.5 ${isException ? 'bg-[color-mix(in_srgb,var(--bad-soft)_50%,transparent)] -mx-4 px-4 rounded' : ''}`}>
      {/* Baseline, as log lists align: a name that wraps keeps its time on its first line */}
      <div className="flex items-baseline gap-2">
        {/* As wide as the longest time, "Nov 10, 12:00:01 PM" (19 characters), so a "—" keeps the slot and every name lines up */}
        <span className="w-[19ch] whitespace-nowrap text-[10px] text-text-3 font-mono tabular-nums shrink-0">
          {formatTimestampFull(event.time)}
        </span>
        {/* min-w-0 lets a long name wrap inside its column, even one with no spaces, so it never runs past the row */}
        <span className={`min-w-0 break-words text-xs font-medium ${isException ? 'text-bad-text' : 'text-surface-700'}`}>
          {event.name}
        </span>
      </div>
      {isException && (
        <div className="mt-1 space-y-0.5 text-xs">
          {event.attributes?.['exception.type'] && (
            <p className="text-bad-text font-medium">{event.attributes['exception.type']}</p>
          )}
          {event.attributes?.['exception.message'] && (
            <p className="text-bad-text">{event.attributes['exception.message']}</p>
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
