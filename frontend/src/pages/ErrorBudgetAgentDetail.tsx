import type { ReactNode } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { api, type AgentInfo, type ErrorBudgetServiceStatus, type SloInfo } from '../api/client'
import { useErrorBudgetAgentInsights } from '../hooks/useAgentInsights'
import { useServices } from '../hooks/useServices'
import { useSlos } from '../hooks/useSlos'
import { formatBudgetLeft, formatBurn, formatCoverage, formatHours, formatWhen } from '../lib/format'
import { AgentPage } from '../components/agent-page/AgentPage'
import { BudgetRow, sloLabel, sloTargetText } from '../components/agent-page/BudgetRow'
import { NextStep, Verdict, type VerdictTone } from '../components/agent-page/Verdict'
import { useDecisionActions } from '../components/decisions/useDecisionActions'
import { useDecisionQueue, type ApprovalItem } from '../components/decisions/useDecisionQueue'
import { Banner } from '@/ui/Banner'
import { Button } from '@/ui/Button'
import { Card, SectionHeader } from '@/ui/Card'
import { Tag } from '@/ui/Pill'
import { toastDone, toastFailed } from '@/ui/toast'

const AGENT_ID = 'error-budget-agent'
/** The one request "Record freeze" approves. An override (`override_deployment_freeze`) lets deploys through: never this. */
const FREEZE_REQUEST = 'enforce_deployment_freeze'
type Zone = ErrorBudgetServiceStatus['zone']

/** The agent's zone for a service, said as deploy advice: safe, with care, fixes only, hold (DS6: nuance in the verb). */
const ADVICE: Record<Zone, { tone: VerdictTone; say: (service: string) => string }> = {
  green: { tone: 'ok', say: s => `Safe to deploy ${s}` },
  yellow: { tone: 'warn', say: s => `Deploy ${s} with care` },
  orange: { tone: 'warn', say: s => `Deploy fixes only to ${s}` },
  red: { tone: 'bad', say: s => `Hold deploys to ${s}` },
}
const ZONE_RANK: Record<Zone, number> = { green: 0, yellow: 1, orange: 2, red: 3 }

/**
 * The agent's thresholds, from its params as `_classify_zone` reads them (numbers or
 * numeric strings), the backend's defaults otherwise. A service can be given its own
 * zone thresholds; the API doesn't serve those back, so these are the agent's.
 */
function thresholds(agent: AgentInfo) {
  const param = (key: string, fallback: number) => {
    const value = Number(agent.config.params?.[key])
    return agent.config.params?.[key] != null && Number.isFinite(value) ? value : fallback
  }
  const pct = (fraction: number) => `${Math.round(fraction * 100)}%`
  const orange = param('zone_orange_threshold', 0.1)
  return {
    green: pct(param('zone_green_threshold', 0.5)),
    yellow: pct(param('zone_yellow_threshold', 0.25)),
    orange: pct(orange),
    lift: pct(param('freeze_lift_threshold', orange + 0.05)),
    /** Checks in a row under the freeze threshold before it asks. */
    sustained: param('freeze_sustained_cycles', 2),
    /** After Not now, the agent asks again this many hours later if a freeze is still needed. */
    reaskHours: param('freeze_reask_hours', 6),
  }
}

function zoneOf(s: ErrorBudgetServiceStatus): Zone {
  return s.is_frozen ? 'red' : s.zone
}

/** What sets a service's budget, as the agent counts it: measured, not warming up. */
function counts(slo: SloInfo) {
  return slo.budget_status !== 'no_data' && slo.budget_status !== 'warming_up' && !slo.budget_warming_up && slo.budget_remaining != null
}

/** A service's budget is its tightest SLO's: the one with the least left, of those that count. */
function tightest(slos: SloInfo[], service: string) {
  return slos.filter(s => s.service_name === service && counts(s)).sort((a, b) => (a.budget_remaining ?? 1) - (b.budget_remaining ?? 1))[0]
}

/**
 * When the budget runs out, from the API's exhaustion hours: "won't run out this
 * window", "runs out in about 10 h at this burn", "budget spent". Latency SLOs have
 * no exhaustion hours: their budget is the p99 against the target.
 */
function runsOut(slo: SloInfo | undefined): string | null {
  if (!slo) return null
  if ((slo.budget_remaining ?? 1) <= 0 || slo.budget_status_reason === 'budget_spent') return 'budget spent'
  if (slo.slo_type !== 'availability') {
    if (slo.burn_rate == null) return null
    return `p99 at ${formatBurn(slo.burn_rate)} its target · last hour`
  }
  const hours = slo.budget_exhaustion_hours
  if (hours == null) return "isn't burning"
  if (hours > slo.window_days * 24) return "won't run out this window"
  return `runs out in about ${formatHours(hours)} at this burn`
}

