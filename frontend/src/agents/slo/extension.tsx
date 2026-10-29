import { lazy } from 'react'
import { Target } from 'lucide-react'
import { SloAgentCard } from '../../components/home/SloAgentCard'
import type { Extensions, HomeAgentCardProps } from '../../extensions/types'

const SloAgentDetail = lazy(() => import('../../pages/SloAgentDetail').then(m => ({ default: m.SloAgentDetail })))

function SloHomeCard({ agent, slos, services, budgets, sparklineData }: HomeAgentCardProps) {
  return <SloAgentCard agent={agent} slos={slos} services={services} budgets={budgets} sparklineData={sparklineData} />
}

export const sloExtension: Partial<Extensions> = {
  agentMeta: [{
    id: 'slo-agent', type: 'slo', label: 'SLO Agent', abbr: 'SLO',
    color: '#3b82f6', chartColor: '#2563eb', badgeClass: 'bg-emerald-100 text-emerald-700',
    icon: Target, order: 10,
    description: 'Analyzes service performance and proposes SLOs',
    learningText: 'Analyzing traffic patterns and baselines...',
    policy: { label: 'SLO agent', description: 'Creates SLOs for your operations and changes their targets.' },
    coverageKey: 'slo',
  }],
  agentPages: { 'slo-agent': SloAgentDetail },
  homeAgentCards: { 'slo-agent': SloHomeCard },
}
