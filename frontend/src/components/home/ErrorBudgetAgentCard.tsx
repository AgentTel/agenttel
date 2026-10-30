import { Link } from 'react-router-dom'
import { BarChart3 } from 'lucide-react'
import type { AgentInfo, SloInfo } from '../../api/client'
import { useLatestAgentAction } from '../../hooks/useAudit'
import { useSlos } from '../../hooks/useSlos'
import { formatCountOf, formatSloTarget, formatWhen } from '../../lib/format'
import { BudgetCell, STATUS_RANK } from '../../ui'
import { AgentCard, CardFailed, CardLoading } from './AgentCard'

export interface ErrorBudgetAgentCardProps {
  agent: AgentInfo
}

/** How many SLO rows the card lists; the SLOs page has the rest. */
const ROWS = 4

/** Hours of history so far, of the 24 warming up takes. */
export function warmingHours(until: string | null | undefined, now = Date.now()): number | null {
  if (!until) return null
  const left = (Date.parse(until) - now) / 3_600_000
  return Number.isFinite(left) ? Math.max(0, Math.min(24, 24 - left)) : null
}

function target(slo: SloInfo): string {
  return slo.slo_type === 'availability'
    ? `availability ${formatSloTarget(slo.slo_type, slo.target)}`
    : `p99 under ${formatSloTarget(slo.slo_type, slo.target)}`
}

/**
 * The Error Budget agent on Home (mock 1, A3): "No budgets yet" until an SLO
 * exists, then each budget with the status the API gives it, worst first. No
 * deploy advice while budgets warm up: the first 24 h swing too much.
 */
export function ErrorBudgetAgentCard({ agent }: ErrorBudgetAgentCardProps) {
  const latest = useLatestAgentAction(agent.id)
  // Shared with Home: one request. Loading and errors are said as such, never as "no budgets"
  const query = useSlos({ refetchInterval: 30_000 })
  const slos: SloInfo[] = query.data ?? []
  const warming = slos.filter(s => s.budget_warming_up)
  const until = warming.map(s => s.budget_warming_up_until).filter((t): t is string => !!t).sort().pop() ?? null
  const services = [...new Set(slos.map(s => s.service_name))]
  const worstFirst = [...slos].sort(
    (a, b) => STATUS_RANK[b.budget_status ?? 'no_data'] - STATUS_RANK[a.budget_status ?? 'no_data'],
  )

  let body
  if (query.isPending) {
    body = <CardLoading label="Loading the budgets" />
  } else if (!query.data) {
    body = <CardFailed what="the budgets" onRetry={() => void query.refetch()} />
  } else if (!slos.length) {
    body = (
      <>
        <p className="font-medium text-text">No budgets yet.</p>
        <p className="mt-0.5 text-text-2">
          Accept an SLO proposal to start one. This agent then tracks how fast each budget is spent and says when a deploy is risky.
        </p>
      </>
    )
  } else {
    body = (
      <>
        <p className="font-medium text-text">
          Tracking {formatCountOf(slos.length, 'budget')} on {services.length === 1 ? services[0] : formatCountOf(services.length, 'service')}
          {warming.length === slos.length ? ', warming up.' : '.'}
        </p>
        <ul className="mt-2.5">
          {worstFirst.slice(0, ROWS).map(slo => (
            <li key={slo.id} className="flex flex-wrap items-start justify-between gap-x-3 gap-y-1 border-t border-line py-2">
              <div className="min-w-0">
                <Link to={`/slos/${slo.id}`} className="block truncate font-mono text-[12.5px] text-text hover:underline">
                  {slo.operation_name ?? slo.service_name}
                </Link>
                <span className="text-[12.5px] text-text-3">
                  {slo.service_name} · {target(slo)}
                </span>
              </div>
              <BudgetCell
                status={slo.budget_status ?? 'no_data'}
                remaining={slo.budget_remaining}
                windowDays={slo.window_days}
                warmingUpHours={slo.budget_warming_up ? warmingHours(slo.budget_warming_up_until) : null}
              />
            </li>
          ))}
        </ul>
        {slos.length > ROWS && (
          <Link to="/slos" className="text-[12.5px] text-accent-text hover:underline">
            All {slos.length} SLOs
          </Link>
        )}
        {until && (
          <p className="mt-2 text-text-2">
            No zones, warnings or deploy advice until {formatWhen(until)}, when the budgets have 24 h of data.
          </p>
        )}
      </>
    )
  }

  return (
    <AgentCard
      agentId={agent.id}
      agentName="Error Budget Agent"
      agentShortName="Error Budget"
      icon={BarChart3}
      status={agent.status as 'running' | 'idle' | 'error' | 'stopped'}
      detailPath={`/agents/${agent.id}`}
      latestAction={latest ? `${latest.action_label ?? latest.description}${latest.service ? ` · ${latest.service}` : ''}` : undefined}
      latestActionTime={latest?.timestamp}
    >
      {body}
    </AgentCard>
  )
}
