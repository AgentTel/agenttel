import { Button } from '../../Button'
import { EmptyState } from '../../EmptyState'
import { SetupChecklist } from '../../SetupChecklist'
import { Demo } from '../Demo'

export function FirstRunSection() {
  return (
    <>
      <Demo label="Setup checklist">
        <SetupChecklist
          label="Setup"
          steps={[
            { id: 'span', title: 'First span received', detail: 'checkout, 2 minutes ago', state: 'done' },
            { id: 'services', title: 'Services appear', detail: 'About 10 s after the first span', state: 'done' },
            {
              id: 'slos',
              title: '16 SLOs proposed for 3 services',
              detail: 'Proposed 15:50',
              state: 'now',
              aside: <Button size="sm" variant="primary">Review</Button>,
              body: <p className="text-[13px] text-text-2">An availability and a p99 latency target for each of 8 operations.</p>,
            },
            { id: 'budgets', title: 'Budgets measured', detail: 'Warming up for the first 24 h', state: 'todo' },
          ]}
        />
      </Demo>
      <Demo label="Empty state">
        <EmptyState title="No traces in the last hour" action={<Button>Last 24 hours</Button>}>
          Traces appear here as your services send spans. Widen the range to see older ones.
        </EmptyState>
      </Demo>
    </>
  )
}
