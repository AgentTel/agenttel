import { Bot, Server, AlertTriangle, BarChart3, CheckCircle } from 'lucide-react'
import type { ReactNode } from 'react'

export interface EmptyStateProps {
  title: string
  description?: string
  icon?: 'agents' | 'services' | 'incidents' | 'slos' | 'approvals'
  action?: {
    label: string
    onClick: () => void
  }
}

const icons: Record<string, ReactNode> = {
  agents: <Bot className="w-10 h-10 text-surface-400" strokeWidth={1.5} />,
  services: <Server className="w-10 h-10 text-surface-400" strokeWidth={1.5} />,
  incidents: <AlertTriangle className="w-10 h-10 text-surface-400" strokeWidth={1.5} />,
  slos: <BarChart3 className="w-10 h-10 text-surface-400" strokeWidth={1.5} />,
  approvals: <CheckCircle className="w-10 h-10 text-surface-400" strokeWidth={1.5} />,
}

export function EmptyState({ title, description, icon = 'agents', action }: EmptyStateProps) {
  return (
    <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-8 text-center">
      <div className="flex justify-center mb-3">{icons[icon]}</div>
      <p className="text-surface-700 font-medium">{title}</p>
      {description && <p className="text-sm text-surface-500 mt-1 max-w-md mx-auto">{description}</p>}
      {action && (
        <button
          onClick={action.onClick}
          className="mt-4 px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-700 transition-colors"
        >
          {action.label}
        </button>
      )}
    </div>
  )
}
