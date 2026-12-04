import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useId,
  useLayoutEffect,
  useMemo,
  useState,
  type ReactNode,
} from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import { useHistoryEntry, withParams } from '@/hooks/useHistoryEntry'
import {
  DEFAULT_FROM,
  NOW,
  effectiveRange,
  rangeLabel,
  relativeFrom,
  relativeOffset,
  resolveRange,
  toParam,
  type PagePreset,
} from '@/lib/time-range'

/**
 * The app-wide time range: one control in the top bar for every page,
 * kept in the URL (?from=now-1h&to=now) so a link shows the same view. The URL is the
 * only place it lives. A URL without a range shows the page's default and stays clean.
 */
export interface TimeRangeValue {
  /** The params as the API takes them (now-1h, now, ISO). Use these in query keys and calls. */
  from: string
  to: string
  /** The range resolved to instants, moved forward every 30 s while live. For charts and labels. */
  start: Date
  end: Date
  /** The range ends now, so it moves with the clock. */
  live: boolean
  /** Last 1 hour, Oct 20 – Oct 22 */
  label: string
  /** Writes the range to the URL as a new history entry, keeping the other params. */
  setRange: (from: string, to: string) => void
  /** A fixed range, as when a status bar cell is clicked; an end past now is cut to now. */
  zoomTo: (start: Date, end: Date) => void
  /** Pausing freezes the range as shown; resuming keeps its length and ends it now. */
  setLive: (live: boolean) => void
}

/** How often a live range moves forward: the pages poll at the same pace. */
export const TICK_MS = 30_000

interface Shared {
  /** The default of the page that's mounted, or the app's. */
  defaultFrom: string
  /** The clock every range is resolved against, so all of them agree. */
  now: number
  /** The mounted page's own presets for the time control, or null for the usual ones. */
  presets: readonly PagePreset[] | null
  /** The longest range the mounted page can answer, or null for the API's. */
  maxRangeMs: number | null
  register: (id: string, from: string, presets?: readonly PagePreset[], maxRangeMs?: number) => void
  unregister: (id: string) => void
}

const TimeRangeContext = createContext<Shared | null>(null)

export function TimeRangeProvider({ children }: { children: ReactNode }) {
  const [params] = useSearchParams()
  const [defaults, setDefaults] = useState<
    { id: string; from: string; presets?: readonly PagePreset[]; maxRangeMs?: number }[]
  >([])
  const defaultFrom = defaults[defaults.length - 1]?.from ?? DEFAULT_FROM
  const presets = defaults[defaults.length - 1]?.presets ?? null
  const maxRangeMs = defaults[defaults.length - 1]?.maxRangeMs ?? null

  // A new range reads the clock afresh, so it never starts up to 30 s stale
  const key = `${params.get('from')}|${params.get('to')}|${defaultFrom}`
  const [clock, setClock] = useState(() => ({ key, at: Date.now() }))
  if (clock.key !== key) setClock({ key, at: Date.now() })

  const live =
    relativeOffset(effectiveRange(params.get('from'), params.get('to'), defaultFrom, new Date(clock.at)).to) === 0

  useEffect(() => {
    if (!live) return
    const id = setInterval(() => setClock(c => ({ key: c.key, at: Date.now() })), TICK_MS)
    return () => clearInterval(id)
  }, [live])

  const register = useCallback((id: string, from: string, presets?: readonly PagePreset[], maxRangeMs?: number) => {
    setDefaults(ds => [...ds.filter(d => d.id !== id), { id, from, presets, maxRangeMs }])
  }, [])
  const unregister = useCallback((id: string) => {
    setDefaults(ds => ds.filter(d => d.id !== id))
  }, [])

  const shared = useMemo<Shared>(
    () => ({ defaultFrom, now: clock.at, presets, maxRangeMs, register, unregister }),
    [defaultFrom, clock.at, presets, maxRangeMs, register, unregister],
  )
  return <TimeRangeContext.Provider value={shared}>{children}</TimeRangeContext.Provider>
}

