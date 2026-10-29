import type { ReactNode } from 'react'
import { cn } from '@/lib/utils'

export interface EmptyStateProps {
  /** What's missing, plainly: "No traces in the last hour". */
  title: string
  /** Why, and what brings data in. An empty state asks for data instead of reassuring. */
  children?: ReactNode
  /** The one thing to do next. */
  action?: ReactNode
  className?: string
}

export function EmptyState({ title, children, action, className }: EmptyStateProps) {
  return (
    <div className={cn('rounded-token border border-dashed border-line-strong px-6 py-10 text-center', className)}>
      <p className="text-[15px] font-semibold text-text">{title}</p>
      {children && <div className="mx-auto mt-1.5 max-w-md text-[13px] text-text-2">{children}</div>}
      {action && <div className="mt-4 flex justify-center gap-2">{action}</div>}
    </div>
  )
}
