import { cn } from '@/lib/utils'

export interface SegmentedOption<T extends string> {
  value: T
  label: string
}

export interface SegmentedProps<T extends string> {
  /** Names the group for screen readers: "Theme". */
  label: string
  options: SegmentedOption<T>[]
  value: T
  onChange: (value: T) => void
  className?: string
}

/**
 * Two to four values of one setting, joined: "System · Light · Dark". The chosen
 * one is filled. A setting that takes effect at once; a filter is FilterChips.
 */
export function Segmented<T extends string>({ label, options, value, onChange, className }: SegmentedProps<T>) {
  return (
    <div
      role="group"
      aria-label={label}
      className={cn('inline-flex overflow-hidden rounded-lg border border-line-strong bg-surface', className)}
    >
      {options.map((option, i) => {
        const pressed = option.value === value
        return (
          <button
            key={option.value}
            type="button"
            aria-pressed={pressed}
            onClick={() => onChange(option.value)}
            className={cn(
              'h-[30px] px-3 text-xs transition-colors',
              'focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent',
              i > 0 && 'border-l border-line-strong',
              pressed ? 'bg-accent text-on-accent' : 'text-text-2 hover:bg-surface-2 hover:text-text',
            )}
          >
            {option.label}
          </button>
        )
      })}
    </div>
  )
}
