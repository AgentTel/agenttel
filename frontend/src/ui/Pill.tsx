import type { ReactNode } from 'react'
import { cn } from '@/lib/utils'
import { STATUS_LABEL, type StatusWord } from './status'

export type PillTone = 'ok' | 'warn' | 'bad' | 'wu' | 'nodata' | 'info'
/** Each status has its own dot shape as well as its colour, so it reads in greyscale (WCAG 1.4.1). */
export type PillDot = 'solid' | 'hollow' | 'dashed' | 'none'

const TONE: Record<PillTone, string> = {
  ok: 'bg-ok-soft text-ok-text',
  warn: 'bg-warn-soft text-warn-text',
  bad: 'bg-bad-soft text-bad-text',
  wu: 'bg-wu-soft text-wu-text',
  nodata: 'bg-surface-2 text-text-3',
  info: 'bg-accent-soft text-accent-text',
}

const DOT: Record<Exclude<PillDot, 'none'>, string> = {
  solid: 'h-[7px] w-[7px] bg-current',
  hollow: 'h-[7px] w-[7px] border-[1.5px] border-current',
  dashed: 'h-[7px] w-[7px] border-[1.5px] border-dashed border-current',
}

export interface PillProps {
  tone: PillTone
  dot?: PillDot
  className?: string
  children: ReactNode
}

/** A small rounded label. Green, amber and red tones mean SLO state only (DS1). */
export function Pill({ tone, dot = 'solid', className, children }: PillProps) {
  return (
    <span
      className={cn(
        'inline-flex h-[22px] items-center gap-1.5 whitespace-nowrap rounded-full px-[9px] text-xs font-medium',
        TONE[tone],
        className,
      )}
    >
      {dot !== 'none' && <span aria-hidden="true" className={cn('flex-none rounded-full', DOT[dot])} />}
      {children}
    </span>
  )
}

const STATUS_PILL: Record<Exclude<StatusWord, 'no_slo'>, { tone: PillTone; dot: PillDot }> = {
  healthy: { tone: 'ok', dot: 'solid' },
  at_risk: { tone: 'warn', dot: 'solid' },
  breached: { tone: 'bad', dot: 'solid' },
  stale: { tone: 'nodata', dot: 'dashed' },
  warming_up: { tone: 'wu', dot: 'hollow' },
  no_data: { tone: 'nodata', dot: 'dashed' },
}

/** An SLO's or a service's status, in one of its words (or "No SLO"). */
export function StatusPill({ status, className }: { status: StatusWord; className?: string }) {
  if (status === 'no_slo') {
    return <span className={cn('whitespace-nowrap text-[12.5px] text-text-3', className)}>{STATUS_LABEL.no_slo}</span>
  }
  const { tone, dot } = STATUS_PILL[status]
  return (
    <Pill tone={tone} dot={dot} className={className}>
      {STATUS_LABEL[status]}
    </Pill>
  )
}

/** A neutral label, such as the agent that made a proposal. */
export function Tag({ children, className }: { children: ReactNode; className?: string }) {
  return (
    <Pill tone="info" dot="none" className={className}>
      {children}
    </Pill>
  )
}
