import { forwardRef, type HTMLAttributes, type ReactNode } from 'react'
import { cn } from '@/lib/utils'

export interface CardProps extends HTMLAttributes<HTMLDivElement> {
  /** Inner padding; none for cards that hold a table edge to edge. */
  padding?: 'none' | 'md'
}

export const Card = forwardRef<HTMLDivElement, CardProps>(function Card({ padding = 'md', className, children, ...rest }, ref) {
  return (
    <div ref={ref} className={cn('rounded-token border border-line bg-surface', padding === 'md' && 'p-4', className)} {...rest}>
      {children}
    </div>
  )
})

export interface SectionHeaderProps {
  title: ReactNode
  /** One line under the title. */
  description?: ReactNode
  /** Controls on the right, such as a filter or one secondary action. */
  actions?: ReactNode
  /** h2 by default; h3 inside a card. */
  as?: 'h2' | 'h3'
  id?: string
  className?: string
}

export function SectionHeader({ title, description, actions, as: Heading = 'h2', id, className }: SectionHeaderProps) {
  return (
    <div className={cn('mb-3 flex flex-wrap items-end justify-between gap-x-4 gap-y-2', className)}>
      <div className="min-w-0">
        <Heading id={id} className="text-[15px] font-semibold text-text">
          {title}
        </Heading>
        {description && <p className="mt-0.5 text-[13px] text-text-2">{description}</p>}
      </div>
      {actions && <div className="flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
  )
}
