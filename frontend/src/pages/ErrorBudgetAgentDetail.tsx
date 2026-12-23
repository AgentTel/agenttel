import { Fragment, type ReactNode } from 'react'
import { Link, useParams } from 'react-router-dom'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { api, type ActiveFreeze, type AgentInfo, type ErrorBudgetServiceStatus, type SloInfo, type WarmingUpHold } from '../api/client'
import { useErrorBudgetAgentInsights } from '../hooks/useAgentInsights'
import { useServices } from '../hooks/useServices'
import { useSlos } from '../hooks/useSlos'
import { formatBurn, formatHours, formatWhen } from '../lib/format'
import { AgentPage } from '../components/agent-page/AgentPage'
import { BudgetRow, sloLabel } from '../components/agent-page/BudgetRow'
import { NextStep, Verdict } from '../components/agent-page/Verdict'
import { deployAnswer, servicesWorstFirst, tightest, warmingWithoutAdvice, worstFirst } from '../components/agent-page/deployAdvice'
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
  const scope = useScope()
  return (
    <AgentPage
      agentId={agentId}
      description="Says whether it's safe to deploy each service, from its error budget."
      scope={scope}
      asksAbout="The agent asks here before it records a freeze. It warns, and lifts freezes, without asking."
      stopNote="It stops checking budgets, and won't warn or advise a freeze until you start it. A recorded freeze stays until someone lifts it."
      howItDecides={howItDecides}
      overview={({ agent, staleSince }) => <Overview agent={agent} staleSince={staleSince} />}
    />
  )
}

