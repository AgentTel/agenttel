import { Suspense, type ReactNode } from 'react'
import { extensions } from '@extensions'
import type { AgentInfo } from '../../api/client'
import type { AgentPageSection, AgentSectionProps } from '../../extensions/types'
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

export type AgentOverviewContext = AgentSectionProps

export interface AgentPageProps {
  agentId: string
  /** What the agent is for, in one line; the API's description by default. */
  description?: string
  /**
   * "watching 2 SLOs on 1 service": what it looks after, for the status line. Null or left out
   * when there's nothing to say: an element that renders nothing would still get its separator.
   */
  scope?: ReactNode
  /** The verdict and its evidence. Left out, the page has no Overview tab. */
  overview?: (ctx: AgentOverviewContext) => ReactNode
  /**
   * When the agent last checked, for the status line and the stale note; the agent's `last_run` when left out.
   * Null when it hasn't checked yet: the status line then says nothing about a last check.
   */
  lastCheck?: string | null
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
 * Settings. The sections the agent's extension declares (`agentSections`) go in among
 * them: first, or after Decisions or Activity, as each says. Tabs another build
 * registers for every agent (`agentDetailTabs`) go before Settings. A page with no
 * `overview` has no Overview tab, and opens on its first tab.
 */
export function AgentPage(props: AgentPageProps) {
  // The router reuses one element for every agent's page. A new agent gets a new body, because the number of count
  // hooks it runs depends on the agent
  return <AgentPageBody key={props.agentId} {...props} />
}

function AgentPageBody({ agentId, description, scope, overview, lastCheck, asksAbout, howItDecides, stopNote }: AgentPageProps) {
  const agents = useAgents()
  const agent = agents.data?.find(a => a.id === agentId)
  const waiting = useDecisionCount({ agentId })
  const sections = extensions.agentSections.filter(s => s.agentId === agentId)
  const counts = useSectionCounts(sections)

  if (agents.isLoading) return <AgentPageSkeleton />
  if (!agent) {
    return (
      <Banner tone="warn" title="Couldn't load this agent." action={<Button size="sm" onClick={() => void agents.refetch()}>Try again</Button>}>
        {agents.error instanceof Error ? agents.error.message : null}
      </Banner>
    )
  }

  const checked = lastCheck === undefined ? agent.last_run : lastCheck
  const stopped = agent.status === 'stopped'
  const staleSince = stopped ? `Stopped. This is the answer from its last check${checked ? `, ${formatWhen(checked)}` : ''}.` : null

  const sectionsAfter = (tab: NonNullable<AgentPageSection['after']>): TabItem[] =>
    sections.flatMap((s, i) => ((s.after ?? 'overview') === tab ? [{ id: s.id, label: s.label, count: counts[i] || undefined }] : []))
  const tabs: TabItem[] = [
    ...(overview ? [{ id: 'overview', label: 'Overview' }] : []),
    ...sectionsAfter('overview'),
    { id: 'decisions', label: 'Decisions', count: waiting || undefined },
    ...sectionsAfter('decisions'),
    { id: 'activity', label: 'Activity' },
    ...sectionsAfter('activity'),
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

      <StatusLine agent={agent} lastCheck={checked} scope={scope} />

      <Tabs label={`${agent.name} sections`} tabs={tabs}>
        {tab => {
          if (tab === 'overview' && overview) return <div className="grid gap-4">{overview({ agent, staleSince })}</div>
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
          const Section = sections.find(s => s.id === tab)?.Component
          if (Section) {
            return (
              <Suspense fallback={null}>
                <Section agent={agent} staleSince={staleSince} />
              </Suspense>
            )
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

/**
 * Each section's count, in list order. Calling the hooks in a loop is safe: one page's list never changes while it is
 * mounted, because the registry is fixed at build time and the page's body is keyed by agent.
 */
function useSectionCounts(sections: AgentPageSection[]): (number | undefined)[] {
  return sections.map(s => s.useCount?.())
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
function StatusLine({ agent, lastCheck, scope }: { agent: AgentInfo; lastCheck: string | null; scope?: ReactNode }) {
  const running = agent.status === 'running'
  const parts: ReactNode[] = [
    running ? 'Running' : agent.status === 'stopped' ? 'Stopped' : agent.status.charAt(0).toUpperCase() + agent.status.slice(1),
  ]
  if (lastCheck) parts.push(`last check ${formatWhen(lastCheck)}`)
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
