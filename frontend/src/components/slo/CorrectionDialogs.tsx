import { forwardRef, useEffect, useId, useRef, useState, type RefObject } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import type { CorrectionWindowInfo, SloInfo } from '@/api/client'
import { Modal } from '@/components/Modal'
import { useCreateCorrectionWindow, useRemoveCorrectionWindow } from '@/hooks/useSloAgent'
import { asSentence, formatAtSpan, localInputToIso } from '@/lib/format'
import { Button } from '@/ui'
import { sloTitle } from './sloText'

/** The API wants a reason of at least this many characters, and at most 500. */
const MIN_REASON = 3
const MAX_REASON = 500

const FIELD =
  'h-control w-full min-w-0 rounded-lg border border-line-strong bg-surface px-3 text-[13px] text-text placeholder:text-text-3 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent'

/**
 * Add correction (mock 3d): a time left out of the budget and burn-rate alerts, with a written
 * reason. The route's own refusals (an overlap, the span, 90 days) show here, as it words them.
 */
export function AddCorrectionDialog({
  open,
  onClose,
  slo,
  returnFocus,
}: {
  open: boolean
  onClose: () => void
  slo: SloInfo
  /** The menu button it opened from: the menu item is gone by the time this closes. */
  returnFocus: RefObject<HTMLElement>
}) {
  const create = useCreateCorrectionWindow(slo.id)
  const ids = useId()
  // The first thing to fill in has focus, not the dialog's close button
  const startField = useRef<HTMLInputElement>(null)
  const [start, setStart] = useState('')
  const [end, setEnd] = useState('')
  const [reason, setReason] = useState('')
  const { reset } = create

  // Each opening starts empty, without the last one's refusal
  useEffect(() => {
    if (open) {
      setStart('')
      setEnd('')
      setReason('')
      reset()
    }
  }, [open, reset])

  const startIso = localInputToIso(start)
  const endIso = localInputToIso(end)
  const reasonText = reason.trim()
  const reasonError = reasonText && reasonText.length < MIN_REASON ? `Write at least ${MIN_REASON} characters.` : ''
  const canSave = !!startIso && !!endIso && reasonText.length >= MIN_REASON && !create.isPending

  const save = () => {
    if (!canSave || !startIso || !endIso) return
    create.mutate({ start: startIso, end: endIso, reason: reasonText }, { onSuccess: onClose })
  }
  // While it saves the dialog stays: the answer can take a while, and it says how it went
  const close = () => {
    if (!create.isPending) onClose()
  }

  const hint = `${ids}-hint`
  const err = `${ids}-error`
  return (
    <Modal open={open} onClose={close} title="Add correction" returnFocus={returnFocus} initialFocus={startField}>
      <div className="space-y-3 text-[13px]">
        <Dialog.Description className="text-text-2">
          Leaves this time out of the budget and burn-rate alerts for <b className="font-semibold text-text">{sloTitle(slo)}</b>. The status bar
          and charts still show what the service did.
        </Dialog.Description>
        <div className="grid grid-cols-1 gap-x-2.5 gap-y-3 min-[480px]:grid-cols-2">
          <TimeField ref={startField} id={`${ids}-start`} label="Start" value={start} onChange={setStart} describedBy={err} />
          <TimeField id={`${ids}-end`} label="End" value={end} onChange={setEnd} describedBy={err} />
        </div>
        <div>
          <label htmlFor={`${ids}-reason`} className="mb-1 block font-medium text-text">
            Reason
          </label>
          <input
            id={`${ids}-reason`}
            value={reason}
            onChange={e => setReason(e.target.value)}
            onKeyDown={e => {
              if (e.key === 'Enter') save()
            }}
            maxLength={MAX_REASON}
            autoComplete="off"
            placeholder="For example: planned database upgrade"
            aria-invalid={reasonError ? true : undefined}
            aria-describedby={`${hint} ${err}`}
            className={FIELD}
          />
          <p id={hint} className="mt-1 text-xs text-text-3">
            At most 7 days, starting no more than 90 days ago. Your name and the reason go in the audit log.
          </p>
          {reasonError && <p className="mt-1 text-xs text-bad-text">{reasonError}</p>}
        </div>
        <p id={err} role="alert" className="text-bad-text empty:hidden">
          {create.error ? asSentence(capitalised(create.error.message)) : ''}
        </p>
        <div className="flex justify-end gap-2 pt-1">
          <Button disabled={create.isPending} onClick={close}>
            Cancel
          </Button>
          <Button variant="primary" write disabled={!canSave} onClick={save}>
            {create.isPending ? 'Adding…' : 'Add correction'}
          </Button>
        </div>
      </div>
    </Modal>
  )
}

