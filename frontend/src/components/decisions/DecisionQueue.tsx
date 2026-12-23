import { useMemo, useRef, useState, type ReactNode } from 'react'
import type { SloProposalRisk } from '../../api/client'
import { useAgents } from '../../hooks/useAgents'
import { formatRelativeTime, formatWhen } from '../../lib/format'
import { Banner } from '@/ui/Banner'
import { Button } from '@/ui/Button'
import { EmptyState } from '@/ui/EmptyState'
import { FilterChips } from '@/ui/FilterChips'
import { AcceptDialog } from './AcceptDialog'
import { ApprovalDecision } from './ApprovalDecision'
import { ProposalDecision } from './ProposalDecision'
import { approvalService, decisionCount, useDecisionQueue, type DecisionFilter, type DecisionItem, type ProposalItem } from './useDecisionQueue'

type RiskFilter = 'all' | SloProposalRisk

export interface DecisionQueueProps extends DecisionFilter {
  /** Service and risk filters, and "Accept N…" over what's in view (the Decisions page). */
  tools?: boolean
  /** What to show when nothing waits; a short line by default, the agents' state on the full page. */
  empty?: ReactNode
  /** The cards' heading level: h2 by default, right under a page's h1; h3 under a section's own h2. */
  as?: 'h2' | 'h3'
}

/**
 * The one queue of what the agents need from a person: SLO proposals, one card
 * per operation, and agents' requests to act. Home's Decide tab, the Decisions page,
 * an agent's Decisions tab and a service page all show it, filtered by `agentId` or
 * `service`. A decided card leaves at once, with Undo.
 */
export function DecisionQueue({ service, agentId, tools = false, empty, as = 'h2' }: DecisionQueueProps) {
  const queue = useDecisionQueue({ service, agentId })
  const [svc, setSvc] = useState('all')
  const [risk, setRisk] = useState<RiskFilter>('all')
  const [bulk, setBulk] = useState(false)
  const root = useRef<HTMLDivElement>(null)
  const list = useRef<HTMLUListElement>(null)

  // A decided card leaves; focus moves to the next card (or the one before), and to the
  // queue itself after the last. The card, not its button: a held Enter stops there.
  const focusAfter = (key: string) => {
    const cards = [...(list.current?.children ?? [])] as HTMLElement[]
    const at = cards.findIndex(li => li.dataset.key === key)
    const next = cards[at + 1] ?? cards[at - 1]
    requestAnimationFrame(() => (next?.isConnected ? next : root.current)?.focus())
  }
  // Undo put it back: focus goes to it
  const focusOn = (key: string) =>
    list.current?.querySelector<HTMLElement>(`:scope > li[data-key="${CSS.escape(key)}"]`)?.focus()

  const services = useMemo(() => [...new Set(queue.items.map(itemService).filter((s): s is string => !!s))].sort(), [queue.items])
  // A service filter outlives its last card: fall back to all
  const svcFilter = services.includes(svc) ? svc : 'all'
  const inView = queue.items.filter(
    item =>
      (svcFilter === 'all' || itemService(item) === svcFilter) &&
      (risk === 'all' || (item.kind === 'proposals' && item.risk === risk)),
  )
  const proposalsInView = inView.filter((i): i is ProposalItem => i.kind === 'proposals')
  const inViewCount = inView.reduce((n, i) => n + decisionCount(i), 0)
  const bulkCount = proposalsInView.reduce((n, i) => n + i.proposals.length, 0)
  const allProposals = queue.items.reduce((n, i) => n + (i.kind === 'proposals' ? i.proposals.length : 0), 0)
  // Risk words arrive with the agent's first re-check; until then there's nothing to filter by
  const hasRisk = queue.items.some(i => i.kind === 'proposals' && i.risk)
  const filtered = [svcFilter !== 'all' && svcFilter, risk !== 'all' && `${risk} only`].filter(Boolean).join(', ')
  const retry = <Button size="sm" onClick={() => void queue.refetch()}>Try again</Button>

  let body: ReactNode
  if (queue.isLoading) body = <QueueSkeleton />
  else if (queue.isError) {
    body = (
      <Banner tone="warn" title="Couldn't load the decisions." action={retry}>
        Nothing was decided. The agents keep waiting until you can see their proposals.
      </Banner>
    )
  } else {
    body = (
      <>
        {queue.failed.length > 0 && (
          <Banner tone="warn" title={`Couldn't load ${queue.failed.join(' or ')}.`} action={retry}>
            The rest of the queue is below.
          </Banner>
        )}
        {queue.staleSince && (
          <Banner title="Couldn't refresh the queue." action={retry}>
            This is the queue as of {formatWhen(queue.staleSince)}.
          </Banner>
        )}
        {queue.items.length === 0 ? (
          (empty ?? <p className="m-0 text-[13px] text-text-2">Nothing waiting for you.</p>)
        ) : (
          <>
            {tools && (
              <div className="grid gap-2">
                <div className="flex flex-wrap items-center gap-x-2.5 gap-y-2">
                  {services.length > 1 && (
                    <FilterChips
                      label="Service"
                      value={svcFilter}
                      onChange={setSvc}
                      options={[{ value: 'all', label: 'All services' }, ...services.map(s => ({ value: s, label: s }))]}
                    />
                  )}
                  {hasRisk && (
                    <FilterChips<RiskFilter>
                      label="Risk"
                      value={risk}
                      onChange={setRisk}
                      options={[
                        // In the order a card's word ranks (RISK_RANK in useDecisionQueue.ts)
                        { value: 'all', label: 'Any risk' },
                        { value: 'risky', label: 'Risky' },
                        { value: 'tight', label: 'Tight' },
                        { value: 'provisional', label: 'Provisional' },
                        { value: 'roomy', label: 'Roomy' },
                      ]}
                    />
                  )}
                  {bulkCount > 0 && (
                    <Button write className="ml-auto" onClick={() => setBulk(true)}>
                      Accept {bulkCount}…
                    </Button>
                  )}
                </div>
                <p className="m-0 text-xs text-text-3">{caption(inView, inViewCount)}</p>
              </div>
            )}
            {inView.length === 0 ? (
              <p className="m-0 text-[13px] text-text-2">Nothing matches these filters.</p>
            ) : (
              <ul ref={list} aria-label="Waiting decisions" className="m-0 grid list-none gap-3 p-0">
                {inView.map(item => (
                  <li
                    key={item.key}
                    data-key={item.key}
                    tabIndex={-1}
                    className="rounded-token focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                  >
                    {item.kind === 'proposals' ? (
                      <ProposalDecision item={item} as={as} onDecided={() => focusAfter(item.key)} onRestored={() => focusOn(item.key)} />
                    ) : (
                      <ApprovalDecision item={item} as={as} onDecided={() => focusAfter(item.key)} onRestored={() => focusOn(item.key)} />
                    )}
                  </li>
                ))}
              </ul>
            )}
            {bulk && (
              <AcceptDialog
                open
                onOpenChange={setBulk}
                items={proposalsInView}
                filtered={filtered || undefined}
                leftOut={allProposals - bulkCount}
              />
            )}
          </>
        )}
      </>
    )
  }

  return (
    // Focus lands here once the last card is decided
    <div ref={root} tabIndex={-1} role="group" aria-label="Decision queue" className="grid gap-3 outline-none">
      {body}
    </div>
  )
}