/** "watching 2 SLOs on 1 service", or null with none: a value, not an element, so the status line can leave it out. */
function useScope(): ReactNode {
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
      detail: `From each service’s tightest budget: safe over ${t.green} left, with care down to ${t.yellow}, fixes only down to ${t.orange}.`,
    },
    {
      term: 'Freezes',
      detail: `Under ${t.orange} for ${t.sustained} checks in a row it asks you to record a freeze. It warns, and lifts a freeze once the budget is back above ${t.lift}, by itself.`,
    },
    {
      term: 'Warming up',
      detail: 'Under 24 hours of data. The agent shows budgets but sets no zone and sends no warnings yet. It still says to hold deploys while a critical burn alert fires or the budget is spent.',
    },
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

  const budgets = worstFirst(insights.data.service_budgets)
  const warming = insights.data.warming_up_services ?? []
  const holds = insights.data.warming_up_holds ?? []
  const allSlos = slos.data
  // The SLO whose budget holds each held service, listed with it, its service's row or not
  const heldSlos = holds.flatMap(h => allSlos.filter(s => s.id === h.slo_id))
  const noBudget = (services.data ?? []).filter(s => s.status === 'no_slo')
  const waitingProposals = noBudget.reduce((n, s) => n + (s.pending_proposals ?? 0), 0)
  const frozen = Object.values(insights.data.freeze_history).flat()
  const freezes = insights.data.active_freezes ?? []
  // Nothing in the budgets above to lift these from
  const frozenWithoutBudget = freezes.filter(f => !f.has_budget)
  // Too few bad requests to set a zone: no service row above, but still a budget to show
  const lowTraffic = allSlos.filter(s => s.budget_low_traffic && !budgets.some(b => b.service === s.service_name))
  const noDataSlos = allSlos.filter(s => s.budget_status === 'no_data')

  return (
    <>
      <DeployVerdict budgets={budgets} warming={warming} holds={holds} slos={allSlos} freezes={freezes} queue={queue.items} lift={lift} reaskHours={reaskHours} staleSince={staleSince}>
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
        {budgets.length + warming.length + frozenWithoutBudget.length + lowTraffic.length + noDataSlos.length === 0 ? (
          <p className="m-0 px-4 py-3 text-[13px] text-text-2">No service has a budget yet. The agent starts one for every SLO you accept.</p>
        ) : (
          <ul aria-label="Service budgets" className="m-0 mt-2 list-none p-0">
            {/* Worst first, as the answer weighs them: a held service as red, its row and then the budget that holds it */}
            {servicesWorstFirst(budgets, holds).map(service => {
              const b = budgets.find(r => r.service === service)
              const slo = b && tightest(allSlos, service)
              const holding = heldSlos.find(s => s.service_name === service)
              return (
                <Fragment key={service}>
                  {b && slo && (
                    <BudgetRow
                      slo={slo}
                      name={
                        <span className="inline-flex flex-wrap items-center gap-1.5">
                          {b.service}
                          {b.is_frozen && <Tag>Frozen</Tag>}
                        </span>
                      }
                      sub={`${b.slo_count} SLO${b.slo_count === 1 ? '' : 's'} · budget from ${slo.operation_name ?? slo.service_name}, ${slo.statement}`}
                    />
                  )}
                  {holding && <BudgetRow slo={holding} name={sloLabel(holding)} sub={holding.statement} />}
                </Fragment>
              )
            })}
            {allSlos
              .filter(s => !heldSlos.includes(s))
              .filter(s => warming.includes(s.service_name) && (s.budget_status === 'warming_up' || s.budget_warming_up))
              .map(s => (
                <BudgetRow key={s.id} slo={s} name={sloLabel(s)} sub={s.statement} />
              ))}
            {lowTraffic.map(s => (
              <BudgetRow key={s.id} slo={s} name={sloLabel(s)} sub={s.statement} />
            ))}
            {noDataSlos.map(s => (
              <BudgetRow key={s.id} slo={s} muted name={sloLabel(s)} sub={s.statement} />
            ))}
            {frozenWithoutBudget.map(f => (
              <FrozenWithoutBudget key={f.service} freeze={f} />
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
      </Card>

      {frozen.length === 0 && freezes.length === 0 && <p className="m-0 text-[13px] text-text-3">No freezes recorded.</p>}
      <FreezeExplainer
        open={freezes.length > 0 || budgets.some(b => b.is_frozen || b.zone === 'red')}
        lift={lift}
        held={freezes.some(f => !f.lifts_by_itself && !f.asks_before_lifting)}
        asks={freezes.some(f => f.asks_before_lifting)}
      />
    </>
  )
}

function DeployVerdict({
  budgets,
  warming,
  holds,
  slos,
  freezes,
  queue,
  lift,
  reaskHours,
  staleSince,
  children,
}: {
  budgets: ErrorBudgetServiceStatus[]
  warming: string[]
  /** Services a budget still warming up holds deploys to: their answer, so no "Budgets warming up" while there are any. */
  holds: WarmingUpHold[]
  slos: SloInfo[]
  freezes: ActiveFreeze[]
  queue: ReturnType<typeof useDecisionQueue>['items']
  lift: string
  reaskHours: number
  staleSince: string | null
  children?: ReactNode
}) {
  if (budgets.length === 0 && warming.length > 0 && holds.length === 0) {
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
  const answer = deployAnswer(budgets, slos, undefined, holds)
  if (!answer) {
    return (
      <Verdict
        question="Can I deploy?"
        tone="info"
        headline="No budgets to judge yet"
        detail={
          slos.length
            ? 'No budget can set a zone yet: too few slow or failed requests, or under 24 h of history.'
            : 'The agent gives deploy advice from error budgets, and starts one for every SLO you accept.'
        }
        staleSince={staleSince}
      >
        {children}
      </Verdict>
    )
  }

  // Warming services aren't in service_budgets: they get no advice yet, unless a budget holds them.
  // The others are every service judged or held but the one in the headline, each once; a held one is never safe.
  const { worst, slo, allSafe, headline, tone, others } = answer
  const facts = [...answer.facts]
  if (others.length && !allSafe) {
    const safe = others.filter(zone => zone === 'green').length
    facts.push(safe === others.length ? `${safe} other service${safe === 1 ? '' : 's'} safe` : `${others.length} other service${others.length === 1 ? '' : 's'} listed below`)
  }
  const unadvised = warmingWithoutAdvice(warming, holds)
  if (unadvised) facts.push(`${unadvised} warming up, no advice yet`)
  const burn = slo?.burn_rate
  const detail =
    burn != null && slo && answer.sloIsTightest
      ? `Burn is ${formatBurn(burn)} over the last hour on ${sloLabel(slo)}, its tightest SLO.`
      : undefined

  return (
    <Verdict question="Can I deploy?" tone={tone} headline={headline} facts={facts} detail={detail} staleSince={staleSince}>
      <FreezeActions
        budget={worst}
        ask={freezeAsks(queue, worst.service)}
        asksBeforeLifting={freezes.some(f => f.service === worst.service && f.asks_before_lifting)}
        lift={lift}
        reaskHours={reaskHours}
      />
      {children}
    </Verdict>
  )
}

/**
 * The freeze, honestly: advice the agent asks you to record; it doesn't block a
 * pipeline. Only the agent's own freeze request shows here. Anything else it asks, such
 * as an override, is in Decisions with its own words.
 */
/** Lifting a freeze: a person's call, wherever the page offers it. */
function useLiftFreeze(service: string) {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: () => api.unfreezeService(service),
    onSuccess: () => {
      toastDone(`Freeze lifted on ${service}`)
      void qc.invalidateQueries({ queryKey: ['agent-insights'] })
      void qc.invalidateQueries({ queryKey: ['slos'] })
    },
    onError: (err: Error) => toastFailed(`Couldn't lift the freeze on ${service}`, err.message),
  })
}

const HELD = 'This one stays until someone lifts it.'
/** A freeze the agent would lift but for a change in what its SLOs count: it asks a person first. */
const ASKS = 'The agent asks in Decisions before lifting this one: what its SLOs count has changed since it froze.'

/** A frozen service with no budget left, its last SLO removed: this row is the only place to lift it. */
function FrozenWithoutBudget({ freeze }: { freeze: ActiveFreeze }) {
  const lift = useLiftFreeze(freeze.service)
  return (
    <li className="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 border-b border-line px-4 py-3 last:border-b-0">
      <div className="min-w-0">
        <div className="inline-flex flex-wrap items-center gap-1.5 break-words text-[13px] font-semibold text-text">
          {freeze.service}
          <Tag>Frozen</Tag>
        </div>
        <div className="text-xs text-text-3">
          No budget{freeze.started_at ? ` · freeze recorded ${formatWhen(freeze.started_at)}` : ''}
          {freeze.started_by ? ` by ${freeze.started_by}` : ''}. {freeze.lifts_by_itself ? '' : HELD}
        </div>
      </div>
      <Button write onClick={() => lift.mutate()} disabled={lift.isPending}>
        Lift freeze
      </Button>
    </li>
  )
}

function FreezeActions({
  budget,
  ask,
  asksBeforeLifting,
  lift: liftAt,
  reaskHours,
}: {
  budget: ErrorBudgetServiceStatus
  ask?: ApprovalItem
  asksBeforeLifting: boolean
  lift: string
  reaskHours: number
}) {
  const actions = useDecisionActions()
  const lift = useLiftFreeze(budget.service)

  if (ask) {
    return (
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="primary" write={ask.approval.approver_role} onClick={() => actions.approve(ask)}>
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
        <span className="text-xs text-text-3">
          {asksBeforeLifting
            ? ASKS
            : budget.freeze_lifts_by_itself === false
              ? HELD
              : `It lifts by itself once the budget is back above ${liftAt}.`}
        </span>
      </div>
    )
  }
  return null
}

/**
 * `held`: a freeze only a person lifts. `asks`: one the agent asks about before lifting, as what its SLOs
 * count has changed since it froze. Either way the conditions on lifting by itself are said.
 */
function FreezeExplainer({ open, lift, held, asks }: { open: boolean; lift: string; held: boolean; asks: boolean }) {
  const conditions = held || asks ? ", if this agent recorded it and none of the service's SLOs was removed" : ''
  const asking = asks ? ' If what those SLOs count has changed since it froze, the agent asks in Decisions before lifting it.' : ''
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
        <li>{`It lifts by itself once the budget is back above ${lift}${conditions}.${asking} You can lift it sooner.`}</li>
        <li>
          Record each deploy so the agent can tie burn to a release:{' '}
          <code className="break-all font-mono text-xs">POST /api/deployments</code> with{' '}
          <code className="break-all font-mono text-xs">{'{"service": "checkout", "version": "1.42.0"}'}</code>.
        </li>
      </ul>
    </details>
  )
}
