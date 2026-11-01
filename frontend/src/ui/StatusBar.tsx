import { useRef, useState, type CSSProperties, type KeyboardEvent } from 'react'
import dayjs from 'dayjs'
import type { SloStatusCode, StatusSegment } from '@/api/client'
import { cn } from '@/lib/utils'
import { STATUS_LABEL, worstStatus } from './status'

export type TimeInput = Date | string | number

/** A status history segment. The history API has no "warming up", but an SLO's own status can. */
export type StatusBarSegment = Omit<StatusSegment, 'status'> & { status: SloStatusCode }

/** One slice of the bar: the worst status in [start, end) and its duration-weighted SLI. */
export interface StatusCell {
  start: Date
  end: Date
  status: SloStatusCode
  sli: number | null
}

const MINUTE = 60_000
const DAY = 86_400_000

function toMs(t: TimeInput): number {
  return t instanceof Date ? t.getTime() : typeof t === 'number' ? t : Date.parse(t)
}

/**
 * Splits [from, to] into equal slices. Each slice takes the worst status among the
 * segments that overlap it, so a short breach is never averaged away; a slice no
 * segment touches is "No data", never green.
 */
export function statusCells(
  segments: readonly StatusBarSegment[],
  from: TimeInput,
  to: TimeInput,
  cells = 60,
): StatusCell[] {
  const start = toMs(from)
  const end = toMs(to)
  const n = Math.floor(cells)
  if (!(end > start) || !(n >= 1)) return []

  const segs = segments
    .map(s => ({ start: toMs(s.start), end: toMs(s.end), status: s.status, sli: s.avg_sli }))
    .filter(s => s.end > s.start)
    .sort((a, b) => a.start - b.start)
  const width = (end - start) / n

  return Array.from({ length: n }, (_, i) => {
    const s = Math.round(start + i * width)
    const e = i === n - 1 ? end : Math.round(start + (i + 1) * width)
    const statuses: SloStatusCode[] = []
    let weight = 0
    let sum = 0
    for (const seg of segs) {
      if (seg.start >= e) break
      const overlap = Math.min(e, seg.end) - Math.max(s, seg.start)
      if (overlap <= 0) continue
      statuses.push(seg.status)
      if (seg.sli != null) {
        weight += overlap
        sum += seg.sli * overlap
      }
    }
    return {
      start: new Date(s),
      end: new Date(e),
      // Only SLO statuses go in, so the worst is one too
      status: worstStatus(statuses) as SloStatusCode,
      sli: weight > 0 ? sum / weight : null,
    }
  })
}

/** The availability SLI as the API serves it, a 0–1 fraction. */
function formatSliPercent(sli: number): string {
  return `${(sli * 100).toFixed(2)}%`
}

function formatSliceTime(d: Date): string {
  return dayjs(d).format('D MMM HH:mm')
}

/** "21 Oct 14:00 – 21 Oct 18:00: At risk, SLI 99.41%": what a screen reader and the tooltip say. */
export function cellLabel(cell: StatusCell, formatSli: (sli: number) => string = formatSliPercent): string {
  const range = `${formatSliceTime(cell.start)} – ${formatSliceTime(cell.end)}`
  const sli = cell.status !== 'no_data' && cell.sli != null ? `, SLI ${formatSli(cell.sli)}` : ''
  return `${range}: ${STATUS_LABEL[cell.status]}${sli}`
}

const FILL: Record<SloStatusCode, string> = {
  healthy: 'bg-ok',
  at_risk: 'bg-warn',
  breached: 'bg-bad',
  stale: '',
  warming_up: 'bg-wu',
  no_data: '',
}

/** Missing history is hatched, so it can't be read as healthy. */
const HATCH: CSSProperties = {
  background: 'repeating-linear-gradient(135deg, var(--nodata) 0 2px, var(--hatch) 2px 5px)',
}

const LEGEND: SloStatusCode[] = ['healthy', 'at_risk', 'breached', 'no_data']

