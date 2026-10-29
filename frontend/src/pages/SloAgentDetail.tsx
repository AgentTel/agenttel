import { Link, useParams } from 'react-router-dom'
import type { BurnRateAlert, SloAgentInsights } from '../api/client'
import { useAgentInsights } from '../hooks/useAgentInsights'
import { useSlos } from '../hooks/useSlos'
import { formatBudgetLeft, formatBurn, formatHours, formatWhen } from '../lib/format'
import { AgentPage } from '../components/agent-page/AgentPage'
import { BudgetRow, sloLabel, sloTargetText } from '../components/agent-page/BudgetRow'
import { NextStep, Verdict } from '../components/agent-page/Verdict'
import { useDecisionQueue } from '../components/decisions/useDecisionQueue'
import { Banner } from '@/ui/Banner'
import { Button } from '@/ui/Button'
import { Card, SectionHeader } from '@/ui/Card'
import { Tag } from '@/ui/Pill'

const AGENT_ID = 'slo-agent'

export function SloAgentDetail() {
  const { agentId = AGENT_ID } = useParams<{ agentId: string }>()
  return (
    <AgentPage
      agentId={agentId}
      description="Proposes SLOs from your traffic and watches the ones you accept."
      scope={<Scope />}
      asksAbout="The agent asks here before it creates or changes an SLO."
      stopNote="It stops checking SLOs and making proposals, and won't raise burn alerts until you start it. Your SLOs and waiting proposals stay."
      howItDecides={[
        {
          term: 'Proposals',
          detail:
            'An availability and a latency SLO for each entry operation with traffic. Under 24 hours of data a proposal is marked provisional, and waiting proposals are re-checked daily.',
        },
        { term: 'Burn alerts', detail: <BurnAlertRules agentId={agentId} /> },
      ]}
      overview={({ agent, staleSince }) => <Overview agentId={agent.id} staleSince={staleSince} />}
    />
  )
}

function Scope() {
  const slos = useSlos()
  const n = slos.data?.length ?? 0
  return n ? <>watching {n} SLO{n === 1 ? '' : 's'}</> : null
}

/** The alert rules the agent runs, as the API serves them. */
function BurnAlertRules({ agentId }: { agentId: string }) {
  const insights = useAgentInsights(agentId)
  const rows = insights.data?.benchmarks?.burn_rate_alert_windows ?? []
  if (!rows.length) return <>Multiwindow burn-rate alerts, as in the Google SRE Workbook.</>
  return (
    <ul className="m-0 grid list-none gap-0.5 p-0">
      {rows.map(r => (
        <li key={`${r.severity}-${r.burn_rate}`}>
          {/* A threshold as configured, not rounded like a measured burn */}
          {r.severity.charAt(0).toUpperCase() + r.severity.slice(1)} at {r.burn_rate}×: {r.description}
        </li>
      ))}
    </ul>
  )
}

/** Operations with an SLO, per service: "checkout 1 of 3". */
function coverageByService(insights: SloAgentInsights) {
  return insights.coverage.map(c => ({
    service: c.service_name,
    covered: c.operations.filter(o => o.slos.availability || o.slos.latency).length,
    total: c.operations.length,
  }))
}

