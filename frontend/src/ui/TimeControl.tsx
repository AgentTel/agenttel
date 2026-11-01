import { useId, useRef, useState, type FormEvent } from 'react'
import * as Popover from '@radix-ui/react-popover'
import { Clock } from 'lucide-react'
import { usePageMaxRange, usePagePresets, useTimeRange } from '@/contexts/TimeRangeContext'
import {
  PRESETS,
  TYPING_HINT,
  pagePresetFor,
  paramsError,
  parseTypedRange,
  presetFor,
  rangeOverPageLimit,
  shortRangeLabel,
  type PagePreset,
} from '@/lib/time-range'
import { cn } from '@/lib/utils'

const FOCUS =
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent'

/** The usual list, as page presets: every one ends now. */
const USUAL: PagePreset[] = PRESETS.map(p => ({ label: p.label, hint: p.shortcut, range: () => ({ from: p.from, to: 'now' }) }))

/**
 * The one time control, in the top bar, for every page (decision D2). Presets, typed
 * ranges (3h, 2d, Oct 20 - Oct 22), live or paused; the range lives in the URL. A page
 * can offer its own presets instead (the Report's "Last week").
 */
export function TimeControl({ className }: { className?: string }) {
  const { from, to, live, label, setRange, setLive } = useTimeRange()
  const pagePresets = usePagePresets()
  const maxRangeMs = usePageMaxRange()
  const [open, setOpen] = useState(false)
  const [text, setText] = useState('')
  const [error, setError] = useState<string | null>(null)
  const inputRef = useRef<HTMLInputElement>(null)
  const errorId = useId()
  const now = new Date()
  const choices = pagePresets ?? USUAL
  const selected = pagePresets ? pagePresetFor(pagePresets, from, to, now) : null
  const selectedUsual = pagePresets ? null : presetFor(from, to)
  // "Last week" reads better than its dates, on a phone too
  const shown = selected?.label ?? label
  const short = shortRangeLabel(from, to)
  const phoneLabel = selected && short === 'Range' ? selected.label : short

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
    const problem = typed
      ? paramsError(typed.from, typed.to, now) ??
        (maxRangeMs == null ? null : rangeOverPageLimit(typed.from, typed.to, maxRangeMs, now))
      : TYPING_HINT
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
          aria-label={`Time range: ${shown}, ${live ? 'live' : 'paused'}`}
          className={cn(
            'inline-flex h-control flex-none items-center gap-2 whitespace-nowrap rounded-lg border border-line-strong bg-surface px-2.5 text-[13px] text-text transition-colors hover:bg-surface-2',
            FOCUS,
            className,
          )}
        >
          <Clock size={14} aria-hidden="true" className="text-text-3" />
          {/* A phone's top bar has room for "6h", not "Oct 20 – Oct 22"; the name says it in full */}
          <span className="hidden sm:inline">{shown}</span>
          <span aria-hidden="true" className="sm:hidden">{phoneLabel}</span>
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
            {choices.map(p => {
              const on = pagePresets ? selected === p : selectedUsual?.label === p.label
              return (
                <button
                  key={p.label}
                  type="button"
                  aria-pressed={on}
                  onClick={() => {
                    const r = p.range(new Date())
                    choose(r.from, r.to)
                  }}
                  className={cn(
                    'flex h-control items-center justify-between rounded-lg px-2.5 text-left text-[13px] transition-colors',
                    FOCUS,
                    on ? 'bg-accent-soft text-accent-text' : 'text-text hover:bg-surface-2',
                  )}
                >
                  {p.label}
                  {/* What you'd type for it; the button's name stays the label */}
                  <span aria-hidden="true" className="font-mono text-[11px] text-text-3">
                    {p.hint}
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
