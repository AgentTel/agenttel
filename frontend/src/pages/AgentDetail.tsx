import { Link, useParams } from 'react-router-dom'
import { formatWhen } from '../lib/format'
import { AgentPage } from '../components/agent-page/AgentPage'
import { NextStep, Verdict } from '../components/agent-page/Verdict'
import { useDecisionCount } from '../components/decisions/useDecisionQueue'

/**
 * The page for an agent that doesn't register its own (`extensions.agentPages`):
 * the same shell as every agent page, with the one answer every agent has,
 * whether it's working and what waits for you, and the sections the agent's
 * extension declares (`extensions.agentSections`).
 */
export function AgentDetail() {
  const { agentId = '' } = useParams<{ agentId: string }>()
  return (
    <AgentPage
      agentId={agentId}
      overview={({ agent, staleSince }) => <Overview agentId={agent.id} running={agent.status === 'running'} lastRun={agent.last_run} staleSince={staleSince} />}
    />
  )
}

function Overview({ agentId, running, lastRun, staleSince }: { agentId: string; running: boolean; lastRun: string | null; staleSince: string | null }) {
  const waiting = useDecisionCount({ agentId })
  return (
    <Verdict
      question="Is it working?"
      tone="info"
      headline={running ? 'Running' : 'Not running'}
      facts={[lastRun ? `last check ${formatWhen(lastRun)}` : 'no check yet']}
      detail={running ? undefined : 'Start it from Settings.'}
      staleSince={staleSince}
    >
      <NextStep
        action={
          <Link to={waiting ? '?tab=decisions' : '?tab=activity'} className="text-[13px] font-medium text-accent-text hover:underline">
            {waiting ? 'Review' : 'See what it changed'}
          </Link>
        }
      >
        {waiting ? `${waiting} decision${waiting === 1 ? '' : 's'} waiting for you` : 'Nothing waiting for you'}
      </NextStep>
    </Verdict>
  )
}
