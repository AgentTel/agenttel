import { useState } from 'react'
import { ChevronDown } from 'lucide-react'
import { motion } from 'motion/react'
import dayjs from 'dayjs'
import relativeTime from 'dayjs/plugin/relativeTime'
import { usePrefersReducedMotion } from '../../hooks/usePrefersReducedMotion'
import type { LucideIcon } from 'lucide-react'

dayjs.extend(relativeTime)

export interface DecisionStep {
  phase: 'observed' | 'analyzed' | 'decided' | 'acted'
  summary: string
  timestamp: string
}

export interface CardAction {
  label: string
  variant: 'primary' | 'outline' | 'danger' | 'link'
  onClick: () => void
  icon?: LucideIcon
}

export interface AgentFeedCardProps {
  id: string
  cardType: 'proposal' | 'action' | 'warning'
  agentId: string
  agentName: string
  agentIcon: LucideIcon
  title: string
  impactLine: string
  timestamp: string
  decisionTrail: DecisionStep[]
  actions: CardAction[]
  serviceName?: string
  severity?: string
  className?: string
}

const BORDER_COLORS: Record<string, string> = {
  proposal: 'border-l-4 border-l-amber-500',
  action: 'border-l-4 border-l-green-500',
  warning: 'border-l-4 border-l-red-500',
}

const VARIANT_STYLES: Record<string, string> = {
  primary: 'bg-primary-600 text-white hover:bg-primary-700',
  outline: 'border border-[var(--color-card-border)] text-[var(--color-text-primary)] hover:bg-[var(--color-bg-tertiary)]',
  danger: 'bg-red-600 text-white hover:bg-red-700',
  link: 'text-primary-600 hover:text-primary-800',
}

export function AgentFeedCard({
  cardType,
  agentName,
  agentIcon: AgentIcon,
  title,
  impactLine,
  timestamp,
  decisionTrail,
  actions,
  serviceName,
  className = '',
}: AgentFeedCardProps) {
  const [trailOpen, setTrailOpen] = useState(false)
  const prefersReduced = usePrefersReducedMotion()

  return (
    <motion.div
      initial={prefersReduced ? false : { opacity: 0, y: 12 }}
      animate={{ opacity: 1, y: 0 }}
      transition={prefersReduced ? { duration: 0 } : { duration: 0.3 }}
      className={`bg-[var(--color-card-bg)] rounded-lg border border-[var(--color-card-border)] ${BORDER_COLORS[cardType] ?? ''} p-4 ${className}`}
    >
      {/* Header */}
      <div className="flex items-center justify-between mb-2">
        <div className="flex items-center gap-2">
          <AgentIcon className="w-4 h-4 text-[var(--color-text-tertiary)]" />
          <span className="text-sm font-medium text-[var(--color-text-primary)]">{agentName}</span>
          {serviceName && (
            <span className="text-xs px-1.5 py-0.5 rounded bg-[var(--color-bg-tertiary)] text-[var(--color-text-secondary)]">
              {serviceName}
            </span>
          )}
        </div>
        <span className="text-xs text-[var(--color-text-tertiary)]">
          {dayjs().to(dayjs(timestamp))}
        </span>
      </div>

      {/* Title + Impact */}
      <h4 className="text-sm font-medium text-[var(--color-text-primary)] mb-1">{title}</h4>
      <p className="text-xs text-[var(--color-text-secondary)] mb-3">{impactLine}</p>

      {/* Decision Trail */}
      {decisionTrail.length > 0 && (
        <div className="mb-3">
          <button
            onClick={() => setTrailOpen(!trailOpen)}
            className="flex items-center gap-1 text-xs text-[var(--color-text-tertiary)] hover:text-[var(--color-text-secondary)] transition-colors"
          >
            <ChevronDown className={`w-3 h-3 transition-transform ${trailOpen ? '' : '-rotate-90'}`} />
            Decision trail
          </button>
          {trailOpen && (
            <div className="mt-2 ml-1.5 border-l-2 border-[var(--color-card-border)] pl-3 space-y-2">
              {decisionTrail.map((step, i) => (
                <div key={i} className="text-xs">
                  <span className="font-medium text-[var(--color-text-secondary)] capitalize">{step.phase}: </span>
                  <span className="text-[var(--color-text-primary)]">{step.summary}</span>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {/* Actions */}
      {actions.length > 0 && (
        <div className="flex items-center justify-end gap-2">
          {actions.map((action) => {
            const Icon = action.icon
            return (
              <button
                key={action.label}
                onClick={action.onClick}
                className={`inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md transition-colors ${VARIANT_STYLES[action.variant] ?? VARIANT_STYLES.outline}`}
              >
                {Icon && <Icon className="w-3.5 h-3.5" />}
                {action.label}
              </button>
            )
          })}
        </div>
      )}
    </motion.div>
  )
}
