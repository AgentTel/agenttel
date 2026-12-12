import { useRef, type ReactNode } from 'react'
import * as RadixDialog from '@radix-ui/react-dialog'
import { X } from 'lucide-react'
import { cn } from '@/lib/utils'

export interface DialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  title: ReactNode
  /** One or two sentences under the title: what happens if you go ahead. */
  description?: ReactNode
  children?: ReactNode
  /** The buttons, primary first. */
  footer?: ReactNode
  className?: string
}

/**
 * A question that needs an answer before anything changes, such as a bulk action.
 * Single decisions don't ask; they offer Undo. Focus stays inside and Escape closes.
 * Under 640 px it becomes a sheet from the bottom of the screen.
 */
export function Dialog({ open, onOpenChange, title, description, children, footer, className }: DialogProps) {
  // Radix gives focus back to a Dialog.Trigger only; a dialog opened from state gives it
  // back to whatever had it when it opened
  const opener = useRef<HTMLElement | null>(null)
  return (
    <RadixDialog.Root open={open} onOpenChange={onOpenChange}>
      <RadixDialog.Portal>
        {/* The same z-scale as menus and popovers: anything opened from inside the dialog stacks on top */}
        <RadixDialog.Overlay className="fixed inset-0 z-50 bg-scrim" />
        <RadixDialog.Content
          // Without a description Radix warns; an explicit undefined says there is none
          {...(description ? {} : { 'aria-describedby': undefined })}
          onOpenAutoFocus={() => {
            opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null
          }}
          onCloseAutoFocus={e => {
            e.preventDefault()
            opener.current?.focus()
          }}
          className={cn(
            'fixed z-50 flex flex-col overflow-hidden border border-line bg-surface text-text shadow-pop focus:outline-none',
            // A sheet on a phone, a centred dialog from 640 px; dvh follows the phone's own toolbars
            'inset-x-0 bottom-0 max-h-[90dvh] rounded-t-2xl pb-[env(safe-area-inset-bottom)]',
            'sm:inset-x-auto sm:bottom-auto sm:left-1/2 sm:top-1/2 sm:max-h-[85dvh] sm:pb-0 sm:w-[min(620px,calc(100%-2rem))] sm:-translate-x-1/2 sm:-translate-y-1/2 sm:rounded-token',
            className,
          )}
        >
          <div className="flex items-start gap-3 px-5 pt-4">
            <div className="min-w-0 flex-1">
              <RadixDialog.Title className="text-[17px] font-semibold text-text">{title}</RadixDialog.Title>
              {description && (
                <RadixDialog.Description className="mt-1 text-[13px] text-text-2">{description}</RadixDialog.Description>
              )}
            </div>
            <RadixDialog.Close
              aria-label="Close"
              className="-mr-1 grid h-control w-control flex-none place-items-center rounded-lg text-text-3 hover:bg-surface-2 hover:text-text focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent"
            >
              <X size={16} aria-hidden="true" />
            </RadixDialog.Close>
          </div>
          {children && <div className="min-h-0 flex-1 overflow-y-auto px-5 pb-1 pt-3">{children}</div>}
          {footer && <div className="flex flex-wrap items-center gap-2 border-t border-line px-5 py-3">{footer}</div>}
        </RadixDialog.Content>
      </RadixDialog.Portal>
    </RadixDialog.Root>
  )
}
