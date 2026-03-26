import { Loader2 } from 'lucide-react'

export interface SpinnerProps {
  size?: 'sm' | 'md' | 'lg'
  label?: string
}

const sizes = {
  sm: 'w-4 h-4',
  md: 'w-6 h-6',
  lg: 'w-8 h-8',
}

export function Spinner({ size = 'md', label }: SpinnerProps) {
  return (
    <div className="flex items-center justify-center gap-2 py-8">
      <Loader2 className={`animate-spin text-primary-500 ${sizes[size]}`} />
      {label && <span className="text-sm text-surface-600">{label}</span>}
    </div>
  )
}

export function SmallSpinner({ className }: { className?: string }) {
  return <Loader2 className={`animate-spin w-3.5 h-3.5 ${className ?? ''}`} />
}

/** Skeleton loading placeholder */
export function Skeleton({ className, style }: { className?: string; style?: React.CSSProperties }) {
  return (
    <div
      className={`rounded bg-gradient-to-r from-surface-100 via-surface-200 to-surface-100 bg-[length:200%_100%] animate-skeleton ${className ?? ''}`}
      style={style}
    />
  )
}

/** Card-shaped skeleton */
export function CardSkeleton() {
  return (
    <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-4">
      <Skeleton className="h-3 w-24 mb-3" />
      <Skeleton className="h-8 w-20 mb-2" />
      <Skeleton className="h-3 w-32" />
    </div>
  )
}

/** Chart-shaped skeleton */
export function ChartSkeleton({ height = 240 }: { height?: number }) {
  return (
    <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-4">
      <Skeleton className="h-3 w-32 mb-3" />
      <Skeleton className="w-full rounded" style={{ height }} />
    </div>
  )
}

/** Table row skeleton */
export function TableRowSkeleton({ cols = 4 }: { cols?: number }) {
  return (
    <div className="flex items-center gap-4 py-3 px-4">
      {Array.from({ length: cols }).map((_, i) => (
        <Skeleton key={i} className="h-4 flex-1" />
      ))}
    </div>
  )
}

/** Full-page skeleton with header + rows (table pages) */
export function TablePageSkeleton({ rows = 8, cols = 4 }: { rows?: number; cols?: number }) {
  return (
    <div className="space-y-6">
      <div className="flex items-center justify-between">
        <div>
          <Skeleton className="h-6 w-40 mb-2" />
          <Skeleton className="h-3 w-64" />
        </div>
        <Skeleton className="h-9 w-28 rounded-md" />
      </div>
      <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card overflow-hidden">
        <div className="bg-surface-50 border-b border-surface-200 px-4 py-3">
          <div className="flex items-center gap-4">
            {Array.from({ length: cols }).map((_, i) => (
              <Skeleton key={i} className="h-3 flex-1" />
            ))}
          </div>
        </div>
        {Array.from({ length: rows }).map((_, i) => (
          <TableRowSkeleton key={i} cols={cols} />
        ))}
      </div>
    </div>
  )
}

/** Full-page skeleton with header + cards (card-based pages) */
export function CardPageSkeleton({ cards = 4 }: { cards?: number }) {
  return (
    <div className="space-y-6">
      <div>
        <Skeleton className="h-6 w-40 mb-2" />
        <Skeleton className="h-3 w-64" />
      </div>
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
        {Array.from({ length: cards }).map((_, i) => (
          <CardSkeleton key={i} />
        ))}
      </div>
    </div>
  )
}

/** Full-page skeleton with header + chart (chart pages) */
export function ChartPageSkeleton() {
  return (
    <div className="space-y-6">
      <div>
        <Skeleton className="h-6 w-40 mb-2" />
        <Skeleton className="h-3 w-64" />
      </div>
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
        {Array.from({ length: 4 }).map((_, i) => (
          <CardSkeleton key={i} />
        ))}
      </div>
      <ChartSkeleton />
    </div>
  )
}
