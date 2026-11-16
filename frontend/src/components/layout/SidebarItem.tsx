import { NavLink, useMatch, useResolvedPath } from 'react-router-dom'
import { Tooltip } from '../Tooltip'
import { Count } from '@/ui/Chip'
import { useSidebar } from './SidebarContext'
import type { ReactNode } from 'react'

export interface SidebarItemProps {
  to: string
  icon: ReactNode
  label: string
  end?: boolean
  badge?: number
  badgeColor?: string
  statusDot?: string // tailwind bg-* color class for a status dot
  statusPulse?: boolean // animate the status dot
  trailing?: ReactNode // trailing content (e.g. sparkline)
}

export function SidebarItem({ to, icon, label, end, badge, badgeColor, statusDot, statusPulse, trailing }: SidebarItemProps) {
  const { collapsed, setMobileOpen } = useSidebar()

  // Whether it's the current page, decided as NavLink decides it for aria-current: its path or under it, or with
  // `end` its path only. Its look is a string, not NavLink's className function: collapsed, the link is the
  // tooltip's trigger, and Radix's Slot joins class names as strings, so a function became its own source text
  // there, every link drawn in both looks at once.
  const { pathname } = useResolvedPath(to)
  const current = useMatch({ path: pathname, end: end ?? false }) != null

  // The count it draws expanded, when there's one
  const count = badge !== undefined && badge > 0 ? badge : undefined

  // Collapsed, it draws only its icon, which names nothing, so it's named by the words it shows expanded (WCAG
  // 4.1.2): its label, then its count when it has one ("Decisions 1"), so the count isn't lost. The tooltip shows
  // the label, which that name already says, so it adds no description: the name is said once.
  const link = (
    <NavLink
      to={to}
      end={end}
      aria-label={collapsed ? (count === undefined ? label : `${label} ${count}`) : undefined}
      onClick={() => setMobileOpen(false)}
      className={`group flex items-center gap-3 px-3 py-2 rounded-lg text-sm transition-colors ${
        current
          ? 'bg-primary-50 dark:bg-primary-900/30 text-primary-700 dark:text-primary-300 font-medium'
          : 'text-surface-600 hover:text-surface-900 hover:bg-surface-100'
      } ${collapsed ? 'justify-center' : ''}`}
    >
      <span className="shrink-0 w-5 h-5 flex items-center justify-center relative">
        {statusDot && (
          <span className={`absolute -left-1 -top-0.5 w-2 h-2 rounded-full ${statusDot}${statusPulse ? ' animate-pulse-dot' : ''}`} />
        )}
        {icon}
      </span>
      {!collapsed && (
        <>
          <span className="truncate flex-1">{label}</span>
          {trailing}
          {count !== undefined && (
            // Counts are blue (design system): a queue isn't an emergency
            badgeColor
              ? <span className={`text-[10px] font-medium text-white px-1.5 py-0.5 rounded-full ${badgeColor}`}>{count}</span>
              : <Count value={count} />
          )}
        </>
      )}
    </NavLink>
  )

  if (collapsed) {
    return (
      <Tooltip content={label} side="right">
        {link}
      </Tooltip>
    )
  }

  return link
}
