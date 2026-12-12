import { useEffect, useId, useState, type ReactNode, type RefObject } from 'react'
import type { SloInfo, SloPreview } from '@/api/client'
import { Modal } from '@/components/Modal'
import { useEditSloTarget } from '@/hooks/useSloAgent'
import { formatBudgetLeft, formatCoverage, formatHours, formatSli, formatSloTarget, formatThreshold } from '@/lib/format'
import { cn } from '@/lib/utils'
import { Button, StatusPill } from '@/ui'
import {
  availabilityHint,
  previewSpan,
  objectiveHint,
  parseAvailabilityTarget,
  parseObjective,
  parseThreshold,
  previewStatement,
  thresholdHint,
  useSloPreview,
  useSloRules,
} from './sloForm'
import { alertName, sloKind, sloTitle } from './sloText'

/** The API wants a reason of at least this many characters; an empty one gets a default. */
const MIN_REASON = 5
const DEFAULT_REASON = 'Changed on the SLO page'

/** What the fields start from: "99.9" for 0.999, and a latency SLO's threshold and objective. */
function startingText(slo: SloInfo) {
  return sloKind(slo) === 'latency'
    ? { target: String(slo.threshold_ms ?? slo.target), objective: String(Number((slo.objective * 100).toFixed(3))) }
    : { target: String(Number((slo.target * 100).toFixed(3))), objective: '' }
}

export interface ModifyTargetDialogProps {
  open: boolean
  onClose: () => void
  slo: SloInfo
  /**
   * The button it opened from, focused again when it closes. Modal's own default, the element that had focus as it
   * opened, misses it after a click in Safari, which doesn't focus a button it clicks.
   */
  returnFocus: RefObject<HTMLElement>
}

