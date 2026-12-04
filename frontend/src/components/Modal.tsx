import { useLayoutEffect, useRef, type ReactNode, type RefObject } from 'react'
import * as Dialog from '@radix-ui/react-dialog'
import { X } from 'lucide-react'
import { takesFocus } from '@/lib/focus'

export interface ModalProps {
  open: boolean
  onClose: () => void
  title: string
  description?: string
  children: ReactNode
  width?: 'sm' | 'md' | 'lg' | 'xl' | '2xl'
  /**
   * Where focus goes on close, ahead of the element that had it when the modal opened: for a modal opened from a menu
   * item, which is gone by then.
   */
  returnFocus?: RefObject<HTMLElement>
  /**
   * False for a close that leaves the page, as Create SLO's save does: focus then goes back nowhere. The page being left
   * can stay on screen, opener and all, until the next page's code has loaded.
   */
  restoreFocus?: boolean
  /** Where focus goes on open, when it isn't the first button: the close button, for a form. */
  initialFocus?: RefObject<HTMLElement>
}

const widthClasses = {
  sm: 'max-w-sm',
  md: 'max-w-md',
  lg: 'max-w-lg',
  xl: 'max-w-xl',
  '2xl': 'max-w-2xl',
}

export function Modal({
  open,
  onClose,
  title,
  description,
  children,
  width = 'md',
  returnFocus,
  restoreFocus = true,
  initialFocus,
}: ModalProps) {
  const content = useRef<HTMLDivElement>(null)
  // What had focus as it opened: read in the commit that opens it, before Radix, or a field in it, moves focus in
  // (Radix mounts the content a render later). As in the chat panel, the page body and the modal itself aren't openers.
  const opener = useRef<HTMLElement | null>(null)
  useLayoutEffect(() => {
    if (!open) return
    const active = document.activeElement
    opener.current =
      active instanceof HTMLElement && active !== document.body && !content.current?.contains(active) ? active : null
  }, [open])

  return (
    <Dialog.Root open={open} onOpenChange={v => { if (!v) onClose() }}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 bg-black/40 z-[200] data-[state=open]:animate-fade-in data-[state=closed]:animate-fade-out" />
        <Dialog.Content
          ref={content}
          onOpenAutoFocus={
            initialFocus
              ? e => {
                  e.preventDefault()
                  initialFocus.current?.focus()
                }
              : undefined
          }
          // Focus goes back where the modal was opened from (WAI-ARIA APG's dialog pattern): returnFocus, then the opener,
          // each when it's still on the page and takes focus, by the chat panel's test (takesFocus). Neither, or a close
          // that leaves the page (restoreFocus false): Radix's own, which with no Radix trigger sends it nowhere.
          onCloseAutoFocus={e => {
            const back = opener.current
            opener.current = null
            if (restoreFocus && (takesFocus(returnFocus?.current) || takesFocus(back))) e.preventDefault()
          }}
          className={`fixed left-1/2 top-1/2 -translate-x-1/2 -translate-y-1/2 z-[201] bg-[var(--color-card-bg,#ffffff)] rounded-xl shadow-xl p-6 w-[calc(100%-2rem)] ${widthClasses[width]} max-h-[90vh] overflow-y-auto data-[state=open]:animate-scale-in data-[state=closed]:animate-fade-out focus:outline-none`}
        >
          <div className="flex items-start justify-between mb-4">
            <div>
              <Dialog.Title className="text-lg font-semibold text-[var(--color-text-primary)]">{title}</Dialog.Title>
              {description && (
                <Dialog.Description className="text-sm text-[var(--color-text-secondary)] mt-1">{description}</Dialog.Description>
              )}
            </div>
            <Dialog.Close asChild>
              <button className="p-1.5 rounded-md text-surface-400 hover:text-surface-600 hover:bg-surface-100 transition-colors" aria-label="Close">
                <X className="w-4 h-4" />
              </button>
            </Dialog.Close>
          </div>
          {children}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
