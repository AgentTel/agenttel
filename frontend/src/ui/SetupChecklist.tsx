import type { ReactNode } from 'react'
import { Check } from 'lucide-react'
import { cn } from '@/lib/utils'

export type SetupStepState = 'done' | 'now' | 'todo'

export interface SetupStep {
  id: string
  title: string
  /** One line under the title: "Listening on port 4318". */
  detail?: ReactNode
  /** What the step asks you to do, under the line: a key to copy, a snippet, a live line. */
  body?: ReactNode
  /** One action on the title's line, such as Review. */
  aside?: ReactNode
  state: SetupStepState
}

const STATE_TEXT: Record<SetupStepState, string> = { done: 'Done', now: 'In progress', todo: 'Not started' }

/**
 * The first-run steps, live: Home shows them until data and SLOs exist (mock 1),
 * Connect your app the same steps in full (mock 7).
 */
export function SetupChecklist({ steps, label, className }: { steps: SetupStep[]; label: string; className?: string }) {
  return (
    <ol aria-label={label} className={cn('m-0 list-none p-0', className)}>
      {steps.map((step, i) => (
        <li
          key={step.id}
          aria-current={step.state === 'now' ? 'step' : undefined}
          className="grid grid-cols-[26px_minmax(0,1fr)] gap-2.5 border-b border-line py-[9px] text-[13px] last:border-b-0"
        >
          <span
            aria-hidden="true"
            className={cn(
              'relative grid h-[22px] w-[22px] place-items-center rounded-full border-[1.5px] text-[11px] font-semibold',
              step.state === 'done' && 'border-ok bg-ok text-on-accent',
              step.state === 'now' && 'border-accent text-accent-text',
              step.state === 'todo' && 'border-line-strong text-text-3',
            )}
          >
            {step.state === 'done' ? <Check size={13} strokeWidth={3} /> : i + 1}
            {step.state === 'now' && (
              <span className="absolute -inset-[5px] rounded-full border-2 border-accent opacity-35 motion-safe:animate-pulse-dot" />
            )}
          </span>
          <div className="min-w-0">
            <div className="flex flex-wrap items-start justify-between gap-x-3 gap-y-1">
              <b className={cn('block min-w-0 font-medium', step.state === 'todo' ? 'text-text-2' : 'text-text')}>{step.title}</b>
              {step.aside && <div className="flex-none">{step.aside}</div>}
            </div>
            <span className="sr-only">{STATE_TEXT[step.state]}. </span>
            {step.detail && <small className="text-xs text-text-3">{step.detail}</small>}
            {step.body && <div className="mt-2.5">{step.body}</div>}
          </div>
        </li>
      ))}
    </ol>
  )
}