function useRange(defaultFrom: string, nowMs: number): TimeRangeValue {
  const [params] = useSearchParams()
  const navigate = useNavigate()
  const { move } = useHistoryEntry()
  const urlFrom = params.get('from')
  const urlTo = params.get('to')

  const { from, to } = useMemo(
    () => effectiveRange(urlFrom, urlTo, defaultFrom, new Date(nowMs)),
    [urlFrom, urlTo, defaultFrom, nowMs],
  )
  const live = relativeOffset(to) === 0
  const { start, end, label } = useMemo(() => {
    const now = new Date(nowMs)
    // effectiveRange only returns ranges that resolve
    const r = resolveRange(from, to, now) ?? { start: now, end: now }
    return { ...r, label: rangeLabel(from, to, now) }
  }, [from, to, nowMs])

  // On the history entry the browser is on, not the page the router has drawn: a move on its way (a drill-down closed in
  // place, a link) is kept, the range written after it, and a Back on its way (a drill-down closed) lands first
  const setRange = useCallback(
    (nextFrom: string, nextTo: string) =>
      move(entry => {
        const next = new URLSearchParams(entry.search)
        // The same range again would only add a history entry
        if (next.get('from') === nextFrom && next.get('to') === nextTo) return
        next.set('from', nextFrom)
        next.set('to', nextTo)
        navigate(withParams(entry, next))
      }),
    [move, navigate],
  )

  const zoomTo = useCallback(
    (zoomStart: Date, zoomEnd: Date) => {
      const until = Math.min(zoomEnd.getTime(), Date.now())
      if (until <= zoomStart.getTime()) return
      setRange(toParam(zoomStart), toParam(new Date(until)))
    },
    [setRange],
  )

  const setLive = useCallback(
    (next: boolean) => {
      if (next === live) return
      if (next) setRange(relativeFrom(end.getTime() - start.getTime()), NOW)
      else setRange(toParam(start), toParam(end))
    },
    [live, start, end, setRange],
  )

  return useMemo(
    () => ({ from, to, start, end, live, label, setRange, zoomTo, setLive }),
    [from, to, start, end, live, label, setRange, zoomTo, setLive],
  )
}

/**
 * The page's time range. Outside TimeRangeProvider (a unit test) it still reads and
 * writes the URL, with the app default and a clock that doesn't tick.
 */
export function useTimeRange(): TimeRangeValue {
  const shared = useContext(TimeRangeContext)
  const [mountedAt] = useState(Date.now)
  return useRange(shared?.defaultFrom ?? DEFAULT_FROM, shared?.now ?? mountedAt)
}

/** The mounted page's own presets for the time control (a stable array), or null for the usual ones. */
export function usePagePresets(): readonly PagePreset[] | null {
  return useContext(TimeRangeContext)?.presets ?? null
}

/** The longest range the mounted page can answer, or null when that's the API's. */
export function usePageMaxRange(): number | null {
  return useContext(TimeRangeContext)?.maxRangeMs ?? null
}

/**
 * Declares this page's range when the URL names none: an SLO page opens at its
 * 30-day window. The top bar's control follows it while the page is mounted. Returns
 * the range resolved with that default straight away, so the page's own first fetch
 * asks for the right window; hooks below the page pick the default up on the next render.
 * `presets` (a module constant, so it's stable) replaces the control's usual list.
 * `maxRangeMs` is the longest range the page can answer: the control refuses a longer typed one.
 */
export function useTimeRangeDefault(
  from: string,
  options: { presets?: readonly PagePreset[]; maxRangeMs?: number } = {},
): TimeRangeValue {
  const shared = useContext(TimeRangeContext)
  const id = useId()
  const register = shared?.register
  const unregister = shared?.unregister
  const { presets, maxRangeMs } = options
  // Before paint, so the control never flashes the app default
  useLayoutEffect(() => {
    if (!register || !unregister) return
    register(id, from, presets, maxRangeMs)
    return () => unregister(id)
  }, [register, unregister, id, from, presets, maxRangeMs])
  const [mountedAt] = useState(Date.now)
  return useRange(from, shared?.now ?? mountedAt)
}
