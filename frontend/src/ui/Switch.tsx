import { cn } from '@/lib/utils'

export interface SwitchProps {
  /** What it turns on: the visible label beside it. */
  label: string
  /** What off means, in a line under the label. */
  description?: string
  checked: boolean
  onChange: (checked: boolean) => void
  disabled?: boolean
  className?: string
}

/** One setting on or off, saved with the form around it. */
export function Switch({ label, description, checked, onChange, disabled, className }: SwitchProps) {
  return (
    <label className={cn('flex items-start gap-2.5', disabled ? 'cursor-default' : 'cursor-pointer', className)}>
      <span className="relative mt-0.5 inline-flex h-5 w-9 shrink-0">
        <input
          type="checkbox"
          role="switch"
          checked={checked}
          disabled={disabled}
          onChange={e => onChange(e.target.checked)}
          className="peer absolute inset-0 m-0 cursor-[inherit] opacity-0"
        />
        <span
          aria-hidden="true"
          className={cn(
            'absolute inset-0 rounded-full transition-colors peer-focus-visible:outline peer-focus-visible:outline-2 peer-focus-visible:outline-offset-2 peer-focus-visible:outline-accent',
            checked ? 'bg-accent' : 'bg-line-strong',
            disabled && 'opacity-60',
          )}
        />
        <span
          aria-hidden="true"
          className={cn('absolute left-0.5 top-0.5 h-4 w-4 rounded-full bg-surface transition-transform', checked && 'translate-x-4')}
        />
      </span>
      <span className="min-w-0">
        <span className="block text-[13px] font-medium text-text">{label}</span>
        {description && <span className="block text-xs text-text-3">{description}</span>}
      </span>
    </label>
  )
}
