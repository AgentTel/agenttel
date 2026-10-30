import { useEffect, useId, useState } from 'react'
import type { SloInfo } from '@/api/client'
import { Modal } from '@/components/Modal'
import { useEditSloTarget } from '@/hooks/useSloAgent'
import { formatHours, formatMs, formatSloTarget } from '@/lib/format'
import { cn } from '@/lib/utils'
import { Button } from '@/ui'
import { sloKind, sloTargetText, sloTitle, type SloKind } from './sloText'

/** The API wants a reason of at least this many characters; an empty one gets a default. */
const MIN_REASON = 5
const DEFAULT_REASON = 'Changed on the SLO page'

/**
 * What someone typed as a target, in the SLO's unit: a percentage for availability
 * (the API takes the fraction), whole milliseconds for latency. The dialog used to
 * show 97.89% and take 0.9789 (audit C7): one unit now, checked as you type.
 */
export function parseTarget(kind: SloKind, raw: string): { value: number | null; error: string } {
  const text = raw.trim()
  if (kind === 'latency') {
    const t = text.replace(/\s*ms$/i, '')
    if (!t) return { value: null, error: 'Enter a target in milliseconds.' }
    if (!/^\d+$/.test(t)) return { value: null, error: 'Enter whole milliseconds, like 750.' }
    if (Number(t) <= 0) return { value: null, error: 'Enter a target above 0 ms.' }
    return { value: Number(t), error: '' }
  }
  const t = text.replace(/\s*%$/, '').replace(',', '.')
  if (!t) return { value: null, error: 'Enter a target, like 99.9.' }
  if (!/^\d+(\.\d+)?$/.test(t)) return { value: null, error: 'Enter a number, like 99.9.' }
  const n = Number(t)
  if (n < 1) {
    return { value: null, error: `That looks like a fraction. Enter a percentage: for ${t}, type ${Number((n * 100).toFixed(3))}.` }
  }
  if (n < 90 || n > 99.999) return { value: null, error: 'Enter a value between 90% and 99.999%.' }
  if ((t.split('.')[1] ?? '').length > 3) return { value: null, error: 'Use at most 3 decimal places.' }
  return { value: Math.round(n * 1000) / 100_000, error: '' }
}

/** The target as it's typed back: "99.9" for 0.999, "725" for latency. */
function targetInput(slo: Pick<SloInfo, 'slo_type' | 'target'>): string {
  return sloKind(slo) === 'latency' ? String(slo.target) : String(Number((slo.target * 100).toFixed(3)))
}

export interface ModifyTargetDialogProps {
  open: boolean
  onClose: () => void
  slo: SloInfo
  /** The last hour's p99 (latency SLOs), for the line under the field. */
  p99Ms?: number | null
}

export function ModifyTargetDialog({ open, onClose, slo, p99Ms }: ModifyTargetDialogProps) {
  const kind = sloKind(slo)
  const edit = useEditSloTarget()
  const [raw, setRaw] = useState(() => targetInput(slo))
  const [reason, setReason] = useState('')
  const ids = useId()

  // Each opening starts from the current target
  useEffect(() => {
    if (open) {
      setRaw(targetInput(slo))
      setReason('')
    }
  }, [open, slo])

  const { value, error } = parseTarget(kind, raw)
  const same = value != null && Math.abs(value - slo.target) < 1e-9
  const reasonText = reason.trim()
  const reasonError = reasonText && reasonText.length < MIN_REASON ? `Write at least ${MIN_REASON} characters, or leave it empty.` : ''
  const canSave = value != null && !same && !reasonError && !edit.isPending

  const save = () => {
    if (!canSave || value == null) return
    edit.mutate({ sloId: slo.id, body: { target: value, reason: reasonText || DEFAULT_REASON } }, { onSuccess: onClose })
  }

  let live = ''
  if (value != null) {
    const pre = same ? 'Same as the current target. ' : ''
    if (kind === 'latency') {
      live =
        p99Ms != null
          ? `${pre}The last hour's p99 was ${formatMs(p99Ms)}, ${formatMs(Math.abs(value - p99Ms))} ${p99Ms <= value ? 'under' : 'over'} ${formatMs(value)}.`
          : `${pre}No requests in the last hour to compare with.`
    } else {
      const allowed = 1 - value
      live =
        `${pre}${formatSloTarget('availability', value)} allows ${Number((allowed * 100).toFixed(3))}% of requests to fail: ` +
        `about ${formatHours(allowed * slo.window_days * 24)} of full outage in ${slo.window_days} days.`
    }
  }

  const field = `${ids}-target`
  const hint = `${ids}-hint`
  const err = `${ids}-error`
  const liveId = `${ids}-live`
  const reasonId = `${ids}-reason`

  return (
    <Modal open={open} onClose={onClose} title="Modify target" description={`${sloTitle(slo)} · ${slo.service_name}`}>
      {/* Not a form: the read-only rule lives on the opener, and Enter saves from the field */}
      <div className="space-y-3 text-[13px]">
        <p className="text-text-2">
          Current target <b className="font-semibold tabular-nums text-text">{sloTargetText(slo)}</b>
        </p>
        <div>
          <label htmlFor={field} className="mb-1 block font-medium text-text">
            {kind === 'latency' ? 'New p99 target' : 'New availability target'}
          </label>
          <div
            className={cn(
              'flex h-control items-center rounded-lg border bg-surface px-3 focus-within:outline focus-within:outline-2 focus-within:outline-accent',
              error ? 'border-bad' : 'border-line-strong',
            )}
          >
            <input
              id={field}
              value={raw}
              onChange={e => setRaw(e.target.value)}
              onKeyDown={e => {
                if (e.key === 'Enter') save()
              }}
              inputMode={kind === 'latency' ? 'numeric' : 'decimal'}
              autoComplete="off"
              spellCheck={false}
              aria-invalid={error ? true : undefined}
              aria-describedby={`${hint} ${err} ${liveId}`}
              className="min-w-0 flex-1 bg-transparent tabular-nums text-text outline-none"
            />
            <span aria-hidden="true" className="text-text-3">
              {kind === 'latency' ? 'ms' : '%'}
            </span>
          </div>
          <p id={hint} className="mt-1 text-xs text-text-3">
            {kind === 'latency' ? 'Whole milliseconds, above 0.' : 'Between 90% and 99.999%.'}
          </p>
          <p id={err} role="alert" className="mt-1 text-xs text-bad-text empty:hidden">
            {error}
          </p>
          <p id={liveId} aria-live="polite" className="mt-1.5 text-text-2 empty:hidden">
            {live}
          </p>
        </div>
        <div>
          <label htmlFor={reasonId} className="mb-1 block font-medium text-text">
            Reason <span className="font-normal text-text-3">(optional, saved in the audit log)</span>
          </label>
          <input
            id={reasonId}
            value={reason}
            onChange={e => setReason(e.target.value)}
            autoComplete="off"
            placeholder="For example: retries landed, tighten to 99%"
            aria-invalid={reasonError ? true : undefined}
            className="h-control w-full rounded-lg border border-line-strong bg-surface px-3 text-text placeholder:text-text-3 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent"
          />
          {reasonError && <p className="mt-1 text-xs text-bad-text">{reasonError}</p>}
        </div>
        <div className="flex justify-end gap-2 pt-1">
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="primary" write disabled={!canSave} onClick={save}>
            {edit.isPending ? 'Saving…' : 'Save target'}
          </Button>
        </div>
      </div>
    </Modal>
  )
}
