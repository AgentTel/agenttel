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

/** The ring keyboard focus draws: 2 px of accent, 2 px out (design system, :focus-visible). */
const RING = 'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent'

const BASE =
  'inline-flex flex-none items-center justify-center gap-1.5 whitespace-nowrap border font-medium transition-colors ' +
  `${RING} ` +
  'disabled:cursor-not-allowed disabled:opacity-[.45]'

/**
 * A button that's off but keeps keyboard focus: aria-disabled, never disabled, which would drop it. It looks disabled
 * all the same, faded to .45 as `disabled:` fades a button, but the fade is on a face inside it that draws its
 * border, fill and words and takes its corners, never on the button, where an opacity fades the focus ring with them:
 * the ring stays whole (UX, retake11b 1). Button does this while it's aria-disabled; a button of a screen's own, as
 * the drill-down's Earlier and Later are, puts this on its own face.
 */
export const OFF_FACE = 'rounded-[inherit] opacity-[.45]'

/**
 * An aria-disabled button around its face (OFF_FACE): its size, corners (the ring's), type, ring and cursor. It draws
 * no border itself, but keeps its border's and words' colours, so that going on again brings in only its fill.
 */
const OFF = `inline-flex flex-none whitespace-nowrap font-medium ${RING} cursor-not-allowed`
const FACE = 'inline-flex grow items-center justify-center gap-1.5 border'

/** A variant's border and words, its fill, and its hover while it's on. */
const VARIANT: Record<ButtonVariant, { line: string; fill: string; hover: string }> = {
  primary: { line: 'border-accent text-on-accent', fill: 'bg-accent', hover: 'enabled:hover:border-accent-hover enabled:hover:bg-accent-hover' },
  secondary: { line: 'border-line-strong text-text', fill: 'bg-surface', hover: 'enabled:hover:bg-surface-2' },
  ghost: { line: 'border-transparent text-text-2', fill: 'bg-transparent', hover: 'enabled:hover:bg-surface-2 enabled:hover:text-text' },
  // Destructive actions are outlined, never filled red (design system, buttons)
  danger: { line: 'border-line-strong text-bad-text', fill: 'bg-surface', hover: 'enabled:hover:border-bad enabled:hover:bg-bad-soft' },
}

/** A size's box (height, corners, type size) and the room inside it. */
const SIZE: Record<ButtonSize, { box: string; pad: string }> = {
  md: { box: 'h-control rounded-lg text-[13px]', pad: 'px-3' },
  sm: { box: 'h-[26px] rounded-md text-xs', pad: 'px-[9px]' },
}

/** A button's classes, for a link that should look like one ("Open Decisions"). */
export function buttonClassName(variant: ButtonVariant = 'secondary', size: ButtonSize = 'md'): string {
  const { line, fill, hover } = VARIANT[variant]
  // A link has no :enabled state: its hover applies always
  return cn(BASE, line, fill, hover.replace(/enabled:hover:/g, 'hover:'), SIZE[size].box, SIZE[size].pad)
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
  const { line, fill, hover } = VARIANT[variant]
  // Off (aria-disabled), its face fades and its ring doesn't (OFF_FACE). On, it draws as it always has, with no face:
  // in forced colours a browser gives a hovered or focused button's own border a colour that a face wouldn't take
  if (!bare && (rest['aria-disabled'] === true || rest['aria-disabled'] === 'true')) {
    return (
      <button ref={ref} type={type} className={cn(OFF, line, SIZE[size].box, className)} {...rest}>
        <span className={cn(FACE, line, fill, SIZE[size].pad, OFF_FACE)}>
          {icon}
          {children}
        </span>
      </button>
    )
  }
  return (
    <button ref={ref} type={type} className={bare ? className : cn(BASE, line, fill, hover, SIZE[size].box, SIZE[size].pad, className)} {...rest}>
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
        VARIANT.ghost.line,
        VARIANT.ghost.fill,
        VARIANT.ghost.hover,
        size === 'md' ? 'h-control w-control rounded-lg' : 'h-[26px] w-[26px] rounded-md',
        className,
      )}
      {...rest}
    >
      {icon}
    </button>
  )
})
