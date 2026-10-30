import { useId, useRef, useState, type FormEvent } from 'react'
import * as Popover from '@radix-ui/react-popover'
import { Clock } from 'lucide-react'
import { useTimeRange } from '@/contexts/TimeRangeContext'
import { PRESETS, TYPING_HINT, paramsError, parseTypedRange, presetFor, shortRangeLabel } from '@/lib/time-range'
import { cn } from '@/lib/utils'

const FOCUS =
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent'

/**
 * The one time control, in the top bar, for every page (decision D2). Presets, typed
 * ranges (3h, 2d, Oct 20 - Oct 22), live or paused; the range lives in the URL.
 */
export function TimeControl({ className }: { className?: string }) {
  const { from, to, live, label, setRange, setLive } = useTimeRange()
  const [open, setOpen] = useState(false)
  const [text, setText] = useState('')
  const [error, setError] = useState<string | null>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const errorId = useId()
  const selected = presetFor(from, to)

  const onOpenChange = (next: boolean) => {
    setOpen(next)
    if (!next) {
      setText('')
      setError(null)
    }
  }

  const choose = (nextFrom: string, nextTo: string) => {
    setRange(nextFrom, nextTo)
    onOpenChange(false)
  }

  const apply = (e: FormEvent) => {
    e.preventDefault()
    const now = new Date()
    const typed = parseTypedRange(text, now)
    const problem = typed ? paramsError(typed.from, typed.to, now) : TYPING_HINT
    if (problem || !typed) {
      setError(problem)
      return
    }
    choose(typed.from, typed.to)
  }

  return (
    <Popover.Root open={open} onOpenChange={onOpenChange}>
      <Popover.Trigger asChild>
        <button
          type="button"
          aria-label={`Time range: ${label}, ${live ? 'live' : 'paused'}`}
          className={cn(
            'inline-flex h-control flex-none items-center gap-2 whitespace-nowrap rounded-lg border border-line-strong bg-surface px-2.5 text-[13px] text-text transition-colors hover:bg-surface-2',
            FOCUS,
            className,
          )}
        >
          <Clock size={14} aria-hidden="true" className="text-text-3" />
          {/* A phone's top bar has room for "6h", not "Oct 20 – Oct 22"; the name says it in full */}
          <span className="hidden sm:inline">{label}</span>
          <span aria-hidden="true" className="sm:hidden">{shortRangeLabel(from, to)}</span>
          <span
            aria-hidden="true"
            title={live ? 'Live: refreshes every 30 s' : 'Paused: a fixed range'}
            className={cn('h-[7px] w-[7px] rounded-full', live ? 'bg-ok' : 'bg-faint')}
          />
        </button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          align="end"
          sideOffset={6}
          aria-label="Time range"
          onOpenAutoFocus={e => {
            e.preventDefault()
            inputRef.current?.focus()
          }}
          className="z-50 w-[340px] max-w-[calc(100vw-48px)] rounded-token border border-line bg-surface p-3 text-text shadow-pop"
        >
          <form onSubmit={apply} noValidate>
            <input
              ref={inputRef}
              type="text"
              value={text}
              onChange={e => {
                setText(e.target.value)
                setError(null)
              }}
              placeholder="Type a range: 3h, 2d, Oct 20 - Oct 22"
              aria-label="Type a range"
              aria-invalid={error ? true : undefined}
              aria-describedby={error ? errorId : undefined}
              autoComplete="off"
              spellCheck={false}
              className="h-control w-full rounded-lg border border-line-strong bg-surface px-2.5 text-[13px] text-text placeholder:text-text-3 focus-visible:border-accent focus-visible:outline-none"
            />
            {error && (
              <p id={errorId} role="alert" className="mt-1.5 text-xs text-bad-text">
                {error}
              </p>
            )}
          </form>

          <div role="group" aria-label="Presets" className="mt-3 grid grid-cols-2 gap-1">
            {PRESETS.map(p => {
              const on = selected?.ms === p.ms
              return (
                <button
                  key={p.from}
                  type="button"
                  aria-pressed={on}
                  onClick={() => choose(p.from, 'now')}
                  className={cn(
                    'flex h-control items-center justify-between rounded-lg px-2.5 text-left text-[13px] transition-colors',
                    FOCUS,
                    on ? 'bg-accent-soft text-accent-text' : 'text-text hover:bg-surface-2',
                  )}
                >
                  {p.label}
                  {/* What you'd type for it; the button's name stays the label */}
                  <span aria-hidden="true" className="font-mono text-[11px] text-text-3">
                    {p.shortcut}
                  </span>
                </button>
              )
            })}
          </div>

          <div className="mt-3 flex items-center justify-between border-t border-line pt-2.5 text-xs text-text-3">
            <label className="inline-flex cursor-pointer items-center gap-1.5">
              <input
                type="checkbox"
                checked={live}
                onChange={e => setLive(e.target.checked)}
                className="accent-accent"
              />
              Live
            </label>
            <span title={Intl.DateTimeFormat().resolvedOptions().timeZone}>Local time</span>
          </div>
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  )
}
