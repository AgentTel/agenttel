import { useState } from 'react'
import { ChevronDown } from 'lucide-react'
import { useSidebar } from './SidebarContext'
import type { ReactNode } from 'react'

export interface SidebarGroupProps {
  label: string
  children: ReactNode
  defaultOpen?: boolean
  role?: string
  ariaLabel?: string
}

export function SidebarGroup({ label, children, defaultOpen = true, role, ariaLabel }: SidebarGroupProps) {
  const [open, setOpen] = useState(defaultOpen)
  const { collapsed } = useSidebar()

  if (collapsed) {
    // In collapsed mode just render the children (icon-only items) with a thin divider
    return (
      <div className="py-1 border-t border-surface-200 mt-1">
        {children}
      </div>
    )
  }

  return (
    <div className="mt-1">
      <button
        onClick={() => setOpen(o => !o)}
        className="flex items-center justify-between w-full px-3 py-1.5 text-[10px] font-semibold uppercase tracking-wider text-surface-400 hover:text-surface-600 transition-colors"
      >
        {label}
        <ChevronDown className={`w-3 h-3 transition-transform ${open ? '' : '-rotate-90'}`} />
      </button>
      {open && <div className="space-y-0.5" role={role} aria-label={ariaLabel}>{children}</div>}
    </div>
  )
}
