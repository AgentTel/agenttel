import { cn } from '@/lib/utils'

export interface FilterChipOption<T extends string> {
  value: T
  label: string
}

export interface FilterChipsProps<T extends string> {
  /** Names the group for screen readers: "Who acted". */
  label: string
  options: FilterChipOption<T>[]
  value: T
  onChange: (value: T) => void
  className?: string
}

/**
 * One filter, a few values, all in view: "All · Agents · People". Exactly one is
 * pressed. For a long list of values use a select; for views of a page, Tabs.
 */
export function FilterChips<T extends string>({ label, options, value, onChange, className }: FilterChipsProps<T>) {
  return (
    <div role="group" aria-label={label} className={cn('flex flex-wrap items-center gap-1.5', className)}>
      {options.map(option => {
        const pressed = option.value === value
        return (
          <button
            key={option.value}
            type="button"
            aria-pressed={pressed}
            onClick={() => onChange(option.value)}
            className={cn(
              'inline-flex h-[26px] items-center whitespace-nowrap rounded-full border px-2.5 text-xs transition-colors',
              'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent',
              pressed
                ? 'border-accent bg-accent-soft text-accent-text'
                : 'border-line-strong bg-surface text-text-2 hover:bg-surface-2 hover:text-text',
            )}
          >
            {option.label}
          </button>
        )
      })}
    </div>
  )
}
