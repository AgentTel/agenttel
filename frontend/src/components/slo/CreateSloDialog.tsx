import { useEffect, useId, useMemo, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { api } from '@/api/client'
import { Modal } from '@/components/Modal'
import { useService, useServices } from '@/hooks/useServices'
import { formatHours, formatSloTarget } from '@/lib/format'
import { cn } from '@/lib/utils'
import { Button, toastDone, toastFailed } from '@/ui'
import { parseTarget } from './ModifyTargetDialog'
import type { SloKind } from './sloText'

const WINDOWS = [7, 28, 30, 90] as const
const DEFAULT_TARGET: Record<SloKind, string> = { availability: '99.9', latency: '500' }

const FIELD =
  'h-control w-full rounded-lg border border-line-strong bg-surface px-3 text-[13px] text-text ' +
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent disabled:opacity-[.45]'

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
  const [windowDays, setWindowDays] = useState<number>(30)
  const [saving, setSaving] = useState(false)
  const detail = useService(service)
  // Only entry operations get SLOs; an operation with no recorded kind is offered too
  const operations = useMemo(
    () =>
      (detail.data?.operations ?? [])
        .filter(op => !op.span_kind || op.span_kind === 'SERVER')
        .map(op => op.name)
        .sort(),
    [detail.data],
  )

  useEffect(() => {
    if (!open) return
    setService('')
    setOperation('')
    setKind('availability')
    setRaw(DEFAULT_TARGET.availability)
    setWindowDays(30)
  }, [open])

  const { value, error } = parseTarget(kind, raw)
  const canSave = !!service && !!operation && value != null && !saving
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
        window_days: windowDays,
      })
      for (const key of ['slos', 'slos-paginated']) queryClient.invalidateQueries({ queryKey: [key] })
      toastDone(`Created the SLO for ${operation}`, { detail: 'Burn alerts can fire once their windows fill. Budget warnings start after 24 hours of history.' })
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
        <Field
          label="Operation"
          htmlFor={`${ids}-operation`}
          hint={service && !detail.isLoading && operations.length === 0 ? 'No operations seen for this service yet.' : undefined}
        >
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
                {k === 'availability' ? 'Availability' : 'Latency (p99)'}
              </label>
            ))}
          </div>
        </fieldset>
        <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_auto]">
          <Field
            label={kind === 'latency' ? 'p99 target' : 'Availability target'}
            htmlFor={`${ids}-target`}
            hint={kind === 'latency' ? 'Whole milliseconds, above 0.' : 'Between 90% and 99.999%.'}
            error={error}
          >
            <div
              className={cn(
                'flex h-control items-center rounded-lg border bg-surface px-3 focus-within:outline focus-within:outline-2 focus-within:outline-accent',
                error ? 'border-bad' : 'border-line-strong',
              )}
            >
              <input
                id={`${ids}-target`}
                value={raw}
                onChange={e => setRaw(e.target.value)}
                inputMode={kind === 'latency' ? 'numeric' : 'decimal'}
                autoComplete="off"
                aria-invalid={error ? true : undefined}
                aria-describedby={`${ids}-target-hint ${ids}-target-error`}
                className="min-w-0 flex-1 bg-transparent tabular-nums text-text outline-none"
              />
              <span aria-hidden="true" className="text-text-3">
                {kind === 'latency' ? 'ms' : '%'}
              </span>
            </div>
          </Field>
          <Field label="Window" htmlFor={`${ids}-window`}>
            <select
              id={`${ids}-window`}
              value={windowDays}
              onChange={e => setWindowDays(Number(e.target.value))}
              className={cn(FIELD, 'sm:w-32')}
            >
              {WINDOWS.map(d => (
                <option key={d} value={d}>
                  {d} days
                </option>
              ))}
            </select>
          </Field>
        </div>
        {value != null && kind === 'availability' && (
          <p aria-live="polite" className="text-text-2">
            {formatSloTarget('availability', value)} allows about {formatHours((1 - value) * windowDays * 24)} of full outage
            in {windowDays} days.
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
