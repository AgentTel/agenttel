import { useEffect, useId, useMemo, useState, type ReactNode, type RefObject } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { api } from '@/api/client'
import { Modal } from '@/components/Modal'
import { useService, useServices } from '@/hooks/useServices'
import { useSlos } from '@/hooks/useSlos'
import { formatHours, formatObjective, formatSloTarget, formatThreshold } from '@/lib/format'
import { cn } from '@/lib/utils'
import { Button, toastDone, toastFailed } from '@/ui'
import { UnitInput } from './ModifyTargetDialog'
import { PreviewFacts } from './PreviewFacts'
import {
  availabilityHint,
  objectiveHint,
  parseAvailabilityTarget,
  parseObjective,
  parseThreshold,
  previewStatement,
  thresholdHint,
  useSloPreview,
  useSloRules,
} from './sloForm'
import { sloKind, type SloKind } from './sloText'

const DEFAULT_TARGET: Record<SloKind, string> = { availability: '99.9', latency: '500' }
const CHECKED = { service: false, operation: false }

const FIELD =
  'h-control w-full rounded-lg border border-line-strong bg-surface px-3 text-[13px] text-text ' +
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent disabled:opacity-[.45]'

/**
 * Create an SLO by hand. Most arrive as the SLO agent's proposals in Decisions; this
 * is for the one you already know you want. One unit per type, checked as you type.
 * `initial` fills in Service and Operation as it opens, for a link to it; each is dropped
 * if its list, once loaded, doesn't offer it. `returnFocus` is where focus goes back on
 * close, for an opening that nothing on the page had focus for, as a link's has.
 */
export function CreateSloDialog({
  open,
  onClose,
  initial,
  returnFocus,
}: {
  open: boolean
  onClose: () => void
  initial?: { service?: string; operation?: string }
  returnFocus?: RefObject<HTMLElement>
}) {
  const queryClient = useQueryClient()
  const navigate = useNavigate()
  const services = useServices()
  const ids = useId()
  const initialService = initial?.service ?? ''
  const initialOperation = initial?.operation ?? ''
  const [service, setService] = useState('')
  const [operation, setOperation] = useState('')
  // Which initial values wait for their list to load, to show whether it offers them
  const [unchecked, setUnchecked] = useState(CHECKED)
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
  // With nothing to choose, the hint says what was seen: no operations at all, or none that serve requests.
  // Nothing while the service's detail loads or when it didn't load: then nobody knows what was seen.
  const operationsHint =
    !service || !detail.isSuccess || operations.length > 0
      ? undefined
      : (detail.data?.operations ?? []).length === 0
        ? 'No operations seen for this service yet.'
        : 'No operations that serve requests seen for this service yet.'

  useEffect(() => {
    // Closed, nothing waits: a check left over from the last time it was open would undo the next opening's values
    if (!open) {
      setUnchecked(CHECKED)
      return
    }
    setService(initialService)
    setOperation(initialOperation)
    setUnchecked({ service: !!initialService, operation: !!initialOperation })
    setKind('availability')
    setRaw(DEFAULT_TARGET.availability)
    setTypedObjective(null)
    setWindowDays(30)
    setLeaving(false)
  }, [open, initialService, initialOperation])

  // An initial value its list doesn't offer, once that list has loaded (or failed to), isn't kept: the field shows
  // nothing chosen, and nothing it doesn't show is saved. Until then it waits, to apply once the list is in.
  const servicesSettled = services.data != null || !!services.isError
  const detailSettled = detail.data != null || !!detail.isError
  useEffect(() => {
    if (!open) return
    if (unchecked.service) {
      if (!servicesSettled) return
      const listed = (services.data ?? []).some(s => s.name === service)
      if (!listed) {
        setService('')
        setOperation('')
      }
      setUnchecked({ service: false, operation: listed && unchecked.operation })
    } else if (unchecked.operation) {
      if (service && !detailSettled) return
      if (!service || !operations.includes(operation)) setOperation('')
      setUnchecked(CHECKED)
    }
  }, [open, unchecked, servicesSettled, services.data, service, detailSettled, operations, operation])

  const latency = kind === 'latency'
  const defaultObjective = rules ? String(Number((rules.latency_objective.default * 100).toFixed(3))) : ''
  const rawObjective = typedObjective ?? defaultObjective
  const { value, error } = latency ? parseThreshold(raw, rules) : parseAvailabilityTarget(raw, rules)
  const parsedObjective = parseObjective(rawObjective, rules)
  const objective = latency ? parsedObjective.value : null
  // The default hasn't loaded yet: nothing wrong has been typed
  const objectiveError = latency && (typedObjective != null || rules) ? parsedObjective.error : ''
  const valid = value != null && (!latency || objective != null)
  // An initial value still waiting for its list isn't on screen yet, so it can't be saved until it is
  const canSave = !!service && !!operation && valid && !saving && !unchecked.service && !unchecked.operation
  const preview = useSloPreview(
    open && service && operation && valid
      ? {
          service_name: service,
          operation_name: operation,
          slo_type: kind,
          target: value,
          ...(objective != null ? { objective } : {}),
          window_days: windowDays,
        }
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
      returnFocus={returnFocus}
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
            {preview && <PreviewFacts windowDays={windowDays} preview={preview} threshold={null} warningsStart />}
          </p>
        )}
        {valid && latency && objective != null && (
          <p aria-live="polite" className="rounded-lg bg-surface-2 px-2.5 py-2 text-text-2">
            <b className="font-semibold text-text">{previewStatement('latency', value, objective)}</b> allows{' '}
            {formatObjective(1 - objective)} of requests to be slower.
            {preview && <PreviewFacts windowDays={windowDays} preview={preview} threshold={formatThreshold(value)} warningsStart />}
          </p>
        )}
        {open && service && operation && <AlreadyThere service={service} operation={operation} kind={kind} />}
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

/** Names the SLOs of this kind already on the operation: creating another is allowed, and doesn't replace them. */
function AlreadyThere({ service, operation, kind }: { service: string; operation: string; kind: SloKind }) {
  const slos = useSlos()
  const targets = (slos.data ?? [])
    .filter(s => s.service_name === service && s.operation_name === operation && sloKind(s) === kind)
    .map(s => s.statement_short)
  if (!targets.length) return null
  const last = targets[targets.length - 1]
  return (
    <p aria-live="polite" className="text-text-2">
      {targets.length === 1
        ? `${operation} already has ${kind === 'latency' ? 'a latency' : 'an availability'} SLO at ${last}. This one is added beside it.`
        : `${operation} already has ${targets.length} ${kind} SLOs, at ${targets.slice(0, -1).join(', ')} and ${last}. This one is added beside them.`}
    </p>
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
