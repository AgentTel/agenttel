import { Link } from 'react-router-dom'
import { DecisionHistory, DecisionQueue, QueueEmpty, useDecisionCount } from '../components/decisions'
import { PageHeading } from '@/ui/PageHeading'
import { Tabs } from '@/ui/Tabs'

/**
 * What the agents need from you: the full page of the one queue that
 * Home's Decide tab shows. Approvals was renamed Decisions.
 */
export function Decisions() {
  const waiting = useDecisionCount()

  return (
    <div className="mx-auto w-full max-w-[920px]">
      <PageHeading text="Decisions" className="text-xl font-semibold text-text" />
      <p className="mt-1 text-[13px] text-text-2">What the agents need from you. Nothing changes until you decide.</p>
      <Tabs
        label="Decisions"
        className="mt-4"
        tabs={[
          { id: 'waiting', label: 'Waiting', count: waiting || undefined },
          { id: 'history', label: 'History' },
        ]}
      >
        {tab =>
          tab === 'history' ? (
            <DecisionHistory />
          ) : (
            <DecisionQueue
              tools
              empty={
                <QueueEmpty
                  lastDecision={
                    <Link to="/decisions?tab=history" className="text-accent-text hover:underline">
                      See what was decided
                    </Link>
                  }
                />
              }
            />
          )
        }
      </Tabs>
    </div>
  )
}
