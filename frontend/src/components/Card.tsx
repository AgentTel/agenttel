import type { ReactNode } from 'react'

interface Props {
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

export default function Card({
  children,
  className = '',
  hover = false,
  borderColor,
  padding = 'md',
}: Props) {
  const border = borderColor
    ? `border-${borderColor}`
    : 'border-surface-200'

  return (
    <div
      className={`
        bg-white rounded-lg border ${border} shadow-card ${paddings[padding]}
        ${hover ? 'hover:border-surface-200 transition-colors cursor-pointer' : ''}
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
  return <h3 className="font-medium text-surface-800">{children}</h3>
}
