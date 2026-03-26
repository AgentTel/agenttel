import { Target } from 'lucide-react'
import { AgentCard } from './AgentCard'
import { cn } from '../../lib/utils'
import type { AgentInfo, SloInfo, ServiceInfo } from '../../api/client'

export interface SloAgentCardProps {
  agent: AgentInfo
  slos: SloInfo[]
  services: ServiceInfo[]
  sparklineData?: number[]
}

export function SloAgentCard({ agent, slos, services, sparklineData }: SloAgentCardProps) {
  const totalServices = services.length
  const servicesWithSlos = new Set(slos.map(s => s.service_name)).size
  const coveragePct = totalServices > 0 ? Math.round((servicesWithSlos / totalServices) * 100) : 0
  const fullCoverage = coveragePct === 100 && totalServices > 0

  const cardState: 'normal' | 'alert' | 'combat' = 'normal'
  const alertText: string | null = null

  // Latest action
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
      {/* Coverage bar */}
      <div>
        <div className="flex items-center justify-between text-xs text-[var(--color-text-secondary)] mb-1">
          <span>Service coverage</span>
          <span className="font-medium">{coveragePct}%</span>
        </div>
        <div className="h-1.5 rounded-full bg-[var(--color-bg-tertiary)] overflow-hidden">
          <div
            className={cn(
              'h-full rounded-full transition-all duration-300',
              fullCoverage ? 'bg-green-500' : 'bg-primary-500',
            )}
            style={{ width: `${coveragePct}%` }}
          />
        </div>
        {fullCoverage && (
          <p className="mt-1 text-xs text-green-600 font-medium">All services have SLOs</p>
        )}
      </div>

      {/* Scope line */}
      <p className="mt-2 text-xs text-[var(--color-text-tertiary)]">
        Managing {slos.length} SLO{slos.length !== 1 ? 's' : ''} across {totalServices} service{totalServices !== 1 ? 's' : ''}
      </p>
    </AgentCard>
  )
}
