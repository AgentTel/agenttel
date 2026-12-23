import { Suspense, type ReactNode } from 'react'
import { extensions } from '@extensions'
import type { AgentInfo } from '../../api/client'
import { useAgents } from '../../hooks/useAgents'
import { formatWhen } from '../../lib/format'
import { cn } from '@/lib/utils'
import { Banner } from '@/ui/Banner'
import { Button } from '@/ui/Button'
import { EmptyState } from '@/ui/EmptyState'
import { PageHeading } from '@/ui/PageHeading'
import { Tabs, type TabItem } from '@/ui/Tabs'
import { DecisionQueue } from '../decisions/DecisionQueue'
import { useDecisionCount } from '../decisions/useDecisionQueue'
import { AgentActivity } from './AgentActivity'
import { AgentSettings, type HowItDecides } from './AgentSettings'

export interface AgentOverviewContext {
  agent: AgentInfo
  /** Set while the agent is stopped: its answer is the last one it gave. */
  staleSince: string | null
}

export interface AgentPageProps {
  agentId: string
  /** What the agent is for, in one line; the API's description by default. */
  description?: string
  /**
   * "watching 2 SLOs on 1 service": what it looks after, for the status line. Null or left out
   * when there's nothing to say: an element that renders nothing would still get its separator.
   */
  scope?: ReactNode
  /** The verdict and its evidence. */
  overview: (ctx: AgentOverviewContext) => ReactNode
  /** What it asks about, for the empty Decisions tab: "The agent asks here before it records a freeze." */
  asksAbout?: string
  /** The agent's own rules for Settings, after how often it checks and whether it asks first. */
  howItDecides?: HowItDecides[] | ((agent: AgentInfo) => HowItDecides[])
  /** What stopping it does, said before it's stopped. */
  stopNote?: string
}

/**
 * One page per agent: the answer first, one status line, and four tabs:
 * Overview, Decisions (its slice of the one queue), Activity (what changed) and
 * Settings. Tabs another build registers (`agentDetailTabs`) go before Settings.
 */
export function AgentPage({ agentId, description, scope, overview, asksAbout, howItDecides, stopNote }: AgentPageProps) {
  const agents = useAgents()
  const agent = agents.data?.find(a => a.id === agentId)
  const waiting = useDecisionCount({ agentId })

  if (agents.isLoading) return <AgentPageSkeleton />
  if (!agent) {
    return (
      <Banner tone="warn" title="Couldn't load this agent." action={<Button size="sm" onClick={() => void agents.refetch()}>Try again</Button>}>
        {agents.error instanceof Error ? agents.error.message : null}
      </Banner>
    )
  }

  const stopped = agent.status === 'stopped'
  const staleSince = stopped ? `Stopped. This is the answer from its last check${agent.last_run ? `, ${formatWhen(agent.last_run)}` : ''}.` : null

  const tabs: TabItem[] = [
    { id: 'overview', label: 'Overview' },
    { id: 'decisions', label: 'Decisions', count: waiting || undefined },
    { id: 'activity', label: 'Activity' },
    ...extensions.agentDetailTabs.map(t => ({ id: t.id, label: t.label })),
    { id: 'settings', label: 'Settings' },
  ]

  return (
    // The column may be narrower than what's in it: on a phone the tabs then scroll in their own row, not the page
    <div className="mx-auto grid w-full max-w-[960px] grid-cols-[minmax(0,1fr)] gap-4">
      <header className="flex items-start gap-3">
        <span
          aria-hidden="true"
          className="grid h-10 w-10 flex-none place-items-center rounded-xl bg-accent-soft text-xs font-bold text-accent-text"
        >
          {abbr(agent)}
        </span>
        <div className="min-w-0">
          <PageHeading text={agent.name} className="text-xl font-semibold text-text" />
          <p className="mt-0.5 text-[13px] text-text-2">{description ?? agent.description}</p>
        </div>
      </header>

      <StatusLine agent={agent} scope={scope} />

      <Tabs label={`${agent.name} sections`} tabs={tabs}>
        {tab => {
          if (tab === 'overview') return <div className="grid gap-4">{overview({ agent, staleSince })}</div>
          if (tab === 'decisions') {
            return (
              <DecisionQueue
                agentId={agentId}
                empty={
                  <EmptyState title="Nothing waiting for you">
                    {asksAbout ?? 'The agent asks here when a decision needs a person.'}
                  </EmptyState>
                }
              />
            )
          }
          if (tab === 'activity') return <AgentActivity agentId={agentId} />
          if (tab === 'settings') {
            const rules = typeof howItDecides === 'function' ? howItDecides(agent) : howItDecides
            return <AgentSettings agent={agent} howItDecides={rules} stopNote={stopNote} />
          }
          const Extra = extensions.agentDetailTabs.find(t => t.id === tab)?.Component
          return Extra ? (
            <Suspense fallback={null}>
              <Extra agentId={agentId} />
            </Suspense>
          ) : null
        }}
      </Tabs>
    </div>
  )
}

function abbr(agent: AgentInfo) {
  const meta = extensions.agentMeta.find(m => m.id === agent.id)
  if (meta) return meta.abbr
  return agent.name
    .split(/\s+/)
    .filter(w => w && w.toLowerCase() !== 'agent')
    .map(w => w[0]!.toUpperCase())
    .join('')
    .slice(0, 3)
}

/** "Running · last check 12 s ago · 15:40 · watching 2 SLOs on 1 service": the last real check, not a timer. */
function StatusLine({ agent, scope }: { agent: AgentInfo; scope?: ReactNode }) {
  const running = agent.status === 'running'
  const parts: ReactNode[] = [
    running ? 'Running' : agent.status === 'stopped' ? 'Stopped' : agent.status.charAt(0).toUpperCase() + agent.status.slice(1),
  ]
  if (agent.last_run) parts.push(`last check ${formatWhen(agent.last_run)}`)
  if (running && scope) parts.push(scope)
  if (!running) parts.push(agent.status === 'stopped' ? 'not checking anything' : 'not checking right now')
  return (
    <p className="m-0 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[13px] text-text-2">
      <span
        aria-hidden="true"
        className={cn('h-2 w-2 flex-none rounded-full', running ? 'bg-accent' : 'border-[1.5px] border-text-3')}
      />
      {parts.map((p, i) => (
        <span key={i} className="inline-flex items-center gap-2">
          {i > 0 && <span aria-hidden="true" className="text-text-3">·</span>}
          {p}
        </span>
      ))}
    </p>
  )
}

function AgentPageSkeleton() {
  return (
    <div role="status" aria-label="Loading the agent" className="mx-auto grid w-full max-w-[960px] grid-cols-[minmax(0,1fr)] gap-4">
      <div className="h-10 w-72 animate-pulse rounded-lg bg-surface-2" />
      <div className="h-4 w-96 max-w-full animate-pulse rounded bg-surface-2" />
      <div className="h-32 animate-pulse rounded-token bg-surface-2" />
      <div className="h-48 animate-pulse rounded-token bg-surface-2" />
    </div>
  )
}
