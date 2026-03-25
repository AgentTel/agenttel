import { Loader2 } from 'lucide-react'

interface Props {
  size?: 'sm' | 'md' | 'lg'
  label?: string
}

const sizes = {
  sm: 'w-4 h-4',
  md: 'w-6 h-6',
  lg: 'w-8 h-8',
}

export default function Spinner({ size = 'md', label }: Props) {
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
