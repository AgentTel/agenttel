import { useEffect, useState, type ReactNode } from 'react'
import { cn } from '@/lib/utils'

export type LiveTone = 'wait' | 'ok' | 'bad'

const DOT: Record<LiveTone, string> = { wait: 'bg-accent', ok: 'bg-ok', bad: 'bg-bad' }

/**
 * One line that says what the server sees right now: waiting (a pulsing dot),
 * arrived, or turned away. A status region, so a screen reader hears it change.
 */
export function LiveLine({ tone, children, className }: { tone: LiveTone; children: ReactNode; className?: string }) {
  return (
    <div
      role="status"
      className={cn(
        'flex gap-2 text-[13px] text-text-2',
        tone === 'bad' ? 'items-start' : 'flex-wrap items-center',
        className,
      )}
    >
      <span aria-hidden="true" className={cn('relative h-[9px] w-[9px] flex-none rounded-full', DOT[tone], tone === 'bad' && 'mt-[5px]')}>
        {tone === 'wait' && (
          <span className="absolute -inset-[5px] rounded-full border-2 border-accent opacity-35 motion-safe:animate-pulse-dot" />
        )}
      </span>
      {children}
    </div>
  )
}

/** "checked 2 s ago", counting up from the last answer, so a quiet line still looks alive. */
export function CheckedAgo({ at }: { at: number }) {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(timer)
  }, [])
  if (!at) return null
  const seconds = Math.max(0, Math.round((now - at) / 1000))
  // Hidden from screen readers: inside a status region it would be read out every second
  return (
    <span aria-hidden="true" className="text-xs text-text-3">
      checked {seconds} s ago
    </span>
  )
}
