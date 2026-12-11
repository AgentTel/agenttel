import { useEffect, useId, useMemo, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { api } from '@/api/client'
import { Modal } from '@/components/Modal'
import { useService, useServices } from '@/hooks/useServices'
import { formatHours, formatObjective, formatSli, formatSloTarget, formatThreshold, formatWhen } from '@/lib/format'
import { cn } from '@/lib/utils'
import { Button, toastDone, toastFailed } from '@/ui'
import { UnitInput } from './ModifyTargetDialog'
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
import type { SloKind } from './sloText'

const DEFAULT_TARGET: Record<SloKind, string> = { availability: '99.9', latency: '500' }

const FIELD =
  'h-control w-full rounded-lg border border-line-strong bg-surface px-3 text-[13px] text-text ' +
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent disabled:opacity-[.45]'

/**
 * Create an SLO by hand. Most arrive as the SLO agent's proposals in Decisions; this
 * is for the one you already know you want. One unit per type, checked as you type.
 */
export function CreateSloDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const queryClient = useQueryClient()
  const navigate = useNavigate()
  const services = useServices()
  const ids = useId()
  const [service, setService] = useState('')
  const [operation, setOperation] = useState('')
  const [kind, setKind] = useState<SloKind>('availability')
  const [raw, setRaw] = useState(DEFAULT_TARGET.availability)
  // Null until someone types: the rules' default, once they've loaded
  const [typedObjective, setTypedObjective] = useState<string | null>(null)
  const [windowDays, setWindowDays] = useState<number>(30)
  const [saving, setSaving] = useState(false)
  // Set as a save opens the new SLO's page: that close leaves this page, so focus goes back to nothing on it, though a
  // lazy page keeps this one on screen while its code loads
  const [leaving, setLeaving] = useState(false)
  const detail = useService(service)
  const rules = useSloRules()
  // Only where requests come in, by the server's rule (is_entry): never a call out or inner work
  const operations = useMemo(
    () =>
      (detail.data?.operations ?? [])
        .filter(op => op.is_entry)
        .map(op => op.name)
        .sort(),
    [detail.data],
  )
  // With nothing to choose, the hint says what was seen: no operations at all, or none that serve requests (UX, PR 452).
  // Nothing while the service's detail loads or when it didn't load: then nobody knows what was seen.
  const operationsHint =
    !service || !detail.isSuccess || operations.length > 0
      ? undefined
      : (detail.data?.operations ?? []).length === 0
        ? 'No operations seen for this service yet.'
        : 'No operations that serve requests seen for this service yet.'

  useEffect(() => {
    if (!open) return
    setService('')
    setOperation('')
    setKind('availability')
    setRaw(DEFAULT_TARGET.availability)
    setTypedObjective(null)
    setWindowDays(30)
    setLeaving(false)
  }, [open])

  const latency = kind === 'latency'
  const defaultObjective = rules ? String(Number((rules.latency_objective.default * 100).toFixed(3))) : ''
  const rawObjective = typedObjective ?? defaultObjective
  const { value, error } = latency ? parseThreshold(raw, rules) : parseAvailabilityTarget(raw, rules)
  const parsedObjective = parseObjective(rawObjective, rules)
  const objective = latency ? parsedObjective.value : null
  // The default hasn't loaded yet: nothing wrong has been typed
  const objectiveError = latency && (typedObjective != null || rules) ? parsedObjective.error : ''
  const valid = value != null && (!latency || objective != null)
  const canSave = !!service && !!operation && valid && !saving
  const preview = useSloPreview(
    open && latency && service && operation && valid && objective != null
      ? { service_name: service, operation_name: operation, slo_type: kind, target: value, objective, window_days: windowDays }
      : null,
  )
  const name = service && operation ? `${service} ${operation} ${kind}` : ''

  const save = async () => {
    if (!canSave || value == null) return
    setSaving(true)
    try {
      const slo = await api.createSlo({
        name,
        service_name: service,
        operation_name: operation,
        slo_type: kind,
        target: value,
        ...(objective != null ? { objective } : {}),
        window_days: windowDays,
      })
      for (const key of ['slos', 'slos-paginated']) queryClient.invalidateQueries({ queryKey: [key] })
      toastDone(`Created the SLO for ${operation}`, { detail: 'Burn alerts can fire once their windows fill. Budget warnings start after 24 hours of history.' })
      setLeaving(true)
      onClose()
      navigate(`/slos/${slo.id}`)
    } catch (err) {
      toastFailed("Couldn't create the SLO", err instanceof Error ? err.message : undefined)
    } finally {
      setSaving(false)
    }
  }

  return (
    <Modal
      open={open}
      onClose={onClose}
      title="Create SLO"
      description="The SLO agent proposes SLOs from traffic in Decisions; create one here when you already know the target."
      restoreFocus={!leaving}
    >
      <div className="space-y-3 text-[13px]">
        <Field label="Service" htmlFor={`${ids}-service`}>
          <select
            id={`${ids}-service`}
            value={service}
            onChange={e => {
              setService(e.target.value)
              setOperation('')
            }}
            className={FIELD}
          >
            <option value="">Choose a service</option>
            {(services.data ?? []).map(s => (
              <option key={s.name} value={s.name}>
                {s.name}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Operation" htmlFor={`${ids}-operation`} hint={operationsHint}>
          <select
            id={`${ids}-operation`}
            value={operation}
            disabled={!service || operations.length === 0}
            onChange={e => setOperation(e.target.value)}
            className={FIELD}
          >
            <option value="">{service ? 'Choose an operation' : 'Choose a service first'}</option>
            {operations.map(op => (
              <option key={op} value={op}>
                {op}
              </option>
            ))}
          </select>
        </Field>
        <fieldset>
          <legend className="mb-1 font-medium text-text">Type</legend>
          <div className="inline-flex rounded-lg border border-line-strong p-0.5">
            {(['availability', 'latency'] as const).map(k => (
              <label
                key={k}
                className={cn(
                  'cursor-pointer rounded-md px-3 py-1 has-[:focus-visible]:outline has-[:focus-visible]:outline-2 has-[:focus-visible]:outline-accent',
                  kind === k ? 'bg-accent-soft font-medium text-accent-text' : 'text-text-2 hover:text-text',
                )}
              >
                <input
                  type="radio"
                  name={`${ids}-kind`}
                  value={k}
                  checked={kind === k}
                  onChange={() => {
                    setKind(k)
                    setRaw(DEFAULT_TARGET[k])
                  }}
                  className="sr-only"
                />
                {k === 'availability' ? 'Availability' : 'Latency'}
              </label>
            ))}
          </div>
        </fieldset>
        {latency && (
          <Field label="Threshold" htmlFor={`${ids}-target`} hint={thresholdHint(rules)} error={error}>
            <UnitInput
              id={`${ids}-target`}
              value={raw}
              onChange={setRaw}
              unit="ms"
              invalid={!!error}
              describedBy={`${ids}-target-hint ${ids}-target-error`}
            />
          </Field>
        )}
        <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_auto]">
          {latency ? (
            <Field label="Objective" htmlFor={`${ids}-objective`} hint={objectiveHint(rules)} error={objectiveError}>
              <UnitInput
                id={`${ids}-objective`}
                value={rawObjective}
                onChange={setTypedObjective}
                unit="%"
                invalid={!!objectiveError}
                describedBy={`${ids}-objective-hint ${ids}-objective-error`}
              />
            </Field>
          ) : (
            <Field label="Availability target" htmlFor={`${ids}-target`} hint={availabilityHint(rules)} error={error}>
              <UnitInput
                id={`${ids}-target`}
                value={raw}
                onChange={setRaw}
                unit="%"
                invalid={!!error}
                describedBy={`${ids}-target-hint ${ids}-target-error`}
              />
            </Field>
          )}
          <Field label="Window" htmlFor={`${ids}-window`}>
            <select
              id={`${ids}-window`}
              value={windowDays}
              onChange={e => setWindowDays(Number(e.target.value))}
              className={cn(FIELD, 'sm:w-32')}
            >
              {(rules?.window_days ?? [windowDays]).map(d => (
                <option key={d} value={d}>
                  {d} days
                </option>
              ))}
            </select>
          </Field>
        </div>
        {valid && !latency && (
          <p aria-live="polite" className="text-text-2">
            {formatSloTarget('availability', value)} allows about {formatHours((1 - value) * windowDays * 24)} of full outage
            in {windowDays} days.
          </p>
        )}
        {valid && latency && objective != null && (
          <p aria-live="polite" className="rounded-lg bg-surface-2 px-2.5 py-2 text-text-2">
            <b className="font-semibold text-text">{previewStatement('latency', value, objective)}</b> allows{' '}
            {formatObjective(1 - objective)} of requests to be slower.
            {preview &&
              (preview.has_data
                ? ` Over ${previewSpan(preview, windowDays)}, ${formatSli(preview)} were under ${formatThreshold(value)}.${preview.warming_up_until ? ` Budget warnings start ${formatWhen(preview.warming_up_until)}.` : ''}`
                : ` No requests in ${windowDays} days, so there is nothing to compare.`)}
          </p>
        )}
        <div className="flex justify-end gap-2 pt-1">
          <Button onClick={onClose}>Cancel</Button>
          <Button variant="primary" write disabled={!canSave} onClick={() => void save()}>
            {saving ? 'Creating…' : 'Create SLO'}
          </Button>
        </div>
      </div>
    </Modal>
  )
}

function Field({
  label,
  htmlFor,
  hint,
  error,
  children,
}: {
  label: string
  htmlFor: string
  hint?: string
  error?: string
  children: ReactNode
}) {
  return (
    <div>
      <label htmlFor={htmlFor} className="mb-1 block font-medium text-text">
        {label}
      </label>
      {children}
      {hint && (
        <p id={`${htmlFor}-hint`} className="mt-1 text-xs text-text-3">
          {hint}
        </p>
      )}
      {error && (
        <p id={`${htmlFor}-error`} role="alert" className="mt-1 text-xs text-bad-text">
          {error}
        </p>
      )}
    </div>
  )
}
