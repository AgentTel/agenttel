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
      {/* Scope line — above key visual */}
      <p className="text-xs text-[var(--color-text-tertiary)] mt-1">
        Tracking budgets for {slos.length} SLO{slos.length !== 1 ? 's' : ''}
      </p>

      {/* Key Visual — Budget health distribution */}
      <div className="mt-2 space-y-1">
        <p className="text-xs text-[var(--color-text-secondary)] mb-1">Budget Health</p>

        {comfortable > 0 && (
          <div className="flex items-center gap-2">
            {renderMiniBars(comfortable, 'bg-[var(--color-severity-ok)]')}
            <span className="text-xs text-[var(--color-severity-ok)]">{comfortable} comfortable</span>
          </div>
        )}
        {tight > 0 && (
          <div className="flex items-center gap-2">
            {renderMiniBars(tight, 'bg-[var(--color-severity-warning)]')}
            <span className="text-xs text-[var(--color-severity-warning)]">{tight} tight</span>
          </div>
        )}
        {danger > 0 && (
          <div className="flex items-center gap-2">
            {renderMiniBars(danger, 'bg-[var(--color-severity-critical)]')}
            <span className="text-xs text-[var(--color-severity-critical)]">{danger} danger &#x26A0;</span>
          </div>
        )}
      </div>

      {/* Deploy risk indicator */}
      <p className={cn(
        'mt-2 text-xs font-medium',
        deployRisk === 'low' && 'text-[var(--color-severity-ok)]',
        deployRisk === 'medium' && 'text-[var(--color-severity-warning)]',
        deployRisk === 'high' && 'text-[var(--color-severity-critical)]',
      )}>
        {deployRisk === 'low' && 'Deploy risk: LOW (most budgets healthy)'}
        {deployRisk === 'medium' && 'Deploy risk: MEDIUM (some budgets tight)'}
        {deployRisk === 'high' && 'Deploy risk: HIGH \u2014 consider freeze'}
      </p>

      {/* Freeze mode — when any budget is critically low */}
      {(() => {
        const freezeBudget = budgets?.find(b => b.remaining_pct < 5)
        if (!freezeBudget) return null
        const freezeSlo = slos.find(s => s.id === freezeBudget.slo_id)
        return (
          <div className="mt-2 rounded-lg bg-[color-mix(in_srgb,var(--color-severity-warning),transparent_85%)] border border-[color-mix(in_srgb,var(--color-severity-warning),transparent_60%)] p-2.5">
            <p className="text-xs font-bold text-[var(--color-severity-warning)] uppercase tracking-wide">
              Deploy Freeze Recommended
            </p>
            <p className="mt-1 text-xs text-[var(--color-text-secondary)]">
              {freezeSlo?.service_name ?? 'Unknown service'} &mdash; {freezeBudget.remaining_pct.toFixed(1)}% budget remaining
            </p>
            <div className="mt-2 flex items-center gap-2">
              <button
                className="text-xs px-2 py-1 rounded bg-[var(--color-bg-tertiary)] text-[var(--color-text-secondary)] hover:bg-[var(--color-bg-secondary)] transition-colors"
                onClick={(e) => e.stopPropagation()}
              >
                Override freeze
              </button>
              <button
                className="text-xs px-2 py-1 rounded bg-[var(--color-bg-tertiary)] text-[var(--color-text-secondary)] hover:bg-[var(--color-bg-secondary)] transition-colors"
                onClick={(e) => e.stopPropagation()}
              >
                See details
              </button>
            </div>
          </div>
        )
      })()}
    </AgentCard>
  )
}
