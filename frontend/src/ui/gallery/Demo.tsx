import type { ReactNode } from 'react'
import { cn } from '@/lib/utils'

/** One labelled example in a gallery section. */
export function Demo({ label, className, children }: { label?: string; className?: string; children: ReactNode }) {
  return (
    <div className={cn('mb-4 rounded-token border border-line bg-surface p-4', className)}>
      {label && <div className="mb-3 text-[11px] font-medium uppercase tracking-wider text-text-3">{label}</div>}
      {children}
    </div>
  )
}

export function Row({ children, className }: { children: ReactNode; className?: string }) {
  return <div className={cn('flex flex-wrap items-center gap-2.5', className)}>{children}</div>
}
