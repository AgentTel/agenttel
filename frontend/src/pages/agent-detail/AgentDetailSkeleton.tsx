function SkeletonBlock({ className }: { className: string }) {
  return <div className={`animate-pulse bg-surface-100 rounded ${className}`} />
}

export function AgentDetailSkeleton() {
  return (
    <div className="space-y-6">
      <SkeletonBlock className="h-4 w-36" />
      <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-6">
        <div className="flex items-start justify-between">
          <div className="space-y-2">
            <SkeletonBlock className="h-6 w-48" />
            <SkeletonBlock className="h-4 w-72" />
            <SkeletonBlock className="h-3 w-56" />
          </div>
          <SkeletonBlock className="h-9 w-28 rounded-md" />
        </div>
      </div>
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
        {[0, 1, 2, 3].map((i) => (
          <div key={i} className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-4 space-y-2">
            <SkeletonBlock className="h-3 w-20" />
            <SkeletonBlock className="h-7 w-16" />
            <SkeletonBlock className="h-3 w-32" />
          </div>
        ))}
      </div>
      <div className="border-b border-surface-200">
        <div className="flex gap-0">
          {[0, 1, 2, 3].map((i) => (
            <div key={i} className="px-4 py-2.5">
              <SkeletonBlock className="h-4 w-20" />
            </div>
          ))}
        </div>
      </div>
      <div className="space-y-3">
        {[0, 1, 2].map((i) => (
          <div key={i} className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-4 space-y-3">
            <SkeletonBlock className="h-5 w-40" />
            <SkeletonBlock className="h-4 w-full" />
            <SkeletonBlock className="h-4 w-3/4" />
          </div>
        ))}
      </div>
    </div>
  )
}