export function ModifyTargetDialog({ open, onClose, slo, returnFocus }: ModifyTargetDialogProps) {
  const kind = sloKind(slo)
  const latency = kind === 'latency'
  const edit = useEditSloTarget()
  const rules = useSloRules()
  const [raw, setRaw] = useState(() => startingText(slo).target)
  const [rawObjective, setRawObjective] = useState(() => startingText(slo).objective)
  const [reason, setReason] = useState('')
  const ids = useId()

  // Each opening starts from the current target
  useEffect(() => {
    if (open) {
      const start = startingText(slo)
      setRaw(start.target)
      setRawObjective(start.objective)
      setReason('')
    }
  }, [open, slo])

  const { value, error } = latency ? parseThreshold(raw, rules) : parseAvailabilityTarget(raw, rules)
  const { value: objective, error: objectiveError } = latency ? parseObjective(rawObjective, rules) : { value: null, error: '' }
  const valid = value != null && (!latency || objective != null)
  const same =
    valid && Math.abs(value - slo.target) < 1e-9 && (objective == null || Math.abs(objective - slo.objective) < 1e-9)
  const reasonText = reason.trim()
  const reasonError = reasonText && reasonText.length < MIN_REASON ? `Write at least ${MIN_REASON} characters, or leave it empty.` : ''
  const canSave = valid && !same && !reasonError && !edit.isPending

  const preview = useSloPreview(
    open && valid
      ? {
          service_name: slo.service_name,
          operation_name: slo.operation_name,
          slo_type: slo.slo_type,
          target: value,
          ...(latency && objective != null ? { objective } : {}),
          slo_id: slo.id,
        }
      : null,
  )

  const save = () => {
    if (!canSave || value == null) return
    edit.mutate(
      {
        sloId: slo.id,
        body: { target: value, ...(latency && objective != null ? { objective } : {}), reason: reasonText || DEFAULT_REASON },
      },
      { onSuccess: onClose },
    )
  }

  const field = `${ids}-target`
  const hint = `${ids}-hint`
  const err = `${ids}-error`
  const objectiveField = `${ids}-objective`
  const liveId = `${ids}-live`
  const reasonId = `${ids}-reason`

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="Modify target"
      description={`${sloTitle(slo)} · ${slo.service_name}`}
      returnFocus={returnFocus}
    >
      {/* Not a form: the read-only rule lives on the opener, and Enter saves from the field */}
      <div className="space-y-3 text-[13px]">
        <p className="text-text-2">
          Current target <b className="font-semibold tabular-nums text-text">{slo.statement}</b>
        </p>
        <div>
          <label htmlFor={field} className="mb-1 block font-medium text-text">
            {latency ? 'Threshold' : 'New availability target'}
          </label>
          <UnitInput
            id={field}
            value={raw}
            onChange={setRaw}
            onEnter={save}
            unit={latency ? 'ms' : '%'}
            invalid={!!error}
            describedBy={`${hint} ${err} ${liveId}`}
          />
          <p id={hint} className="mt-1 text-xs text-text-3 empty:hidden">
            {latency ? thresholdHint(rules) : availabilityHint(rules)}
          </p>
          <p id={err} role="alert" className="mt-1 text-xs text-bad-text empty:hidden">
            {error}
          </p>
        </div>
        {latency && (
          <div>
            <label htmlFor={objectiveField} className="mb-1 block font-medium text-text">
              Objective
            </label>
            <UnitInput
              id={objectiveField}
              value={rawObjective}
              onChange={setRawObjective}
              onEnter={save}
              unit="%"
              invalid={!!objectiveError}
              describedBy={`${objectiveField}-hint ${objectiveField}-error ${liveId}`}
            />
            <p id={`${objectiveField}-hint`} className="mt-1 text-xs text-text-3">
              {objectiveHint(rules)}
            </p>
            <p id={`${objectiveField}-error`} role="alert" className="mt-1 text-xs text-bad-text empty:hidden">
              {objectiveError}
            </p>
          </div>
        )}
        <div id={liveId} aria-live="polite" className="rounded-lg bg-surface-2 px-2.5 py-2 text-text-2 empty:hidden">
          {valid && <LiveLine slo={slo} value={value} objective={objective} same={same} preview={preview} />}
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
            className="h-control w-full rounded-lg border border-line-strong bg-surface px-3 text-text placeholder:text-text-3 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent"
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

/** A field with its unit inside the box. */
export function UnitInput({
  id,
  value,
  onChange,
  onEnter,
  unit,
  invalid,
  describedBy,
}: {
  id: string
  value: string
  onChange: (value: string) => void
  onEnter?: () => void
  unit: string
  invalid: boolean
  describedBy: string
}) {
  return (
    <div
      className={cn(
        'flex h-control items-center rounded-lg border bg-surface px-3 focus-within:outline focus-within:outline-2 focus-within:outline-accent',
        invalid ? 'border-bad' : 'border-line-strong',
      )}
    >
      <input
        id={id}
        value={value}
        onChange={e => onChange(e.target.value)}
        onKeyDown={e => {
          if (e.key === 'Enter') onEnter?.()
        }}
        inputMode="decimal"
        autoComplete="off"
        spellCheck={false}
        aria-invalid={invalid ? true : undefined}
        aria-describedby={describedBy}
        className="min-w-0 flex-1 bg-transparent tabular-nums text-text outline-none"
      />
      <span aria-hidden="true" className="text-text-3">
        {unit}
      </span>
    </div>
  )
}

/**
 * What the typed target allows, from the numbers alone, then what it would measure now
 * when the preview has answered. Without an answer the first sentence stands alone.
 */
function LiveLine({
  slo,
  value,
  objective,
  same,
  preview,
}: {
  slo: SloInfo
  value: number
  objective: number | null
  same: boolean
  preview: SloPreview | null
}) {
  const latency = objective != null
  const pre = same ? 'Same as the current target. ' : ''
  const allowed = 1 - (latency ? objective : value)
  const allowedPct = `${Number((allowed * 100).toFixed(3))}%`
  return (
    <>
      {pre}
      {latency ? (
        <>
          <b className="font-semibold text-text">{previewStatement('latency', value, objective)}</b> allows {allowedPct} of requests to be slower.
        </>
      ) : (
        <>
          <b className="font-semibold text-text">{formatSloTarget('availability', value)}</b> allows {allowedPct} of requests to fail: about{' '}
          <b className="font-semibold text-text">{formatHours(allowed * slo.window_days * 24)}</b> of full outage in {slo.window_days} days.
        </>
      )}
      {preview && <PreviewFacts slo={slo} preview={preview} threshold={latency ? formatThreshold(value) : null} />}
    </>
  )
}

function PreviewFacts({ slo, preview, threshold }: { slo: SloInfo; preview: SloPreview; threshold: string | null }) {
  if (!preview.has_data) return <> No requests in {slo.window_days} days, so there is nothing to compare.</>
  const share: ReactNode = threshold
    ? `Over the window, ${formatSli(preview)} were under ${threshold}, so`
    : `At the current SLI of ${formatSli(preview)},`
  const firing = preview.firing_rows[0]
  const coverage = formatCoverage(preview.covered_from, slo.window_days)
  const measured = preview.warming_up ? `Budget measured over ${previewSpan(preview, slo.window_days)}.` : coverage ? `Budget ${coverage.text.charAt(0).toLowerCase()}${coverage.text.slice(1)}.` : null
  return (
    <>
      {' '}
      {share}{' '}
      {preview.budget_remaining != null && preview.budget_remaining > 0 ? (
        <>
          <b className="font-semibold text-text">{formatBudgetLeft(preview.budget_remaining)}</b> of the budget would be left
        </>
      ) : (
        'the budget would already be spent'
      )}
      {preview.status && (
        <>
          : <StatusPill status={preview.status} className="align-middle" />
        </>
      )}
      {firing && <> The {alertName(firing)} would fire.</>}
      {preview.low_traffic && <> Too few requests to act on, so no warning or freeze follows.</>}
      {measured && <span className="mt-0.5 block text-xs text-text-3">{measured}</span>}
    </>
  )
}
