export interface SkeletonBlockProps {
  className: string
}

export function SkeletonBlock({ className }: SkeletonBlockProps) {
  return <div className={`animate-pulse bg-surface-100 rounded ${className}`} />
}
