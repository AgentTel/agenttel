import { useRef, type RefObject } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { api, type SloInfo } from '@/api/client'
import { Button, toastDone, toastFailed } from '@/ui'
import { sloTitle } from './sloText'

/** What a removal changes: every list, the queue (its proposals and requests close), and the agents' answers. */
const REMOVAL_TOUCHES = ['slos', 'slos-paginated', 'services', 'proposals', 'slo-proposals', 'approvals', 'agent-insights', 'audit']

/**
 * Asks once before an SLO is removed (mock 3b): it names the SLO and says what happens
 * next. Keep has focus first, and a click outside doesn't choose for you. Afterwards,
 * back to the list.
 */
export function RemoveSloDialog({
  open,
  onClose,
  slo,
  frozen,
  returnFocus,
}: {
  open: boolean
  onClose: () => void
  slo: SloInfo
  /** The service has a freeze recorded, which this doesn't lift. */
  frozen: boolean
  /** The button it opened from: a menu item is gone by the time this closes. */
  returnFocus: RefObject<HTMLElement>
}) {
  const keep = useRef<HTMLButtonElement>(null)
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const remove = useMutation({
    mutationFn: () => api.removeSlo(slo.id),
    onSuccess: () => {
      toastDone('SLO removed')
      onClose()
      navigate('/slos')
      for (const key of REMOVAL_TOUCHES) void queryClient.invalidateQueries({ queryKey: [key] })
    },
    onError: (err: Error) => {
      toastFailed("Couldn't remove the SLO", err.message)
      // Someone else may have removed it first: the page says so once it asks again
      void queryClient.invalidateQueries({ queryKey: ['slo-budget', slo.id] })
    },
  })

  return (
    <Dialog.Root
      open={open}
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
            keep.current?.focus()
          }}
          onCloseAutoFocus={e => {
            e.preventDefault()
            returnFocus.current?.focus()
          }}
          onInteractOutside={e => e.preventDefault()}
          className="fixed left-1/2 top-1/2 z-[201] max-h-[90vh] w-[calc(100%-2rem)] max-w-md -translate-x-1/2 -translate-y-1/2 overflow-y-auto rounded-xl bg-[var(--color-card-bg,#ffffff)] p-6 shadow-xl focus:outline-none data-[state=closed]:animate-fade-out data-[state=open]:animate-scale-in"
        >
          <Dialog.Title className="text-lg font-semibold text-[var(--color-text-primary)]">Remove this SLO?</Dialog.Title>
          <div className="mt-3 space-y-3 text-[13px] text-text-2">
            <p className="rounded-lg bg-surface-2 px-2.5 py-2">
              <b className="block break-words font-semibold text-text">
                {sloTitle(slo)} · {slo.service_name}
              </b>
              {slo.statement}
            </p>
            <Dialog.Description>
              AgentTel stops measuring it and it leaves your lists. Its history stays in the audit log and past reports. The SLO agent
              won&apos;t propose it again, but you can add it back by hand.
            </Dialog.Description>
            {frozen && (
              <p>
                {slo.service_name} has a freeze recorded. Removing this SLO doesn&apos;t lift it. You can lift it on the Error Budget agent
                page.
              </p>
            )}
            <div className="flex justify-end gap-2 pt-1">
              <Button ref={keep} disabled={remove.isPending} onClick={onClose}>
                Keep
              </Button>
              <Button variant="danger" write disabled={remove.isPending} onClick={() => remove.mutate()}>
                {remove.isPending ? 'Removing…' : 'Remove SLO'}
              </Button>
            </div>
          </div>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
