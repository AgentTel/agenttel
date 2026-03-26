import { useMemo } from 'react'
import { BarChart3 } from 'lucide-react'
import { AgentCard } from './AgentCard'
import { cn } from '../../lib/utils'
import type { AgentInfo, SloInfo } from '../../api/client'

export interface ErrorBudgetAgentCardProps {
  agent: AgentInfo
  slos: SloInfo[]
  budgets: Array<{ slo_id: string; remaining_pct: number; burn_rate: number }> | undefined
  sparklineData?: number[]
}

interface BudgetZone {
  comfortable: number
  tight: number
  danger: number
}

function classifyBudgets(
  slos: SloInfo[],
  budgets: ErrorBudgetAgentCardProps['budgets'],
): BudgetZone {
  if (!budgets || budgets.length === 0) {
    return { comfortable: slos.length, tight: 0, danger: 0 }
  }

  const budgetMap = new Map(budgets.map(b => [b.slo_id, b]))
  let comfortable = 0
  let tight = 0
  let danger = 0

  for (const slo of slos) {
    const budget = budgetMap.get(slo.id)
    if (!budget) {
      comfortable++
      continue
    }
    if (budget.remaining_pct < 15 || budget.burn_rate > 1.5) {
      danger++
    } else if (budget.remaining_pct < 50 || budget.burn_rate >= 1.0) {
      tight++
    } else {
      comfortable++
    }
  }

  return { comfortable, tight, danger }
}

function renderMiniBars(count: number, color: string, maxBars: number = 15) {
  const bars = Math.min(count, maxBars)
  if (bars === 0) return null
  return (
    <div className="flex items-center gap-px">
      {Array.from({ length: bars }, (_, i) => (
        <div key={i} className={cn('w-1.5 h-3 rounded-sm', color)} />
      ))}
    </div>
  )
}

export function ErrorBudgetAgentCard({ agent, slos, budgets, sparklineData }: ErrorBudgetAgentCardProps) {
  const zones = useMemo(() => classifyBudgets(slos, budgets), [slos, budgets])
  const { comfortable, tight, danger } = zones

  const deployRisk = danger > 0 ? 'high' : tight > 2 ? 'medium' : 'low'

  const hasCritical = useMemo(
    () => budgets?.some(b => b.remaining_pct < 5) ?? false,
    [budgets],
  )

  let cardState: 'normal' | 'alert' | 'combat' = 'normal'
  if (hasCritical) cardState = 'combat'
  else if (danger > 0) cardState = 'alert'

  let alertText: string | null = null
  if (danger > 0) {
    alertText = `${danger} budget${danger > 1 ? 's' : ''} in danger zone`
  }

  const latest = agent.recent_actions?.[0]
  const status = agent.status as 'running' | 'idle' | 'error' | 'stopped'

  return (
    <AgentCard
      agentId={agent.id}
      agentName="Error Budget Agent"
      agentShortName="Error Budget"
      icon={BarChart3}
      status={status}
      detailPath={`/agents/${agent.id}`}
      sparklineData={sparklineData}
      sparklineColor="#f59e0b"
      latestAction={latest?.description}
      latestActionTime={latest?.created_at}
      alertText={alertText}
      cardState={cardState}
    >
      <div>
        <p className="text-xs font-medium text-[var(--color-text-secondary)] mb-2">Budget Health</p>

        {comfortable > 0 && (
          <div className="flex items-center gap-2 mb-1">
            {renderMiniBars(comfortable, 'bg-green-500')}
            <span className="text-xs text-[var(--color-text-tertiary)]">{comfortable} comfortable</span>
          </div>
        )}
        {tight > 0 && (
          <div className="flex items-center gap-2 mb-1">
            {renderMiniBars(tight, 'bg-amber-400')}
            <span className="text-xs text-[var(--color-text-tertiary)]">{tight} tight</span>
          </div>
        )}
        {danger > 0 && (
          <div className="flex items-center gap-2 mb-1">
            {renderMiniBars(danger, 'bg-red-500')}
            <span className="text-xs text-[var(--color-text-tertiary)]">{danger} danger</span>
          </div>
        )}

        <p className={cn(
          'mt-2 text-xs font-medium',
          deployRisk === 'low' && 'text-green-600 dark:text-green-400',
          deployRisk === 'medium' && 'text-amber-600 dark:text-amber-400',
          deployRisk === 'high' && 'text-red-600 dark:text-red-400',
        )}>
          {deployRisk === 'low' && 'Deploy risk: LOW (most budgets healthy)'}
          {deployRisk === 'medium' && 'Deploy risk: MEDIUM (some budgets tight)'}
          {deployRisk === 'high' && 'Deploy risk: HIGH \u2014 consider freeze'}
        </p>
      </div>

      <p className="mt-2 text-xs text-[var(--color-text-tertiary)]">
        Tracking budgets for {slos.length} SLO{slos.length !== 1 ? 's' : ''}
      </p>
    </AgentCard>
  )
}
