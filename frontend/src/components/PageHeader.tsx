import { Link, useLocation, useNavigate } from 'react-router-dom'
import { ChevronRight, ArrowLeft } from 'lucide-react'
import type { ReactNode } from 'react'
import { PageHeading } from '@/ui/PageHeading'

interface BreadcrumbItem {
  label: string
  path?: string
}

export interface PageHeaderProps {
  title: string
  subtitle?: string
  actions?: ReactNode
  breadcrumbs?: BreadcrumbItem[]
}

export function PageHeader({ title, subtitle, actions, breadcrumbs }: PageHeaderProps) {
  const location = useLocation()
  const navigate = useNavigate()
  const fromFeed = (location.state as Record<string, unknown> | null)?.fromFeed === true

  return (
    <div className="mb-6">
      {fromFeed && (
        <button
          onClick={() => navigate('/')}
          className="inline-flex items-center gap-1 text-xs text-[var(--color-text-tertiary)] hover:text-[var(--color-text-primary)] transition-colors mb-2"
        >
          <ArrowLeft className="w-3 h-3" />
          Back to Feed
        </button>
      )}
      {breadcrumbs && breadcrumbs.length > 0 && (
        <nav className="flex items-center gap-1 text-xs text-[var(--color-text-tertiary)] mb-2">
          {breadcrumbs.map((crumb, i) => (
            <span key={i} className="flex items-center gap-1">
              {i > 0 && <ChevronRight className="w-3 h-3" />}
              {crumb.path ? (
                <Link to={crumb.path} className="hover:text-[var(--color-text-primary)] transition-colors">
                  {crumb.label}
                </Link>
              ) : (
                <span>{crumb.label}</span>
              )}
            </span>
          ))}
        </nav>
      )}
      {/* The actions go under the title where a phone has no room beside it */}
      <div className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2">
        <div>
          <PageHeading text={title} className="text-2xl font-semibold text-[var(--color-text-primary)]" />
          {subtitle && <p className="text-sm text-[var(--color-text-secondary)] mt-1 [overflow-wrap:anywhere]">{subtitle}</p>}
        </div>
        {actions && <div className="flex flex-wrap gap-2">{actions}</div>}
      </div>
    </div>
  )
}
