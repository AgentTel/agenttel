import { forwardRef, type ReactNode } from 'react'
import { cn } from '@/lib/utils'
import { Card, SectionHeader } from './Card'

export interface ChartCardProps {
  title: string
  /** One line under the title: the step, the target, what the line counts. */
  description: string
  /** A placeholder at the chart's height until its data comes. */
  loading: boolean
  /** Data that didn't load: said in the chart's place, with Try again. */
  error?: Error | null
  onRetry?: () => void
  /** The chart's height, which the placeholder and the error keep, so the card doesn't jump. */
  height?: number
  /** h2 for a section of the page; h3 under a heading of its own. */
  as?: 'h2' | 'h3'
  /** Its chart's drill-down panel is open: the card is outlined, so it's plain which chart the panel is for. */
  selected?: boolean
  className?: string
  children: ReactNode
}

/** A titled card holding one chart: the chart once its data is in, a placeholder until then, or why it isn't there. */
export const ChartCard = forwardRef<HTMLDivElement, ChartCardProps>(function ChartCard(
  { title, description, loading, error, onRetry, height = 190, as = 'h2', selected = false, className, children },
  ref,
) {
  return (
    <Card ref={ref} className={cn('min-w-0', selected && 'outline outline-2 outline-offset-2 outline-accent', className)}>
      <SectionHeader as={as} title={title} description={description} />
      {error ? (
        <p className="flex items-center justify-center text-center text-[13px] text-text-2" style={{ height }}>
          <span>
            Couldn&apos;t load this chart. {error.message}{' '}
            <button type="button" onClick={onRetry} className="font-medium text-accent-text hover:underline">
              Try again
            </button>
          </span>
        </p>
      ) : loading ? (
        <div aria-busy="true" className="animate-pulse rounded-token-sm bg-surface-2" style={{ height }} />
      ) : (
        children
      )}
    </Card>
  )
})