export interface StatusBarProps {
  /** The SLO's status history (GET /api/slos/{id}/status-history). */
  segments: readonly StatusBarSegment[]
  from: TimeInput
  to: TimeInput
  /** Sixty for any range: 12 h slices at 30 days, 36 h at 90. */
  cells?: number
  /** Called with a slice's range when it's clicked or Enter is pressed on it. Without it, cells only explain. */
  onZoom?: (from: Date, to: Date) => void
  /** The bar's accessible name: "Checkout availability, last 30 days". */
  label: string
  legend?: boolean
  /** How a slice's SLI reads; defaults to a percentage of the API's 0–1 fraction. */
  formatSli?: (sli: number) => string
  /** The current time, for the "now" axis label (tests and the gallery pin it). */
  now?: number
  className?: string
}

/**
 * Sixty cells for any range, each the worst status in its slice. Hover or tab for the
 * slice's numbers; click to zoom the time control to it. One tab stop: the arrow keys,
 * Home and End move between cells.
 */
export function StatusBar({
  segments,
  from,
  to,
  cells = 60,
  onZoom,
  label,
  legend = true,
  formatSli = formatSliPercent,
  now,
  className,
}: StatusBarProps) {
  const slices = statusCells(segments, from, to, cells)
  const refs = useRef<(HTMLElement | null)[]>([])
  const [active, setActive] = useState<number | null>(null)
  const last = slices.length - 1
  // The newest slice is the tab stop until the reader moves: it's the one people check first
  const focusIndex = active == null ? last : Math.min(active, last)

  const move = (e: KeyboardEvent<HTMLElement>, i: number) => {
    let next: number
    if (e.key === 'ArrowRight') next = Math.min(i + 1, last)
    else if (e.key === 'ArrowLeft') next = Math.max(i - 1, 0)
    else if (e.key === 'Home') next = 0
    else if (e.key === 'End') next = last
    else return
    e.preventDefault()
    setActive(next)
    refs.current[next]?.focus()
  }

  const startMs = toMs(from)
  const endMs = toMs(to)
  const axisFormat = endMs - startMs >= 2 * DAY ? 'D MMM' : 'D MMM HH:mm'
  const atNow = Math.abs((now ?? Date.now()) - endMs) <= MINUTE
  const legendItems = slices.some(c => c.status === 'warming_up')
    ? (['healthy', 'at_risk', 'breached', 'warming_up', 'no_data'] as SloStatusCode[])
    : LEGEND

  return (
    <div className={cn('min-w-0', className)}>
      <div
        role="group"
        aria-label={label}
        className="grid h-[30px] gap-[2px]"
        style={{ gridTemplateColumns: `repeat(${Math.max(slices.length, 1)}, minmax(0, 1fr))` }}
      >
        {slices.map((cell, i) => {
          const text = cellLabel(cell, formatSli)
          const shared = {
            ref: (el: HTMLElement | null) => {
              refs.current[i] = el
            },
            tabIndex: i === focusIndex ? 0 : -1,
            'aria-label': text,
            title: text,
            style: cell.status === 'no_data' ? HATCH : undefined,
            className: cn(
              'block h-full min-w-0 rounded-[2px] p-0',
              'hover:outline hover:outline-2 hover:outline-offset-1 hover:outline-text',
              'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-1 focus-visible:outline-text',
              onZoom ? 'cursor-pointer' : 'cursor-default',
              FILL[cell.status],
            ),
            onKeyDown: (e: KeyboardEvent<HTMLElement>) => move(e, i),
            onFocus: () => setActive(i),
          }
          return onZoom ? (
            <button
              key={i}
              type="button"
              {...shared}
              onClick={() => {
                setActive(i)
                onZoom(cell.start, cell.end)
              }}
            />
          ) : (
            // Nothing to do on click, so not a button: a labelled image that still takes focus
            <span key={i} role="img" {...shared} />
          )
        })}
      </div>
      <div className="mt-1.5 flex justify-between text-[11px] text-text-3">
        <span>{dayjs(startMs).format(axisFormat)}</span>
        <span>{atNow ? 'now' : dayjs(endMs).format(axisFormat)}</span>
      </div>
      {legend && (
        <ul className="mt-2.5 flex flex-wrap gap-x-3.5 gap-y-1 text-xs text-text-2">
          {legendItems.map(status => (
            <li key={status} className="inline-flex items-center gap-1.5">
              <i
                aria-hidden="true"
                className={cn('h-2.5 w-2.5 flex-none rounded-[2px]', FILL[status])}
                style={status === 'no_data' ? HATCH : undefined}
              />
              {STATUS_LABEL[status]}
            </li>
          ))}
        </ul>
      )}
    </div>
  )
}
