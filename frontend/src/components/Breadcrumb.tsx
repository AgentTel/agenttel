import { Link } from 'react-router-dom'
import { ChevronRight } from 'lucide-react'

export interface BreadcrumbItem {
  label: string
  href?: string
}

export interface BreadcrumbProps {
  items: BreadcrumbItem[]
  className?: string
}

export function Breadcrumb({ items, className = '' }: BreadcrumbProps) {
  if (items.length === 0) return null

  return (
    <nav aria-label="Breadcrumb" className={`flex items-center gap-1 mb-1 ${className}`}>
      {items.map((item, index) => {
        const isLast = index === items.length - 1

        return (
          <span key={`${item.label}-${index}`} className="flex items-center gap-1">
            {index > 0 && (
              <ChevronRight className="w-3.5 h-3.5 text-surface-400 shrink-0" />
            )}
            {isLast || !item.href ? (
              <span className="text-sm text-surface-900 font-medium truncate">
                {item.label}
              </span>
            ) : (
              <Link
                to={item.href}
                className="text-sm text-surface-500 hover:text-primary-600 dark:hover:text-primary-400 transition-colors truncate"
              >
                {item.label}
              </Link>
            )}
          </span>
        )
      })}
    </nav>
  )
}