function freezeAsks(items: ReturnType<typeof useDecisionQueue>['items'], service: string) {
  return items.find(
    (i): i is ApprovalItem =>
      i.kind === 'approval' &&
      i.approval.action_type === FREEZE_REQUEST &&
      (i.approval.params?.service ?? i.approval.params?.service_name) === service,
  )
}

export function ErrorBudgetAgentDetail() {
  const { agentId = AGENT_ID } = useParams<{ agentId: string }>()
  return (
    <AgentPage
      agentId={agentId}
      description="Says whether it's safe to deploy each service, from its error budget."
      scope={<Scope />}
      asksAbout="The agent asks here before it records a freeze. It warns, and lifts freezes, without asking."
      stopNote="It stops checking budgets, and won't warn or advise a freeze until you start it. A recorded freeze stays until someone lifts it."
      howItDecides={howItDecides}
      overview={({ agent, staleSince }) => <Overview agent={agent} staleSince={staleSince} />}
    />
  )
}

function Scope() {
  const slos = useSlos()
  const list = slos.data ?? []
  if (!list.length) return null
  const services = new Set(list.map(s => s.service_name)).size
  return <>watching {list.length} SLO{list.length === 1 ? '' : 's'} on {services} service{services === 1 ? '' : 's'}</>
}

function howItDecides(agent: AgentInfo) {
  const t = thresholds(agent)
  return [
    {
      term: 'Deploy advice',
      detail: `From each service’s tightest budget: safe over ${t.green} left, with care down to ${t.yellow}, fixes only down to ${t.orange}. These are the agent’s thresholds; a service can be given its own.`,
    },
    {
      term: 'Freezes',
      detail: `Under ${t.orange} for ${t.sustained} checks in a row it asks you to record a freeze. It warns, and lifts a freeze once the budget is back above ${t.lift}, by itself.`,
    },
    { term: 'Warming up', detail: 'For a service’s first 24 hours of data it shows budgets but gives no advice and no warnings.' },
  ]
}

