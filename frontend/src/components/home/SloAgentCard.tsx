import { Link } from 'react-router-dom'
import { Target } from 'lucide-react'
import type { AgentInfo } from '../../api/client'
import { useAvailabilityWaits, useLatestAgentAction } from '../../hooks/useAudit'
import { proposalsUnknown, useFirstRun, waitingProposals } from '../../hooks/useFirstRun'
import { formatCount, formatCountOf, formatNames } from '../../lib/format'
import { usePendingProposals } from '../decisions'
import { AgentCard, CardFailed, CardLoading } from './AgentCard'
import { WaitingOperations } from './WaitingOperations'

export interface SloAgentCardProps {
  agent: AgentInfo
}

/**
 * The SLO agent on Home: what it will do before data arrives, what
 * it's studying, then the proposals waiting and how many services have an SLO.
 * It reads the same stage as Home's checklist, so the two never disagree.
 */
export function SloAgentCard({ agent }: SloAgentCardProps) {
  const { verify, slos: slosQuery, stage } = useFirstRun()
  const latest = useLatestAgentAction(agent.id)
  const proposals = usePendingProposals()
  const availabilityWaits = useAvailabilityWaits()
  const v = verify.data
  const slos = slosQuery.data ?? []

  let body
  if (!stage || !v) {
    body =
      verify.isPending || slosQuery.isPending ? (
        <CardLoading label="Loading what the SLO Agent is doing" />
      ) : (
        <CardFailed
          what="what this agent is doing"
          onRetry={() => {
            void verify.refetch()
            void slosQuery.refetch()
          }}
        />
      )
  } else if (stage === 'waiting') {
    body = (
      <>
        <p className="font-medium text-text">Waiting for data.</p>
        <p className="mt-0.5 text-text-2">
          Once spans arrive, this agent measures each operation&apos;s errors and p99 latency, then proposes a starting SLO for it.
          Availability SLOs come once an operation&apos;s requests show what target they support, latency ones after 5 hours with requests.
        </p>
      </>
    )
  } else if (stage === 'arriving') {
    body = (
      <>
        <p className="font-medium text-text">Studying the traffic from {formatCountOf(v.services_found ?? v.services_count, 'service')}.</p>
        <p className="mt-0.5 text-text-2">
          {proposalsUnknown(v) ? (
            "Couldn't load whether it has proposed any yet."
          ) : availabilityWaits ? (
            <WaitingOperations count={availabilityWaits} />
          ) : (
            'First proposals come once the requests show what targets they support.'
          )}
        </p>
      </>
    )
  } else {
    const waiting = waitingProposals(v, proposals.data)
    // Counted from the server's totals; its list of names stops at ten, so names are for show
    const found = v.services_found ?? v.services_count
    const covered = new Set(slos.map(s => s.service_name))
    const uncoveredCount = Math.max(0, found - covered.size)
    const uncoveredNames = v.service_names.filter(n => !covered.has(n))
    const lead = slos.length
      ? `${formatCountOf(slos.length, 'SLO')} on ${formatNames([...covered])}${
          waiting == null ? " · couldn't load the proposals." : waiting ? ` · ${formatCountOf(waiting, 'proposal')} waiting.` : '.'
        }`
      : waiting == null
        ? "Couldn't load the proposals."
        : `${formatCountOf(waiting, 'proposal')} ${waiting === 1 ? 'is' : 'are'} waiting for you.`
    body = (
      <>
        <p className="font-medium text-text">
          {lead}{' '}
          {waiting != null && waiting > 0 && (
            <Link to="/decisions" className="text-accent-text hover:underline">
              Review
            </Link>
          )}
        </p>
        {!!availabilityWaits && (
          <p className="mt-0.5 text-text-2">
            <WaitingOperations count={availabilityWaits} more />
          </p>
        )}
        {found > 0 && (
          <div className="mt-3">
            <div className="mb-1.5 flex justify-between gap-2 text-[12.5px] text-text-2">
              <span>Services with an SLO</span>
              <b className="font-semibold tabular-nums text-text">
                {formatCount(covered.size)} of {formatCount(found)}
              </b>
            </div>
            <div
              role="progressbar"
              aria-label="Services with an SLO"
              aria-valuemin={0}
              aria-valuemax={found}
              aria-valuenow={covered.size}
              className="h-1.5 overflow-hidden rounded-full bg-surface-2"
            >
              <div className="h-full rounded-full bg-accent" style={{ width: `${Math.min(1, covered.size / found) * 100}%` }} />
            </div>
            <p className="mt-1.5 text-[12.5px] text-text-2">
              {covered.size === 0
                ? waiting
                  ? 'None yet. The proposals waiting cover them.'
                  : 'None yet.'
                : uncoveredCount === 0
                  ? 'Every service has one.'
                  : `${formatNames(uncoveredNames, { total: uncoveredCount })} ${uncoveredCount === 1 ? 'has' : 'have'} none yet`}
            </p>
          </div>
        )}
      </>
    )
  }

  return (
    <AgentCard
      agentId={agent.id}
      agentName="SLO Agent"
      agentShortName="SLO"
      icon={Target}
      status={agent.status as 'running' | 'idle' | 'error' | 'stopped'}
      detailPath={`/agents/${agent.id}`}
      latestAction={latest ? `${latest.action_label ?? latest.description}${latest.service ? ` · ${latest.service}` : ''}` : undefined}
      latestActionTime={latest?.timestamp}
    >
      {body}
    </AgentCard>
  )
}
