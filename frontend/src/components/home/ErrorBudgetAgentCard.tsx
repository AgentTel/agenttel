import { Link } from 'react-router-dom'
import { BarChart3, CheckCircle2, PauseCircle } from 'lucide-react'
import type { AgentInfo, SloInfo } from '../../api/client'
import { useErrorBudgetAgentInsights } from '../../hooks/useAgentInsights'
import { useLatestAgentAction } from '../../hooks/useAudit'
import { useSlos } from '../../hooks/useSlos'
import { formatCountOf, formatWhen } from '../../lib/format'
import { cn } from '../../lib/utils'
import { BudgetCell, STATUS_RANK } from '../../ui'
import { deployAnswer, warmingWithoutAdvice, worstFirst, type DeployAnswer } from '../agent-page/deployAdvice'
import { needsOperation, noDataText } from '../slo/sloText'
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

const ANSWER_TONE: Record<DeployAnswer['tone'], string> = {
  ok: 'text-ok-text',
  warn: 'text-warn-text',
  bad: 'text-bad-text',
  warming: 'text-wu-text',
  info: 'text-text',
}

/**
 * The Error Budget agent on Home: "No budgets yet" until an SLO
 * exists, then each budget with the status the API gives it, worst first, and the
 * agent's answer to "Can I deploy?", the same one its page gives. No deploy advice
 * while budgets warm up (the first 24 h swing too much), unless one of them holds its
 * service's deploys (the insights' warming_up_holds), and none from a stopped agent.
 */
export function ErrorBudgetAgentCard({ agent }: ErrorBudgetAgentCardProps) {
  const latest = useLatestAgentAction(agent.id)
  // Shared with Home: one request. Loading and errors are said as such, never as "no budgets"
  const query = useSlos({ refetchInterval: 30_000 })
  const slos: SloInfo[] = query.data ?? []
  const warming = slos.filter(s => s.budget_warming_up)
  const until = warming.map(s => s.budget_warming_up_until).filter((t): t is string => !!t).sort().pop() ?? null
  // One that needs an operation is listed, but has no budget to track
  const tracked = slos.filter(s => !needsOperation(s))
  const services = [...new Set(tracked.map(s => s.service_name))]
  const rows = [...slos].sort(
    (a, b) => STATUS_RANK[b.budget_status ?? 'no_data'] - STATUS_RANK[a.budget_status ?? 'no_data'],
  )
  const insights = useErrorBudgetAgentInsights(agent.id, { refetchInterval: 60_000 })
  // A stopped agent's answer is its last one: not advice for a deploy now
  const checking = agent.status !== 'stopped' && agent.status !== 'error'
  const holds = insights.data?.warming_up_holds ?? []
  const answer = checking && insights.data ? deployAnswer(worstFirst(insights.data.service_budgets), slos, undefined, holds) : null
  // A held service has its advice: it isn't counted as warming up with none
  const warmingServices = warmingWithoutAdvice(insights.data?.warming_up_services ?? [], holds)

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
          {tracked.length ? (
            <>
              Tracking {formatCountOf(tracked.length, 'budget')} on {services.length === 1 ? services[0] : formatCountOf(services.length, 'service')}
              {warming.length === tracked.length ? ', warming up.' : '.'}
            </>
          ) : (
            'No budgets yet.'
          )}
        </p>
        <ul className="mt-2.5">
          {rows.slice(0, ROWS).map(slo => (
            <li key={slo.id} className="flex flex-wrap items-start justify-between gap-x-3 gap-y-1 border-t border-line py-2">
              <div className="min-w-0">
                <Link to={`/slos/${slo.id}`} className="block truncate font-mono text-[12.5px] text-text hover:underline">
                  {slo.operation_name ?? slo.service_name}
                </Link>
                <span className="text-[12.5px] text-text-3">
                  {slo.service_name} · {slo.statement}
                </span>
              </div>
              <BudgetCell
                status={slo.budget_status ?? 'no_data'}
                remaining={slo.budget_remaining}
                windowDays={slo.window_days}
                noDataText={noDataText(slo)}
                warmingUpHours={slo.budget_warming_up ? warmingHours(slo.budget_warming_up_until) : null}
                coveredFrom={slo.budget_covered_from}
              />
            </li>
          ))}
        </ul>
        {slos.length > ROWS && (
          <Link to="/slos" className="text-[12.5px] text-accent-text hover:underline">
            All {slos.length} SLOs
          </Link>
        )}
        {answer ? (
          <p className="mt-2.5 flex items-start gap-1.5 text-text-2">
            {answer.tone === 'bad' ? (
              <PauseCircle className={cn('mt-px h-4 w-4 flex-none', ANSWER_TONE[answer.tone])} aria-hidden="true" />
            ) : (
              <CheckCircle2 className={cn('mt-px h-4 w-4 flex-none', ANSWER_TONE[answer.tone])} aria-hidden="true" />
            )}
            <span className="min-w-0">
              <b className={cn('font-medium', ANSWER_TONE[answer.tone])}>{answer.headline}</b>
              {': '}
              {[...answer.facts, ...(warmingServices ? [`${warmingServices} warming up, no advice yet`] : [])].join(' · ')}
            </span>
          </p>
        ) : (
          until && (
            <p className="mt-2 text-text-2">
              No zones, warnings or deploy advice until {formatWhen(until)}, when the budgets have 24 h of data.
            </p>
          )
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
