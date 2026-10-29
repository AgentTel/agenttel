import { NavLink } from 'react-router-dom'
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

  const link = (
    <NavLink
      to={to}
      end={end}
      onClick={() => setMobileOpen(false)}
      className={({ isActive }) =>
        `group flex items-center gap-3 px-3 py-2 rounded-lg text-sm transition-colors ${
          isActive
            ? 'bg-primary-50 dark:bg-primary-900/30 text-primary-700 dark:text-primary-300 font-medium'
            : 'text-surface-600 hover:text-surface-900 hover:bg-surface-100'
        } ${collapsed ? 'justify-center' : ''}`
      }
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
          {badge !== undefined && badge > 0 && (
            // Counts are blue (design system): a queue isn't an emergency
            badgeColor
              ? <span className={`text-[10px] font-medium text-white px-1.5 py-0.5 rounded-full ${badgeColor}`}>{badge}</span>
              : <Count value={badge} />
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
