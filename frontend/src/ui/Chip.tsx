import { forwardRef, type ButtonHTMLAttributes, type ReactNode } from 'react'
import { cn } from '@/lib/utils'

export interface ChipProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  /** warn is for a state that needs attention soon (the LLM paused); everything else is neutral. */
  tone?: 'neutral' | 'warn'
  /** The dot's colour; neutral chips use a grey dot. */
  dot?: boolean
  children: ReactNode
}

/** A quiet, persistent state in the top bar: system state is a chip, not a toast. */
export const Chip = forwardRef<HTMLButtonElement, ChipProps>(function Chip(
  { tone = 'neutral', dot = true, type = 'button', className, children, ...rest },
  ref,
) {
  return (
    <button
      ref={ref}
      type={type}
      className={cn(
        'inline-flex h-[26px] flex-none items-center gap-1.5 whitespace-nowrap rounded-full border px-2.5 text-xs transition-colors',
        'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent',
        tone === 'warn'
          ? 'border-warn bg-warn-soft text-warn-text'
          : 'border-line-strong bg-surface text-text-2 hover:bg-surface-2',
        className,
      )}
      {...rest}
    >
      {dot && (
        <span aria-hidden="true" className={cn('h-[7px] w-[7px] rounded-full', tone === 'warn' ? 'bg-warn' : 'bg-text-3')} />
      )}
      {children}
    </button>
  )
})

/** What the agents run on. Nothing shows while the LLM is on: the chip is for the exceptions. */
export type AgentMode = 'rules' | 'paused'

const MODE: Record<AgentMode, { label: string; title: string; tone: ChipProps['tone'] }> = {
  rules: {
    label: 'Rules mode',
    title: 'Agents and chat run on built-in rules. Add an LLM key to let them explain their reasoning and answer any question in chat.',
    tone: 'neutral',
  },
  paused: {
    label: 'LLM paused',
    title: 'The LLM is paused after repeated errors. Agents run on rules until it recovers.',
    tone: 'warn',
  },
}

export function ModeChip({ mode, onClick }: { mode: AgentMode | null; onClick?: () => void }) {
  if (!mode) return null
  const { label, title, tone } = MODE[mode]
  return (
    <Chip tone={tone} title={title} onClick={onClick}>
      {/* A phone's top bar keeps the dot; the words stay for screen readers and the tooltip */}
      <span className="max-sm:sr-only">{label}</span>
    </Chip>
  )
}

/** A count is blue, not red: 16 waiting proposals aren't an emergency. */
export function Count({ value, label, className }: { value: number; label?: string; className?: string }) {
  return (
    <span
      aria-label={label}
      className={cn('rounded-full bg-accent-soft px-1.5 text-[11px] font-semibold tabular-nums text-accent-text', className)}
    >
      {value}
    </span>
  )
}

export function Kbd({ children }: { children: ReactNode }) {
  return (
    <kbd className="rounded border border-b-2 border-line-strong bg-surface px-1 font-mono text-[11px] text-text-3">
      {children}
    </kbd>
  )
}