function Overview({ agent, staleSince }: { agent: AgentInfo; staleSince: string | null }) {
  const agentId = agent.id
  const { lift, reaskHours } = thresholds(agent)
  const insights = useErrorBudgetAgentInsights(agentId)
  const slos = useSlos({ refetchInterval: 30_000 })
  const services = useServices()
  const queue = useDecisionQueue({ agentId })

  if (insights.isLoading || slos.isLoading) {
    return <div role="status" aria-label="Loading budgets" className="h-48 animate-pulse rounded-token bg-surface-2" />
  }
  // Nothing to judge from: an error, never an empty answer
  if (!insights.data || !slos.data) {
    return (
      <Banner
        tone="warn"
        title="Couldn't load the budgets."
        action={
          <Button size="sm" onClick={() => void Promise.all([insights.refetch(), slos.refetch()])}>
            Try again
          </Button>
        }
      >
        The agent may still be running; its answer will show once this loads.
      </Banner>
    )
  }

  const budgets = [...insights.data.service_budgets].sort((a, b) => ZONE_RANK[zoneOf(b)] - ZONE_RANK[zoneOf(a)] || a.service.localeCompare(b.service))
  const warming = insights.data.warming_up_services ?? []
  const allSlos = slos.data
  const noBudget = (services.data ?? []).filter(s => s.status === 'no_slo')
  const waitingProposals = noBudget.reduce((n, s) => n + (s.pending_proposals ?? 0), 0)
  // The shortest history, in its own SLO's window: the line can't overstate what's measured
  const shortest = budgets.filter(b => b.covered_from).sort((a, b) => b.covered_from!.localeCompare(a.covered_from!))[0]
  const coverage = shortest ? formatCoverage(shortest.covered_from, tightest(allSlos, shortest.service)?.window_days ?? 30) : null
  const frozen = Object.values(insights.data.freeze_history).flat()

  return (
    <>
      <DeployVerdict budgets={budgets} warming={warming} slos={allSlos} queue={queue.items} lift={lift} reaskHours={reaskHours} staleSince={staleSince}>
        {waitingProposals > 0 && (
          <NextStep
            action={
              <Link to="/decisions" className="text-[13px] font-medium text-accent-text hover:underline">
                Review
              </Link>
            }
          >
            {noBudget.length} service{noBudget.length === 1 ? ' has' : 's have'} no budget yet (no SLO): {waitingProposals} proposal
            {waitingProposals === 1 ? '' : 's'} waiting
          </NextStep>
        )}
      </DeployVerdict>

      <Card padding="none">
        <SectionHeader
          as="h3"
          className="mb-0 px-4 pt-3"
          title="Services"
          description="Each budget is its tightest SLO's; burn over the last hour."
        />
        {budgets.length + warming.length === 0 ? (
          <p className="m-0 px-4 py-3 text-[13px] text-text-2">No service has a budget yet. The agent starts one for every SLO you accept.</p>
        ) : (
          <ul aria-label="Service budgets" className="m-0 mt-2 list-none p-0">
            {budgets.map(b => {
              const slo = tightest(allSlos, b.service)
              if (!slo) return null
              return (
                <BudgetRow
                  key={b.service}
                  slo={slo}
                  name={
                    <span className="inline-flex flex-wrap items-center gap-1.5">
                      {b.service}
                      {b.is_frozen && <Tag>Frozen</Tag>}
                    </span>
                  }
                  sub={`${b.slo_count} SLO${b.slo_count === 1 ? '' : 's'} · budget from ${slo.operation_name ?? slo.service_name} ${sloTargetText(slo)}`}
                />
              )
            })}
            {allSlos
              .filter(s => warming.includes(s.service_name) && (s.budget_status === 'warming_up' || s.budget_warming_up))
              .map(s => (
                <BudgetRow key={s.id} slo={s} name={sloLabel(s)} sub={sloTargetText(s)} />
              ))}
            {allSlos
              .filter(s => s.budget_status === 'no_data')
              .map(s => (
                <BudgetRow key={s.id} slo={s} muted name={sloLabel(s)} sub={sloTargetText(s)} />
              ))}
          </ul>
        )}
        {services.isError && !services.data ? (
          <div className="border-t border-line px-4 py-3">
            <Banner
              tone="warn"
              title="Couldn't load which services have no budget yet."
              action={
                <Button size="sm" onClick={() => void services.refetch()}>
                  Try again
                </Button>
              }
            />
          </div>
        ) : (
          noBudget.length > 0 && (
            <div className="border-t border-line px-4 py-3">
              <h4 className="m-0 mb-1.5 text-xs font-semibold uppercase tracking-wider text-text-3">No budget yet</h4>
              <ul className="m-0 grid list-none gap-1 p-0 text-[13px]">
                {noBudget.map(s => (
                  <li key={s.name} className="flex flex-wrap items-center gap-x-3">
                    <b className="font-medium text-text">{s.name}</b>
                    <span className="text-text-2">
                      no SLO{s.pending_proposals ? ` · ${s.pending_proposals} proposal${s.pending_proposals === 1 ? '' : 's'} waiting` : ''}
                    </span>
                  </li>
                ))}
              </ul>
            </div>
          )
        )}
        {coverage && (
          <p className="m-0 border-t border-line px-4 py-2 text-xs text-text-3" title={coverage.explanation}>
            {budgets.length > 1 ? `The shortest history, ${shortest!.service}'s, is ` : 'Budgets are '}
            {coverage.text.charAt(0).toLowerCase() + coverage.text.slice(1)}.
          </p>
        )}
      </Card>

      {frozen.length === 0 && <p className="m-0 text-[13px] text-text-3">No freezes recorded.</p>}
      <FreezeExplainer open={budgets.some(b => b.is_frozen || b.zone === 'red')} lift={lift} />
    </>
  )
}

