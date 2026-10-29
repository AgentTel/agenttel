import { useMemo } from 'react'
import { Activity } from 'lucide-react'
import { extensions } from '@extensions'
import type { AgentInfo } from '../api/client'
import { allAgentMeta } from '../agents/meta'
import { AgentCard } from '../components/home/AgentCard'
import { HomeTabs } from '../components/home/HomeTabs'
import { SetupPanel } from '../components/home/SetupPanel'
import { StatusStrip } from '../components/home/StatusStrip'
import type { HomeBudget } from '../extensions/types'
import { useIncidentList } from '../extensions/data'
import { useAgents } from '../hooks/useAgents'
import { useApprovals } from '../hooks/useApprovals'
import { useFirstRun } from '../hooks/useFirstRun'
import { useHealthScores } from '../hooks/useMetrics'
import { useServices } from '../hooks/useServices'
import { cn } from '../lib/utils'
import { Banner, Button } from '../ui'

/** Agents in their registered order (SLO first), then any the registry doesn't know. */
function byOrder(agents: AgentInfo[]): AgentInfo[] {
  const order = new Map(allAgentMeta().map(m => [m.id, m.order]))
  return [...agents].sort((a, b) => (order.get(a.id) ?? 999) - (order.get(b.id) ?? 999) || a.name.localeCompare(b.name))
}

/**
 * Home (mock 1). A status strip that tells the truth, the agents saying what they
 * do, and beside them the setup checklist until every step is done (data, services,
 * SLOs, 24 h of budget history); then the tabs. With no data it asks for data: it
 * never says "All clear" about an install with no services (A1).
 */
export function AgentHome() {
  const { verify, slos, stage, warmingUntil } = useFirstRun()
  const agents = useAgents()
  const services = useServices()
  const approvals = useApprovals()
  const incidents = useIncidentList(undefined, { refetchInterval: 30_000 })
  const healthScores = useHealthScores()

  const v = verify.data
  const sloList = useMemo(() => slos.data ?? [], [slos.data])
  const agentList = useMemo(() => byOrder(agents.data ?? []), [agents.data])
  const decisions = (v?.pending_proposals ?? 0) + (approvals.data ?? []).filter(a => a.status === 'pending').length

  // Extension cards read budgets from the SLO list: no request per SLO
  const budgets = useMemo<HomeBudget[]>(
    () =>
      sloList.flatMap(s =>
        s.budget_has_data && s.budget_remaining != null && s.burn_rate != null
          ? [{ slo_id: s.id, remaining_pct: s.budget_remaining * 100, burn_rate: s.burn_rate, warming_up: s.budget_warming_up }]
          : [],
      ),
    [sloList],
  )

  const failed = (verify.isError && !v) || (slos.isError && !slos.data)
  const setup = stage !== null && stage !== 'done'

  return (
    <div className="flex flex-col gap-4">
      <h1 className="sr-only">Home</h1>
      {failed && (
        <Banner
          tone="warn"
          title="Part of Home couldn't load."
          action={
            <Button
              size="sm"
              onClick={() => {
                void verify.refetch()
                void slos.refetch()
              }}
            >
              Try again
            </Button>
          }
        >
          The server didn&apos;t answer. Home keeps trying every few seconds.
        </Banner>
      )}

      {stage && v ? (
        <StatusStrip stage={stage} v={v} slos={sloList} agents={agentList} decisions={decisions} warmingUntil={warmingUntil} />
      ) : (
        !failed && <div aria-busy="true" aria-label="Loading" className="h-[42px] animate-pulse rounded-token border border-line bg-surface" />
      )}

      <div
        className={cn(
          'grid items-start gap-5',
          setup ? 'xl:grid-cols-[minmax(0,5fr)_minmax(0,8fr)]' : 'xl:grid-cols-[minmax(0,11fr)_minmax(0,9fr)]',
        )}
      >
        {/* Under 1280 px one column, with the checklist or the tabs first */}
        <div className="order-2 grid gap-3 xl:order-1">
          {agents.isPending ? (
            <div aria-busy="true" aria-label="Loading the agents" className="h-40 animate-pulse rounded-token border border-line bg-surface" />
          ) : agents.isError ? (
            <Banner tone="warn" title="Couldn't load the agents." action={<Button size="sm" onClick={() => void agents.refetch()}>Try again</Button>} />
          ) : (
            agentList.map(agent => {
              const Card = extensions.homeAgentCards[agent.id]
              return Card ? (
                <Card
                  key={agent.id}
                  agent={agent}
                  agents={agentList}
                  services={services.data ?? []}
                  slos={sloList}
                  incidents={incidents.data ?? []}
                  healthScores={healthScores.data ?? []}
                  budgets={budgets}
                  sparklineData={[]}
                />
              ) : (
                <AgentCard
                  key={agent.id}
                  agentId={agent.id}
                  agentName={agent.name}
                  agentShortName={agent.name}
                  icon={Activity}
                  status={agent.status as 'running' | 'idle' | 'error' | 'stopped'}
                  detailPath={`/agents/${agent.id}`}
                >
                  <p className="text-text-2">{agent.description}</p>
                </AgentCard>
              )
            })
          )}
        </div>

        <div className="order-1 min-w-0 xl:order-2">
          {stage === null ? (
            !failed && <div aria-busy="true" aria-label="Loading" className="h-64 animate-pulse rounded-token border border-line bg-surface" />
          ) : setup && v ? (
            <SetupPanel stage={stage} v={v} slos={sloList} checkedAt={verify.dataUpdatedAt} warmingUntil={warmingUntil} />
          ) : (
            <HomeTabs v={v} slos={sloList} />
          )}
        </div>
      </div>
    </div>
  )
}
