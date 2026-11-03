import {
  Children,
  forwardRef,
  isValidElement,
  useEffect,
  useState,
  type ButtonHTMLAttributes,
  type ReactNode,
} from 'react'
import * as Popover from '@radix-ui/react-popover'
import { cn } from '@/lib/utils'
import { READ_ONLY_TEXT, useWriteAccess, type ReadOnlyReason, type WriteLevel } from './WriteAccess'

export type ButtonVariant = 'primary' | 'secondary' | 'ghost' | 'danger'
export type ButtonSize = 'md' | 'sm'

const BASE =
  'inline-flex flex-none items-center justify-center gap-1.5 whitespace-nowrap border font-medium transition-colors ' +
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent ' +
  'disabled:cursor-not-allowed disabled:opacity-[.45]'

const VARIANT: Record<ButtonVariant, string> = {
  primary: 'border-accent bg-accent text-on-accent enabled:hover:border-accent-hover enabled:hover:bg-accent-hover',
  secondary: 'border-line-strong bg-surface text-text enabled:hover:bg-surface-2',
  ghost: 'border-transparent bg-transparent text-text-2 enabled:hover:bg-surface-2 enabled:hover:text-text',
  // Destructive actions are outlined, never filled red (design system, buttons)
  danger: 'border-line-strong bg-surface text-bad-text enabled:hover:border-bad enabled:hover:bg-bad-soft',
}

const SIZE: Record<ButtonSize, string> = {
  md: 'h-control rounded-lg px-3 text-[13px]',
  sm: 'h-[26px] rounded-md px-[9px] text-xs',
}

/** A button's classes, for a link that should look like one ("Open Decisions"). */
export function buttonClassName(variant: ButtonVariant = 'secondary', size: ButtonSize = 'md'): string {
  // A link has no :enabled state: its hover applies always
  return cn(BASE, VARIANT[variant].replace(/enabled:hover:/g, 'hover:'), SIZE[size])
}

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  /** One primary per view; secondary is the default. */
  variant?: ButtonVariant
  size?: ButtonSize
  /** An icon before the label. */
  icon?: ReactNode
  /**
   * The button changes something. Where this person can't (the live demo, a viewer),
   * it stays clickable and a click explains instead of acting. `'admin'` for an action
   * only an admin may take.
   */
  write?: boolean | WriteLevel
  /** Leaves the look to `className`, for a screen with its own buttons that needs `write`. */
  bare?: boolean
  /** A refusal the page worked out itself: it stays clickable and explains, as `write` does. */
  refuse?: ReadOnlyReason
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button({ write, refuse, ...props }, ref) {
  const access = useWriteAccess()
  const verdict = write ? access.check(write === true ? 'operator' : write) : null
  const reason = refuse ?? (verdict && !verdict.allowed ? verdict.reason : null)
  if (reason) {
    return <ReadOnlyButton ref={ref} reason={reason} quickstartUrl={access.quickstartUrl} {...props} />
  }
  return <PlainButton ref={ref} {...props} />
})

const PlainButton = forwardRef<HTMLButtonElement, Omit<ButtonProps, 'write' | 'refuse'>>(function PlainButton(
  { variant = 'secondary', size = 'md', bare, icon, type = 'button', className, children, ...rest },
  ref,
) {
  return (
    <button ref={ref} type={type} className={bare ? className : cn(BASE, VARIANT[variant], SIZE[size], className)} {...rest}>
      {icon}
      {children}
    </button>
  )
})

/** How long the explanation stays: long enough to read it and reach the link. */
const NOTE_MS = 6000

interface ReadOnlyButtonProps extends Omit<ButtonProps, 'write' | 'refuse'> {
  reason: ReadOnlyReason
  quickstartUrl: string
}

const ReadOnlyButton = forwardRef<HTMLButtonElement, ReadOnlyButtonProps>(function ReadOnlyButton(
  {
    reason,
    quickstartUrl,
    // What the button would have done, and a menu trigger's open handlers: none of it runs
    onClick: _onClick,
    onPointerDown: _onPointerDown,
    onKeyDown: _onKeyDown,
    'aria-haspopup': _hasPopup,
    'aria-expanded': _expanded,
    ...rest
  },
  ref,
) {
  const [open, setOpen] = useState(false)
  useEffect(() => {
    if (!open) return
    const timer = setTimeout(() => setOpen(false), NOTE_MS)
    return () => clearTimeout(timer)
  }, [open])

  const label = rest['aria-label'] ?? (textOf(rest.children).trim() || 'This action')

  return (
    <Popover.Root open={open} onOpenChange={setOpen}>
      <Popover.Anchor asChild>
        {/* Never submits a form, and a click stays here instead of opening the row it's in */}
        <PlainButton
          ref={ref}
          {...rest}
          type="button"
          data-read-only={reason}
          onClick={e => {
            e.stopPropagation()
            setOpen(true)
          }}
        />
      </Popover.Anchor>
      <Popover.Portal>
        <Popover.Content
          role="status"
          aria-live="polite"
          side="bottom"
          align="start"
          sideOffset={6}
          collisionPadding={12}
          // The note explains; focus stays on the button
          onOpenAutoFocus={e => e.preventDefault()}
          onClick={e => e.stopPropagation()}
          className="z-50 max-w-[320px] rounded-lg border border-line bg-surface px-3 py-2 text-[13px] text-text-2 shadow-pop"
        >
          <b className="font-medium text-text">{label}</b> isn&apos;t available. {READ_ONLY_TEXT[reason]}
          {reason === 'demo' && (
            <>
              {' '}
              <a href={quickstartUrl} target="_blank" rel="noreferrer" className="font-medium text-accent-text hover:underline">
                Run it yourself in a few minutes →
              </a>
            </>
          )}
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  )
})

/** The words in a button's children, for "<Accept 2 SLOs> isn't available." */
function textOf(node: ReactNode): string {
  return Children.toArray(node)
    .map(child => {
      if (typeof child === 'string' || typeof child === 'number') return String(child)
      if (isValidElement<{ children?: ReactNode }>(child)) return textOf(child.props.children)
      return ''
    })
    .join('')
}

export interface IconButtonProps extends Omit<ButtonHTMLAttributes<HTMLButtonElement>, 'children'> {
  /** Read by screen readers and shown on hover: an icon alone says nothing. */
  label: string
  icon: ReactNode
  size?: ButtonSize
}

export const IconButton = forwardRef<HTMLButtonElement, IconButtonProps>(function IconButton(
  { label, icon, size = 'md', type = 'button', className, ...rest },
  ref,
) {
  return (
    <button
      ref={ref}
      type={type}
      aria-label={label}
      title={label}
      className={cn(
        BASE,
        VARIANT.ghost,
        size === 'md' ? 'h-control w-control rounded-lg' : 'h-[26px] w-[26px] rounded-md',
        className,
      )}
      {...rest}
    >
      {icon}
    </button>
  )
})
