import { useMemo } from 'react'
import { Target, Check } from 'lucide-react'
import { AgentCard } from './AgentCard'
import type { HomeBudget } from '../../extensions/types'
import { cn } from '../../lib/utils'
import type { AgentInfo, SloInfo, ServiceInfo } from '../../api/client'

export interface SloAgentCardProps {
  agent: AgentInfo
  slos: SloInfo[]
  services: ServiceInfo[]
  budgets?: HomeBudget[]
  pendingProposals?: number
  sparklineData?: number[]
}

export function SloAgentCard({ agent, slos, services, budgets = [], pendingProposals, sparklineData }: SloAgentCardProps) {
  const totalServices = services.length
  const servicesWithSlos = new Set(slos.map(s => s.service_name)).size
  const coveragePct = useMemo(
    () => totalServices > 0 ? Math.round((servicesWithSlos / totalServices) * 100) : 0,
    [servicesWithSlos, totalServices],
  )
  const fullCoverage = coveragePct === 100 && totalServices > 0

  // Derive card state from budget burn rates
  // Warming-up budgets have no zone yet, so they never raise the card's state.
  const zoned = useMemo(() => budgets.filter(b => !b.warming_up), [budgets])
  const dangerCount = useMemo(
    () => zoned.filter(b => b.remaining_pct < 15 || b.burn_rate > 1.5).length,
    [zoned],
  )
  const tightCount = useMemo(
    () => zoned.filter(b => b.remaining_pct >= 15 && b.remaining_pct < 50 && b.burn_rate <= 1.5).length,
    [zoned],
  )

  let cardState: 'normal' | 'alert' | 'combat' = 'normal'
  let alertText: string | null = null
  if (dangerCount > 0) {
    cardState = 'combat'
    alertText = `${dangerCount} SLO${dangerCount > 1 ? 's' : ''} burning fast`
  } else if (tightCount > 0) {
    cardState = 'alert'
    alertText = `${tightCount} SLO${tightCount > 1 ? 's' : ''} with tight budget`
  } else if (pendingProposals && pendingProposals > 0) {
    alertText = `${pendingProposals} proposal${pendingProposals > 1 ? 's' : ''} awaiting approval`
  }

  const latest = agent.recent_actions?.[0]
  const status = agent.status as 'running' | 'idle' | 'error' | 'stopped'

  return (
    <AgentCard
      agentId={agent.id}
      agentName="SLO Agent"
      agentShortName="SLO"
      icon={Target}
      status={status}
      detailPath={`/agents/${agent.id}`}
      sparklineData={sparklineData}
      sparklineColor="#3b82f6"
      latestAction={latest?.description}
      latestActionTime={latest?.created_at}
      alertText={alertText}
      cardState={cardState}
    >
      {/* Scope line — above key visual */}
      <p className="text-xs text-[var(--color-text-tertiary)] mt-1">
        Managing {slos.length} SLO{slos.length !== 1 ? 's' : ''} across {totalServices} service{totalServices !== 1 ? 's' : ''}
      </p>

      {/* Key Visual — Coverage bar */}
      <div className="mt-2">
        <div className="flex items-center justify-between text-xs mb-1">
          <span className="text-[var(--color-text-tertiary)]">Service coverage</span>
          <span className="font-medium text-[var(--color-text-primary)]">{coveragePct}%</span>
        </div>
        <div className="h-1.5 rounded-full bg-[var(--color-bg-tertiary)] overflow-hidden">
          <div
            className={cn(
              'h-full rounded-full transition-all duration-500',
              fullCoverage ? 'bg-[var(--color-severity-ok)]' : 'bg-primary-500',
            )}
            style={{ width: `${coveragePct}%` }}
          />
        </div>
        {fullCoverage && (
          <p className="mt-1 text-xs text-[var(--color-severity-ok)] font-medium flex items-center gap-1">
            <Check className="w-3 h-3" />
            All services have SLOs
          </p>
        )}
      </div>
    </AgentCard>
  )
}