function Overview({ agentId, staleSince }: { agentId: string; staleSince: string | null }) {
  const insights = useAgentInsights(agentId)
  const slos = useSlos({ refetchInterval: 30_000 })
  const queue = useDecisionQueue({ agentId })

  if (insights.isLoading) return <div role="status" aria-label="Loading coverage" className="h-48 animate-pulse rounded-token bg-surface-2" />
  if (insights.isError || !insights.data) {
    return (
      <Banner tone="warn" title="Couldn't load what the agent watches." action={<Button size="sm" onClick={() => void insights.refetch()}>Try again</Button>} />
    )
  }

  const { summary } = insights.data
  // Operations a proposal would newly cover: one that already has an SLO isn't "more"
  const coveredOps = new Set(
    insights.data.coverage.flatMap(c => c.operations.filter(o => o.slos.availability || o.slos.latency).map(o => `${c.service_name}|${o.name}`)),
  )
  const ops = queue.items.filter(i => i.kind === 'proposals' && !coveredOps.has(`${i.service}|${i.operation}`)).length
  const provisional = queue.items.some(i => i.kind === 'proposals' && i.proposals.some(p => p.provisional))
  const list = slos.data ?? []
  const warmingUntil = list
    .map(s => s.budget_warming_up_until)
    .filter((t): t is string => !!t)
    .sort()[0]

  return (
    <>
      <Verdict
        question="How much is covered?"
        tone="info"
        headline={`${summary.covered_operations} of ${summary.total_operations} operation${summary.total_operations === 1 ? ' has' : 's have'} an SLO`}
        facts={queue.count ? [`${queue.count} proposal${queue.count === 1 ? '' : 's'} would cover ${ops} more`] : undefined}
        detail={provisional ? 'Some proposals are provisional: they rest on under 24 hours of data, and the agent re-checks them daily.' : undefined}
        staleSince={staleSince}
      >
        <ul aria-label="Coverage by service" className="m-0 flex list-none flex-wrap gap-1.5 p-0">
          {coverageByService(insights.data).map(c => (
            <li key={c.service} className="rounded-full border border-line px-2.5 py-0.5 text-xs text-text-2">
              <b className="font-medium text-text">{c.service}</b> {c.covered} of {c.total}
            </li>
          ))}
        </ul>
        {queue.count > 0 && (
          <NextStep
            action={
              <Link to="?tab=decisions" className="text-[13px] font-medium text-accent-text hover:underline">
                Review
              </Link>
            }
          >
            {queue.count} proposal{queue.count === 1 ? '' : 's'} waiting for you
          </NextStep>
        )}
      </Verdict>

      {insights.data.alerts.map(alert => (
        <BurnAlert key={`${alert.slo_id}-${alert.alert_window.long_window_hours}`} alert={alert} />
      ))}

      {warmingUntil && (
        <Banner title="Budgets warming up.">Zones and warnings start {formatWhen(warmingUntil)}.</Banner>
      )}

      <Card padding="none">
        <SectionHeader
          as="h3"
          className="mb-0 px-4 pt-3"
          title="Watching"
          description={`${list.length} SLO${list.length === 1 ? '' : 's'} · burn over the last hour`}
        />
        {list.length === 0 ? (
          <p className="m-0 px-4 py-3 text-[13px] text-text-2">No SLOs yet. Accept a proposal and the agent starts watching it.</p>
        ) : (
          <ul aria-label="SLOs" className="m-0 mt-2 list-none p-0">
            {list.map(s => (
              <BudgetRow
                key={s.id}
                slo={s}
                muted={s.budget_status === 'no_data'}
                name={
                  <Link to={`/slos/${encodeURIComponent(s.id)}`} className="hover:underline">
                    {sloLabel(s)}
                  </Link>
                }
                sub={`${sloTargetText(s)} · ${s.window_days}-day window`}
              />
            ))}
          </ul>
        )}
        <p className="m-0 border-t border-line px-4 py-2 text-xs text-text-3">
          History and charts for each SLO are on its{' '}
          <Link to="/slos" className="text-accent-text hover:underline">
            SLO page
          </Link>
          .
        </p>
      </Card>
    </>
  )
}

/** An insight only when there is one (B18): a firing burn alert, with its windows and the way to the SLO. */
function BurnAlert({ alert }: { alert: BurnRateAlert }) {
  const w = alert.alert_window
  return (
    <Card>
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-[15px] font-semibold text-text">Burn alert</h3>
        <Tag>{alert.severity.charAt(0).toUpperCase() + alert.severity.slice(1)}</Tag>
        <span className="text-xs text-text-3">since {formatWhen(alert.fired_at)}</span>
      </div>
      <p className="m-0 mt-1.5 text-[13px] text-text-2">
        <b className="font-medium text-text">
          {alert.service} · {alert.operation}
        </b>{' '}
        is burning {formatBurn(w.long_avg_burn_rate)} over {formatHours(w.long_window_hours)} and {formatBurn(w.short_avg_burn_rate)} over{' '}
        {formatHours(w.short_window_minutes / 60)}, with {formatBudgetLeft(alert.budget_remaining)} of the budget left.
      </p>
      <Link to={`/slos/${encodeURIComponent(alert.slo_id)}`} className="mt-1.5 inline-block text-[13px] text-accent-text hover:underline">
        Open SLO
      </Link>
    </Card>
  )
}
