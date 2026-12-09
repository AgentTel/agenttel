import type { ReactNode } from 'react'
import { cn } from '@/lib/utils'
import { PageHeading } from './PageHeading'

export interface EmptyStateProps {
  /** What's missing, plainly: "No traces in the last hour". */
  title: string
  /** Why, and what brings data in. An empty state asks for data instead of reassuring. */
  children?: ReactNode
  /** The one thing to do next. */
  action?: ReactNode
  /**
   * The empty state is the whole page ("SLO not found"): its title is the page's heading, an h1 that titles the tab
   * and takes focus from Skip to content (PageHeading).
   */
  pageHeading?: boolean
  className?: string
}

const TITLE = 'text-[15px] font-semibold text-text'

export function EmptyState({ title, children, action, pageHeading, className }: EmptyStateProps) {
  return (
    <div className={cn('rounded-token border border-dashed border-line-strong px-6 py-10 text-center', className)}>
      {/* The heading as wide as its words (PageHeading), centred in its line as they are */}
      {pageHeading ? <PageHeading text={title} className={cn(TITLE, 'mx-auto')} /> : <p className={TITLE}>{title}</p>}
      {children && <div className="mx-auto mt-1.5 max-w-md text-[13px] text-text-2">{children}</div>}
      {action && <div className="mt-4 flex justify-center gap-2">{action}</div>}
    </div>
  )
}
