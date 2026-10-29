import { lazy } from 'react'
import { BarChart3 } from 'lucide-react'
import { ErrorBudgetAgentCard } from '../../components/home/ErrorBudgetAgentCard'
import type { Extensions, HomeAgentCardProps } from '../../extensions/types'

const ErrorBudgetAgentDetail = lazy(() =>
  import('../../pages/ErrorBudgetAgentDetail').then(m => ({ default: m.ErrorBudgetAgentDetail })),
)

function ErrorBudgetHomeCard({ agent, slos, budgets, sparklineData }: HomeAgentCardProps) {
  return <ErrorBudgetAgentCard agent={agent} slos={slos} budgets={budgets} sparklineData={sparklineData} />
}

export const errorBudgetExtension: Partial<Extensions> = {
  agentMeta: [{
    id: 'error-budget-agent', type: 'error-budget', label: 'Error Budget Agent', abbr: 'EB',
    color: '#f59e0b', chartColor: '#9333ea', badgeClass: 'bg-amber-100 text-amber-700',
    icon: BarChart3, order: 40,
    description: 'Tracks error budgets and recommends burn-rate policies',
    learningText: 'Computing error budgets...',
    policy: { label: 'Error Budget agent', description: 'Records deploy freezes and raises budget warnings.' },
    coverageKey: 'error_budget',
  }],
  agentPages: { 'error-budget-agent': ErrorBudgetAgentDetail },
  homeAgentCards: { 'error-budget-agent': ErrorBudgetHomeCard },
}
