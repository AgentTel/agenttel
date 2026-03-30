import type { ReactNode } from 'react'

export interface CardProps {
  children: ReactNode
  className?: string
  hover?: boolean
  borderColor?: string
  padding?: 'sm' | 'md' | 'lg'
}

const paddings = {
  sm: 'p-3',
  md: 'p-4',
  lg: 'p-6',
}

/** Mapping of borderColor values to complete Tailwind class strings.
 *  Tailwind JIT cannot resolve dynamically-constructed class names like
 *  `border-${color}`, so we map each known value to its full class. */
const borderColorMap: Record<string, string> = {
  'red-500': 'border-red-500',
  'red-400': 'border-red-400',
  'red-300': 'border-red-300',
  'orange-500': 'border-orange-500',
  'amber-500': 'border-amber-500',
  'amber-400': 'border-amber-400',
  'yellow-500': 'border-yellow-500',
  'green-500': 'border-green-500',
  'green-400': 'border-green-400',
  'blue-500': 'border-blue-500',
  'blue-400': 'border-blue-400',
  'primary-500': 'border-primary-500',
  'primary-600': 'border-primary-600',
  'surface-200': 'border-surface-200',
  'surface-300': 'border-surface-300',
}

export function Card({
  children,
  className = '',
  hover = false,
  borderColor,
  padding = 'md',
}: CardProps) {
  const border = borderColor
    ? (borderColorMap[borderColor] ?? 'border-surface-200')
    : 'border-surface-200'

  return (
    <div
      className={`
        bg-[var(--color-card-bg,#ffffff)] rounded-lg border ${border} shadow-card ${paddings[padding]}
        ${hover ? 'hover:shadow-card-hover transition-all cursor-pointer' : ''}
        ${className}
      `}
    >
      {children}
    </div>
  )
}

export function CardHeader({ children, className = '' }: { children: ReactNode; className?: string }) {
  return (
    <div className={`flex items-center justify-between mb-3 ${className}`}>
      {children}
    </div>
  )
}

export function CardTitle({ children }: { children: ReactNode }) {
  return <h3 className="font-medium text-[var(--color-text-primary)]">{children}</h3>
}
