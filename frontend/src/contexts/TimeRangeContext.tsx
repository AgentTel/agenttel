import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'
import { useSearchParams } from 'react-router-dom'

export type RelativeRange = '15m' | '1h' | '6h' | '24h' | '7d' | '30d'

export interface TimeRange {
  type: 'relative' | 'absolute'
  relative?: RelativeRange
  from?: string
  to?: string
  autoRefresh: boolean
  refreshInterval: number
}

export interface TimeRangeContextValue {
  timeRange: TimeRange
  setTimeRange: (range: TimeRange) => void
  resolvedFrom: string
  resolvedTo: string
}

const TimeRangeContext = createContext<TimeRangeContextValue | null>(null)

const STORAGE_KEY = 'agenttel_time_range'

const RELATIVE_MS: Record<RelativeRange, number> = {
  '15m': 15 * 60 * 1000,
  '1h': 60 * 60 * 1000,
  '6h': 6 * 60 * 60 * 1000,
  '24h': 24 * 60 * 60 * 1000,
  '7d': 7 * 24 * 60 * 60 * 1000,
  '30d': 30 * 24 * 60 * 60 * 1000,
}

const RELATIVE_LABELS: Record<string, RelativeRange> = {
  'now-15m': '15m',
  'now-1h': '1h',
  'now-6h': '6h',
  'now-24h': '24h',
  'now-7d': '7d',
  'now-30d': '30d',
}

function resolveRange(range: TimeRange): { from: string; to: string } {
  if (range.type === 'absolute' && range.from && range.to) {
    return { from: range.from, to: range.to }
  }
  const now = Date.now()
  const rel = range.relative || '1h'
  return {
    from: new Date(now - RELATIVE_MS[rel]).toISOString(),
    to: new Date(now).toISOString(),
  }
}

function parseUrlRange(fromParam: string | null, toParam: string | null): TimeRange | null {
  if (!fromParam) return null

  const relKey = RELATIVE_LABELS[fromParam]
  if (relKey && (toParam === 'now' || !toParam)) {
    return { type: 'relative', relative: relKey, autoRefresh: true, refreshInterval: 30000 }
  }

  if (fromParam && toParam && !fromParam.startsWith('now')) {
    return { type: 'absolute', from: fromParam, to: toParam, autoRefresh: false, refreshInterval: 30000 }
  }

  return null
}

function rangeToUrlParams(range: TimeRange): { from: string; to: string } {
  if (range.type === 'relative' && range.relative) {
    return { from: `now-${range.relative}`, to: 'now' }
  }
  return { from: range.from || '', to: range.to || '' }
}

const DEFAULT_RANGE: TimeRange = {
  type: 'relative',
  relative: '1h',
  autoRefresh: true,
  refreshInterval: 30000,
}

function loadStoredRange(): TimeRange {
  try {
    const stored = localStorage.getItem(STORAGE_KEY)
    if (stored) return JSON.parse(stored)
  } catch { /* ignore */ }
  return DEFAULT_RANGE
}

export function TimeRangeProvider({ children }: { children: ReactNode }) {
  const [searchParams, setSearchParams] = useSearchParams()

  const [timeRange, setTimeRangeRaw] = useState<TimeRange>(() => {
    const fromUrl = parseUrlRange(searchParams.get('from'), searchParams.get('to'))
    if (fromUrl) return fromUrl
    return loadStoredRange()
  })

  const setTimeRange = useCallback((range: TimeRange) => {
    setTimeRangeRaw(range)
    localStorage.setItem(STORAGE_KEY, JSON.stringify(range))
    const params = rangeToUrlParams(range)
    setSearchParams(prev => {
      const next = new URLSearchParams(prev)
      next.set('from', params.from)
      next.set('to', params.to)
      return next
    }, { replace: true })
  }, [setSearchParams])

  // Sync URL params on initial mount only
  useEffect(() => {
    const params = rangeToUrlParams(timeRange)
    const currentFrom = searchParams.get('from')
    if (!currentFrom) {
      setSearchParams(prev => {
        const next = new URLSearchParams(prev)
        next.set('from', params.from)
        next.set('to', params.to)
        return next
      }, { replace: true })
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const resolved = useMemo(() => resolveRange(timeRange), [timeRange])

  const value = useMemo<TimeRangeContextValue>(
    () => ({
      timeRange,
      setTimeRange,
      resolvedFrom: resolved.from,
      resolvedTo: resolved.to,
    }),
    [timeRange, setTimeRange, resolved.from, resolved.to],
  )

  return <TimeRangeContext.Provider value={value}>{children}</TimeRangeContext.Provider>
}

export function useTimeRange(): TimeRangeContextValue {
  const ctx = useContext(TimeRangeContext)
  if (!ctx) throw new Error('useTimeRange must be used within TimeRangeProvider')
  return ctx
}
