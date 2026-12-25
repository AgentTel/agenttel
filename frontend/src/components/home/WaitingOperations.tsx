import { Link } from 'react-router-dom'
import { formatCount } from '../../lib/format'

/** The SLO agent's Activity, where each wait says what it needs. */
export const SLO_AGENT_ACTIVITY = '/agents/slo-agent?tab=activity'

/**
 * "4 operations are waiting for enough requests to set a target. See what each needs": the availability proposals the
 * SLO agent waits to make (useAvailabilityWaits), on Home. `more`: once something is proposed, "3 more operations".
 */
export function WaitingOperations({ count, more = false }: { count: number; more?: boolean }) {
  const one = count === 1
  return (
    <>
      {formatCount(count)} {more ? 'more ' : ''}
      {one ? 'operation is' : 'operations are'} waiting for enough requests to set a target.{' '}
      <Link to={SLO_AGENT_ACTIVITY} className="text-accent-text hover:underline">
        {one ? 'See what it needs' : 'See what each needs'}
      </Link>
    </>
  )
}
