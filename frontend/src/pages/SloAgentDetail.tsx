import type { ReactNode } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useQueries } from '@tanstack/react-query'
import { api, type FiringBurnAlert, type SloAgentInsights, type SloInfo } from '../api/client'
import { useAgentInsights } from '../hooks/useAgentInsights'
import { useSlos } from '../hooks/useSlos'
import { formatBudgetLeft, formatBurn, formatHours, formatWhen, measuredOver } from '../lib/format'
import { AgentPage } from '../components/agent-page/AgentPage'
import { BudgetRow, sloLabel } from '../components/agent-page/BudgetRow'
import { NextStep, Verdict } from '../components/agent-page/Verdict'
import { useDecisionQueue } from '../components/decisions/useDecisionQueue'
import { Banner } from '@/ui/Banner'
import { Button } from '@/ui/Button'
import { Card, SectionHeader } from '@/ui/Card'
import { Tag } from '@/ui/Pill'

const AGENT_ID = 'slo-agent'

export function SloAgentDetail() {
  const { agentId = AGENT_ID } = useParams<{ agentId: string }>()
  const scope = useScope()
  return (
    <AgentPage
      agentId={agentId}
      description="Proposes SLOs from your traffic and watches the ones you accept."
      scope={scope}
      asksAbout="The agent asks here before it creates or changes an SLO."
      stopNote="It stops checking SLOs and making proposals, and won't raise burn alerts until you start it. Your SLOs and waiting proposals stay."
      howItDecides={[
        {
          term: 'Proposals',
          detail:
            'An availability and a latency SLO for each entry operation with traffic. Under 24 hours of data a proposal is marked provisional. The agent re-checks waiting proposals daily, and availability ones under 24 hours of data hourly, unless you changed the target.',
        },
        { term: 'Burn alerts', detail: <BurnAlertRules agentId={agentId} /> },
      ]}
      overview={({ agent, staleSince }) => <Overview agentId={agent.id} staleSince={staleSince} />}
    />
  )
}

/** "watching 2 SLOs", or null with none: a value, not an element, so the status line can leave it out. */
function useScope(): ReactNode {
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

/** Operations with an SLO, per service: "checkout 1 of 3". A service with none to cover has no line. */
function coverageByService(insights: SloAgentInsights) {
  return insights.coverage
    .filter(c => c.operations.length > 0)
    .map(c => ({
      service: c.service_name,
      covered: c.operations.filter(o => o.slos.availability || o.slos.latency).length,
      total: c.operations.length,
    }))
}

/** "1 of 9 operations have an SLO", or that there are none to cover. */
function coverageHeadline({ covered_operations: covered, total_operations: total }: SloAgentInsights['summary']): string {
  if (total === 0) return 'No operations to cover yet'
  return `${covered} of ${total} operation${total === 1 ? ' has' : 's have'} an SLO`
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
  const proposalItems = queue.items.filter(i => i.kind === 'proposals')
  // Proposals only: an agent's request to act isn't one
  const proposalCount = proposalItems.reduce((n, i) => n + (i.kind === 'proposals' ? i.proposals.length : 0), 0)
  const ops = proposalItems.filter(i => i.kind === 'proposals' && !coveredOps.has(`${i.service}|${i.operation}`)).length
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
        headline={coverageHeadline(summary)}
        facts={proposalCount ? [`${proposalCount} proposal${proposalCount === 1 ? '' : 's'} would cover ${ops} more`] : undefined}
        detail={
          provisional
            ? 'Some proposals are provisional: they rest on under 24 hours of data. The agent re-checks availability ones hourly, unless you changed the target, and latency ones daily.'
            : undefined
        }
        staleSince={staleSince}
      >
        <ul aria-label="Coverage by service" className="m-0 flex list-none flex-wrap gap-1.5 p-0">
          {coverageByService(insights.data).map(c => (
            <li key={c.service} className="rounded-full border border-line px-2.5 py-0.5 text-xs text-text-2">
              <b className="font-medium text-text">{c.service}</b> {c.covered} of {c.total}
            </li>
          ))}
        </ul>
        {proposalCount > 0 && (
          <NextStep
            action={
              <Link to="?tab=decisions" className="text-[13px] font-medium text-accent-text hover:underline">
                Review
              </Link>
            }
          >
            {proposalCount} proposal{proposalCount === 1 ? '' : 's'} waiting for you
          </NextStep>
        )}
      </Verdict>

      <FiringAlerts slos={list} />

      {warmingUntil && (
        <Banner title="Budgets warming up.">Zones and budget warnings start {formatWhen(warmingUntil)}.</Banner>
      )}

      <Card padding="none">
        <SectionHeader
          as="h3"
          className="mb-0 px-4 pt-3"
          title="Watching"
          description={slos.data ? `${list.length} SLO${list.length === 1 ? '' : 's'} · burn over the last hour` : 'Burn over the last hour'}
        />
        {!slos.data && slos.isError ? (
          // Not loaded is not "no SLOs"
          <div className="px-4 py-3">
            <Banner
              tone="warn"
              title="Couldn't load the SLOs."
              action={
                <Button size="sm" onClick={() => void slos.refetch()}>
                  Try again
                </Button>
              }
            />
          </div>
        ) : slos.isLoading ? (
          <div role="status" aria-label="Loading SLOs" className="mx-4 my-3 h-16 animate-pulse rounded-lg bg-surface-2" />
        ) : list.length === 0 ? (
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
                sub={`${s.statement} · ${s.window_days}-day window`}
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

/**
 * An insight only when there is one: the burn alerts firing now. The API marks a
 * firing SLO (`budget_status_reason: alert_firing`) and serves its most severe alert
 * with its budget; the agent's alert memory keeps past ones too, so it isn't used here.
 */
function FiringAlerts({ slos }: { slos: SloInfo[] }) {
  const firing = slos.filter(s => s.budget_status_reason === 'alert_firing')
  const budgets = useQueries({
    queries: firing.map(s => ({ queryKey: ['slo-budget', s.id], queryFn: () => api.getSlobudget(s.id), refetchInterval: 60_000 })),
  })
  return (
    <>
      {firing.map((s, i) => {
        const alert = budgets[i]?.data?.budget?.firing_alert
        return alert ? <BurnAlert key={s.id} slo={s} alert={alert} since={budgets[i]?.data?.budget?.status_since} /> : null
      })}
    </>
  )
}

function BurnAlert({ slo, alert, since }: { slo: SloInfo; alert: FiringBurnAlert; since?: string | null }) {
  return (
    <Card>
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-[15px] font-semibold text-text">Burn alert</h3>
        <Tag>{alert.severity.charAt(0).toUpperCase() + alert.severity.slice(1)}</Tag>
        {since && <span className="text-xs text-text-3">since {formatWhen(since)}</span>}
      </div>
      <p className="m-0 mt-1.5 text-[13px] text-text-2">
        <b className="font-medium text-text">{sloLabel(slo)}</b> is burning {formatBurn(alert.long_burn_rate)} over{' '}
        {formatHours(alert.long_window_hours)} and {formatBurn(alert.short_burn_rate)} over {formatHours(alert.short_window_minutes / 60)}, with{' '}
        {formatBudgetLeft(slo.budget_remaining)} of the budget left{measuredOver(slo.budget_covered_from, slo.window_days)}.
      </p>
      <Link to={`/slos/${encodeURIComponent(slo.id)}`} className="mt-1.5 inline-block text-[13px] text-accent-text hover:underline">
        Open SLO
      </Link>
    </Card>
  )
}
