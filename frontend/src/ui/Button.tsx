import { forwardRef, type ButtonHTMLAttributes, type ReactNode } from 'react'
import { cn } from '@/lib/utils'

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

export interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  /** One primary per view; secondary is the default. */
  variant?: ButtonVariant
  size?: ButtonSize
  /** An icon before the label. */
  icon?: ReactNode
}

export const Button = forwardRef<HTMLButtonElement, ButtonProps>(function Button(
  { variant = 'secondary', size = 'md', icon, type = 'button', className, children, ...rest },
  ref,
) {
  return (
    <button ref={ref} type={type} className={cn(BASE, VARIANT[variant], SIZE[size], className)} {...rest}>
      {icon}
      {children}
    </button>
  )
})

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