/** "end must be after start", as the route says it, at the start of a sentence. */
function capitalised(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1)
}

const TimeField = forwardRef<
  HTMLInputElement,
  { id: string; label: string; value: string; onChange: (value: string) => void; describedBy: string }
>(function TimeField({ id, label, value, onChange, describedBy }, ref) {
  return (
    <div className="min-w-0">
      <label htmlFor={id} className="mb-1 block font-medium text-text">
        {label}
      </label>
      <input
        ref={ref}
        id={id}
        type="datetime-local"
        value={value}
        onChange={e => onChange(e.target.value)}
        aria-describedby={describedBy}
        className={`${FIELD} tabular-nums`}
      />
    </div>
  )
})

/**
 * Asks once before a correction is removed: that time goes back in the budget, which can turn the
 * service red and raise a freeze request. Cancel has focus first, and a click outside doesn't choose.
 */
export function RemoveCorrectionDialog({
  correction,
  onClose,
  slo,
  returnFocus,
}: {
  /** The one to remove; null while closed. */
  correction: CorrectionWindowInfo | null
  onClose: () => void
  slo: SloInfo
  /** Where focus goes after: the link it opened from is gone once its correction is. */
  returnFocus: () => HTMLElement | null
}) {
  const cancel = useRef<HTMLButtonElement>(null)
  const remove = useRemoveCorrectionWindow(slo.id)
  // Kept while it closes, so the words don't empty out under the fade
  const [shown, setShown] = useState(correction)
  useEffect(() => {
    if (correction) setShown(correction)
  }, [correction])

  return (
    <Dialog.Root
      open={!!correction}
      onOpenChange={next => {
        if (!next && !remove.isPending) onClose()
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-[200] bg-black/40 data-[state=closed]:animate-fade-out data-[state=open]:animate-fade-in" />
        <Dialog.Content
          role="alertdialog"
          onOpenAutoFocus={e => {
            e.preventDefault()
            cancel.current?.focus()
          }}
          onCloseAutoFocus={e => {
            e.preventDefault()
            returnFocus()?.focus()
          }}
          onInteractOutside={e => e.preventDefault()}
          className="fixed left-1/2 top-1/2 z-[201] max-h-[90vh] w-[calc(100%-2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 overflow-y-auto rounded-xl bg-[var(--color-card-bg,#ffffff)] p-6 shadow-xl focus:outline-none data-[state=closed]:animate-fade-out data-[state=open]:animate-scale-in"
        >
          <Dialog.Title className="text-lg font-semibold text-[var(--color-text-primary)]">Remove this correction?</Dialog.Title>
          <Dialog.Description className="mt-3 text-[13px] text-text-2">
            {shown ? formatAtSpan(shown.start, shown.end) : ''} goes back in the budget and burn-rate alerts. If that turns the service red, the
            Error Budget agent can ask to freeze deployments.
          </Dialog.Description>
          <div className="mt-3 flex justify-end gap-2 pt-1">
            <Button ref={cancel} disabled={remove.isPending} onClick={onClose}>
              Cancel
            </Button>
            <Button
              variant="danger"
              write
              disabled={remove.isPending}
              onClick={() => {
                if (correction) remove.mutate(correction.id, { onSuccess: onClose })
              }}
            >
              {remove.isPending ? 'Removing…' : 'Remove correction'}
            </Button>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