function itemService(item: DecisionItem): string | null {
  return item.kind === 'proposals' ? item.service : approvalService(item.approval)
}

/** "16 proposals on 8 operations, and 1 request from an agent." */
function caption(items: DecisionItem[], count: number) {
  const ops = items.filter(i => i.kind === 'proposals')
  const proposals = count - (items.length - ops.length)
  const asks = items.length - ops.length
  const parts = []
  if (proposals) parts.push(`${proposals} proposal${proposals === 1 ? '' : 's'} on ${ops.length} operation${ops.length === 1 ? '' : 's'}`)
  if (asks) parts.push(`${asks} request${asks === 1 ? '' : 's'} from agents`)
  return `${parts.join(' and ')}.${proposals ? ' Accept on a card creates its SLOs at once, with Undo.' : ''}`
}

function QueueSkeleton() {
  return (
    <div role="status" aria-label="Loading decisions" className="grid gap-3">
      {[0, 1, 2].map(i => (
        <div key={i} className="h-[148px] animate-pulse rounded-token border border-line bg-surface-2" />
      ))}
    </div>
  )
}

/**
 * Nothing waits: say so calmly, and what each agent is doing, from the
 * agents' own last run.
 */
export function QueueEmpty({ lastDecision }: { lastDecision?: ReactNode }) {
  const agents = useAgents()
  return (
    <EmptyState title="Nothing needs you right now">
      <p className="m-0">The agents ask here when a decision needs a person.</p>
      {(agents.data ?? []).length > 0 && (
        <ul className="mx-auto mt-3 grid max-w-md list-none gap-1.5 p-0 text-left">
          {(agents.data ?? []).map(a => (
            <li key={a.id} className="rounded-lg border border-line bg-surface px-3 py-2 text-[13px] text-text-2">
              <b className="font-medium text-text">{a.name}</b> · {a.status === 'running' ? 'running' : a.status}
              {a.last_run && <> · checked {formatRelativeTime(a.last_run)}</>}
            </li>
          ))}
        </ul>
      )}
      {lastDecision && <p className="m-0 mt-3 text-xs text-text-3">{lastDecision}</p>}
    </EmptyState>
  )
}
