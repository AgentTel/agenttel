import type { ReactNode } from 'react'
import { cn } from '@/lib/utils'

export type BannerTone = 'neutral' | 'info' | 'warn'

const TONE: Record<BannerTone, { box: string; icon: string; mark: string }> = {
  neutral: { box: 'border-line bg-surface-2', icon: 'bg-text-3 text-surface', mark: 'i' },
  info: {
    box: 'border-[color-mix(in_srgb,var(--accent)_35%,transparent)] bg-accent-soft',
    icon: 'bg-accent text-on-accent',
    mark: 'i',
  },
  warn: {
    box: 'border-[color-mix(in_srgb,var(--warn)_45%,transparent)] bg-warn-soft',
    icon: 'bg-warn text-surface',
    mark: '!',
  },
}

export interface BannerProps {
  tone?: BannerTone
  /** The condition, in a few words: "Rules mode." */
  title: ReactNode
  /** What it means and what to do about it. */
  children?: ReactNode
  /** One action, such as a link to Settings. */
  action?: ReactNode
  className?: string
}

/**
 * A lasting condition, on the page it affects. Not for routine system chatter,
 * and not for confirming something you just did (that's a toast).
 */
export function Banner({ tone = 'neutral', title, children, action, className }: BannerProps) {
  const t = TONE[tone]
  return (
    <div className={cn('flex items-start gap-2.5 rounded-lg border px-3 py-2.5 text-[13px]', t.box, className)}>
      <span
        aria-hidden="true"
        className={cn('mt-px grid h-[18px] w-[18px] flex-none place-items-center rounded-full text-[11px] font-bold', t.icon)}
      >
        {t.mark}
      </span>
      <p className="min-w-0 flex-1 text-text-2">
        <b className="font-medium text-text">{title}</b>
        {children && <> {children}</>}
      </p>
      {action && <div className="flex-none">{action}</div>}
    </div>
  )
}
