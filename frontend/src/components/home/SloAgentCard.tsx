import { Link } from 'react-router-dom'
import { Target } from 'lucide-react'
import type { AgentInfo, SloInfo } from '../../api/client'
import { useLatestAgentAction } from '../../hooks/useAudit'
import { useTelemetryVerification } from '../../hooks/useOnboarding'
import { AgentCard } from './AgentCard'

export interface SloAgentCardProps {
  agent: AgentInfo
  slos: SloInfo[]
}

const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`

/** "accounts and storefront", "a, b and 3 more" */
function names(list: string[], max = 3): string {
  if (list.length <= 1) return list.join('')
  if (list.length > max) return `${list.slice(0, max).join(', ')} and ${list.length - max} more`
  return `${list.slice(0, -1).join(', ')} and ${list[list.length - 1]}`
}

/**
 * The SLO agent on Home (mock 1, A18): what it will do before data arrives, what
 * it's studying, then the proposals waiting and how many services have an SLO.
 */
export function SloAgentCard({ agent, slos }: SloAgentCardProps) {
  // Shared with Home's checklist, which sets the pace while setting up
  const { data: v } = useTelemetryVerification(true, 30_000)
  const latest = useLatestAgentAction(agent.id)
  const waiting = v?.pending_proposals ?? 0
  const found = v?.services_found ?? v?.services_count ?? 0
  const covered = new Set(slos.map(s => s.service_name))
  const uncovered = (v?.service_names ?? []).filter(n => !covered.has(n))
  const review = (
    <Link to="/decisions" className="text-accent-text hover:underline">
      Review
    </Link>
  )

  let body
  if (!v || !v.first_span_at) {
    body = (
      <>
        <p className="font-medium text-text">Waiting for data.</p>
        <p className="mt-0.5 text-text-2">
          Once spans arrive, this agent measures each operation&apos;s errors and p99 latency, then proposes a starting SLO for it.
          That usually takes about 2 minutes.
        </p>
      </>
    )
  } else if (!slos.length && !waiting) {
    body = (
      <>
        <p className="font-medium text-text">Studying the traffic from {plural(found, 'service')}.</p>
        <p className="mt-0.5 text-text-2">First proposals in about 2 minutes.</p>
      </>
    )
  } else {
    const lead = slos.length
      ? `${plural(slos.length, 'SLO')} on ${names([...covered])}${waiting ? ` · ${plural(waiting, 'proposal')} waiting.` : '.'}`
      : `${plural(waiting, 'proposal')} ${waiting === 1 ? 'is' : 'are'} waiting for you.`
    body = (
      <>
        <p className="font-medium text-text">
          {lead} {waiting > 0 && review}
        </p>
        {found > 0 && (
          <div className="mt-3">
            <div className="mb-1.5 flex justify-between gap-2 text-[12.5px] text-text-2">
              <span>Services with an SLO</span>
              <b className="font-semibold tabular-nums text-text">
                {covered.size} of {found}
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
                ? 'None yet. The proposals waiting cover them.'
                : uncovered.length
                  ? `${names(uncovered)} ${uncovered.length === 1 ? 'has' : 'have'} none yet`
                  : 'Every service has one.'}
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
