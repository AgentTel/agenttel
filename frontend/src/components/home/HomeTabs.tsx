import { useEffect, useState } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { isDecision, type SloInfo, type TelemetryVerification } from '../../api/client'
import { useRecentActions } from '../../hooks/useAudit'
import { DecisionQueue, useDecisionQueue } from '../decisions'
import { formatNames, formatRate, formatWhen } from '../../lib/format'
import { Button, BudgetCell, EmptyState, STATUS_RANK, Tabs, buttonClassName, type TabItem } from '../../ui'
import { warmingHours } from './ErrorBudgetAgentCard'
import { noDataText } from '../slo/sloText'

/** SLOs Observe lists before "All SLOs". */
const OBSERVE_ROWS = 8
/** Changelog entries Action shows. */
const ACTION_ROWS = 20

/**
 * Home once set up: Decide (the one decision
 * queue), Observe (what's arriving and every SLO, worst first) and Action (a
 * changelog of what agents and people did). The tab is kept in ?tab=.
 */
export function HomeTabs({ v, slos }: { v: TelemetryVerification | undefined; slos: SloInfo[] }) {
  // The same count as the sidebar's Decisions item (useDecisionCount)
  const queue = useDecisionQueue()
  const waiting = queue.count
  const [params] = useSearchParams()
  // Opens on Decide when something waits, or when part of the queue failed (it says so there),
  // else Observe. Settled once the queue answers, so deciding the last card doesn't
  // move you off the tab. A ?tab= always wins.
  const [opensOn, setOpensOn] = useState<'decide' | 'observe' | null>(null)
  useEffect(() => {
    if (opensOn === null && !queue.isLoading) setOpensOn(queue.failed.length > 0 || waiting > 0 ? 'decide' : 'observe')
  }, [opensOn, queue.isLoading, queue.failed.length, waiting])

  // Until then no tabs to click: a click on a default that's about to change would be lost
  if (!opensOn && !params.get('tab')) {
    return <div aria-busy="true" aria-label="Loading" className="h-48 animate-pulse rounded-token border border-line bg-surface" />
  }

  const tabs: TabItem[] = [
    { id: 'decide', label: 'Decide', count: waiting || undefined },
    { id: 'observe', label: 'Observe' },
    { id: 'action', label: 'Action' },
  ]
  return (
    <Tabs tabs={tabs} label="Home" defaultTab={opensOn ?? 'decide'}>
      {active =>
        active === 'decide' ? <DecisionQueue /> : active === 'action' ? <ActionPanel /> : <ObservePanel v={v} slos={slos} />
      }
    </Tabs>
  )
}

function ObservePanel({ v, slos }: { v: TelemetryVerification | undefined; slos: SloInfo[] }) {
  const sending = v?.services_sending ?? []
  const worstFirst = [...slos].sort(
    (a, b) => STATUS_RANK[b.budget_status ?? 'no_data'] - STATUS_RANK[a.budget_status ?? 'no_data'],
  )
  return (
    <div className="space-y-3">
      {v && (
        <p className="text-[13px] text-text-2">
          {sending.length ? (
            <>
              Receiving data from {formatNames(sending, { max: 4 })}
              {v.spans_per_second != null && <> · spans: {formatRate(v.spans_per_second)} over the last 5 minutes</>}.
            </>
          ) : v.last_span_at ? (
            `No data in the last 5 minutes. Last span ${formatWhen(v.last_span_at)}.`
          ) : (
            'No data yet.'
          )}
        </p>
      )}
      {slos.length === 0 ? (
        <EmptyState
          title="No SLOs yet"
          action={
            <Link to="/decisions" className={buttonClassName()}>
              Open Decisions
            </Link>
          }
        >
          Accept a proposal in Decisions to start one. Each SLO&apos;s status and budget show here.
        </EmptyState>
      ) : (
        <section aria-labelledby="observe-slos">
          <h2 id="observe-slos" className="mb-1 text-[13px] font-semibold text-text">
            SLOs, worst first
          </h2>
          <ul>
            {worstFirst.slice(0, OBSERVE_ROWS).map(slo => (
              <li key={slo.id} className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 border-b border-line py-2 text-[13px] last:border-b-0">
                <div className="min-w-0">
                  <Link to={`/slos/${slo.id}`} className="block truncate text-[13px] font-medium text-text hover:underline">
                    {slo.service_name} · {slo.operation_name ?? 'all operations'}
                  </Link>
                  <span className="text-[12.5px] text-text-3">{slo.statement}</span>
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
          <Link to="/slos" className="mt-2 inline-block text-[13px] text-accent-text hover:underline">
            {slos.length > OBSERVE_ROWS ? `All ${slos.length} SLOs` : 'Open SLOs'}
          </Link>
        </section>
      )}
    </div>
  )
}

/** A changelog, not a heartbeat: routine reports stay out (the audit API hides them). */
function ActionPanel() {
  const recent = useRecentActions(ACTION_ROWS)
  if (recent.isPending) return <p className="py-4 text-[13px] text-text-3" aria-busy="true">Loading what happened…</p>
  if (recent.isError) {
    return (
      <div className="flex flex-wrap items-center gap-3 py-4 text-[13px] text-text-2">
        <span>Couldn&apos;t load what happened.</span>
        <Button size="sm" onClick={() => void recent.refetch()}>
          Try again
        </Button>
      </div>
    )
  }
  const entries = recent.data.data
  if (!entries.length) {
    return (
      <EmptyState title="Nothing has happened yet">
        What the agents do, and what people decide, shows up here as it happens.
      </EmptyState>
    )
  }
  return (
    <ol aria-label="Recent actions">
      {entries.map(e => {
        // A person's decision says it all in its label: its description and outcome only say it again
        const decision = isDecision(e)
        return (
          <li key={e.id} className="grid grid-cols-[minmax(0,1fr)] gap-0.5 border-b border-line py-2 text-[13px] last:border-b-0 sm:grid-cols-[124px_minmax(0,1fr)] sm:gap-3">
            <time dateTime={e.timestamp} className="tabular-nums text-text-3">
              {formatWhen(e.timestamp)}
            </time>
            <div className="min-w-0">
              <p className="text-text">
                <b className="font-medium">{e.actor_label ?? e.agent_id}</b>
                {': '}
                {e.action_label ?? e.action_type}
                {e.service && <span className="text-text-3"> · {e.service}</span>}
              </p>
              {!decision && e.description && <p className="line-clamp-2 text-[12.5px] text-text-2">{e.description}</p>}
              {!decision && e.outcome_detail && <p className="text-[12.5px] text-text-3">{e.outcome_detail}</p>}
            </div>
          </li>
        )
      })}
    </ol>
  )
}