function DeployVerdict({
  budgets,
  warming,
  slos,
  queue,
  lift,
  reaskHours,
  staleSince,
  children,
}: {
  budgets: ErrorBudgetServiceStatus[]
  warming: string[]
  slos: SloInfo[]
  queue: ReturnType<typeof useDecisionQueue>['items']
  lift: string
  reaskHours: number
  staleSince: string | null
  children?: ReactNode
}) {
  if (budgets.length === 0 && warming.length > 0) {
    const until = slos
      .map(s => s.budget_warming_up_until)
      .filter((t): t is string => !!t)
      .sort()[0]
    return (
      <Verdict
        question="Can I deploy?"
        tone="warming"
        headline="Budgets warming up"
        facts={[until ? `advice and warnings start ${formatWhen(until)}` : 'advice and warnings start after 24 hours of data']}
        detail="No deploy advice yet: a few hours of data swing too much to judge, so until then the agent shows budgets but won't warn or advise a freeze."
        staleSince={staleSince}
      >
        {children}
      </Verdict>
    )
  }
  if (budgets.length === 0) {
    return (
      <Verdict
        question="Can I deploy?"
        tone="info"
        headline="No budgets to judge yet"
        detail="The agent gives deploy advice from error budgets, and starts one for every SLO you accept."
        staleSince={staleSince}
      >
        {children}
      </Verdict>
    )
  }

  // Warming services aren't in service_budgets: they get no advice yet (#199)
  const worst = budgets[0]!
  const zone = zoneOf(worst)
  const others = budgets.slice(1)
  const allSafe = budgets.every(b => zoneOf(b) === 'green')
  const slo = tightest(slos, worst.service)
  const headline = allSafe && budgets.length > 1 ? `Safe to deploy all ${budgets.length} services` : ADVICE[zone].say(worst.service)
  // The same number as the service's budget cell: its tightest SLO's, formatted the same way
  const left = slo ? formatBudgetLeft(slo.budget_remaining) : formatBudgetLeft(worst.min_budget_remaining / 100)
  const facts = [`${left} of budget left`, runsOut(slo)].filter((f): f is string => !!f)
  if (others.length && !allSafe) {
    const safe = others.filter(b => zoneOf(b) === 'green').length
    facts.push(safe === others.length ? `${safe} other service${safe === 1 ? '' : 's'} safe` : `${others.length} other service${others.length === 1 ? '' : 's'} listed below`)
  }
  if (warming.length) facts.push(`${warming.length} warming up, no advice yet`)
  const burn = slo?.burn_rate
  const detail =
    burn != null && slo?.slo_type === 'availability'
      ? `Burn is ${formatBurn(burn)} over the last hour on ${sloLabel(slo)}, its tightest SLO.`
      : undefined

  return (
    <Verdict question="Can I deploy?" tone={ADVICE[zone].tone} headline={headline} facts={facts} detail={detail} staleSince={staleSince}>
      <FreezeActions budget={worst} ask={freezeAsks(queue, worst.service)} lift={lift} reaskHours={reaskHours} />
      {children}
    </Verdict>
  )
}

/**
 * The freeze, honestly (B12): advice the agent asks you to record; it doesn't block a
 * pipeline. Only the agent's own freeze request shows here. Anything else it asks, such
 * as an override, is in Decisions with its own words.
 */
function FreezeActions({
  budget,
  ask,
  lift: liftAt,
  reaskHours,
}: {
  budget: ErrorBudgetServiceStatus
  ask?: ApprovalItem
  lift: string
  reaskHours: number
}) {
  const actions = useDecisionActions()
  const qc = useQueryClient()
  const lift = useMutation({
    mutationFn: () => api.unfreezeService(budget.service),
    onSuccess: () => {
      toastDone(`Freeze lifted on ${budget.service}`)
      void qc.invalidateQueries({ queryKey: ['agent-insights'] })
    },
    onError: (err: Error) => toastFailed(`Couldn't lift the freeze on ${budget.service}`, err.message),
  })

  if (ask) {
    return (
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="primary" write onClick={() => actions.approve(ask)}>
          Record freeze
        </Button>
        <Button variant="ghost" write onClick={() => actions.reject(ask)}>
          Not now
        </Button>
        <span className="text-xs text-text-3">
          The agent asked {formatWhen(ask.approval.created_at)}. A freeze is advice; it doesn&apos;t block your pipeline. After Not
          now, it asks again in {formatHours(reaskHours)} if the budget is still low.
        </span>
      </div>
    )
  }
  if (budget.is_frozen) {
    return (
      <div className="flex flex-wrap items-center gap-2">
        <Button write onClick={() => lift.mutate()} disabled={lift.isPending}>
          Lift freeze
        </Button>
        <span className="text-xs text-text-3">It lifts by itself once the budget is back above {liftAt}.</span>
      </div>
    )
  }
  return null
}

function FreezeExplainer({ open, lift }: { open: boolean; lift: string }) {
  return (
    <details open={open} className="rounded-token border border-line bg-surface px-4 py-3 text-[13px] text-text-2">
      <summary className="cursor-pointer text-text">
        <b className="font-semibold">What a freeze does</b> <span className="text-text-3">· advice, not a lock</span>
      </summary>
      <ul className="m-0 mt-2 grid list-disc gap-1 pl-5">
        <li>A freeze is advice. AgentTel isn&apos;t connected to your CI/CD, so it can&apos;t stop a deploy.</li>
        <li>
          The agent asks you before it records one. A pipeline step can read it from{' '}
          <code className="break-all font-mono text-xs">GET /api/agents/error-budget-agent/freeze-status</code>.
        </li>
        <li>It lifts by itself once the budget is back above {lift}. You can lift it sooner.</li>
        <li>
          Record each deploy so the agent can tie burn to a release:{' '}
          <code className="break-all font-mono text-xs">POST /api/deployments</code> with{' '}
          <code className="break-all font-mono text-xs">{'{"service": "checkout", "version": "1.42.0"}'}</code>.
        </li>
      </ul>
    </details>
  )
}
