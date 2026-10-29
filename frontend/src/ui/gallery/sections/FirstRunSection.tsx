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
            { id: 'services', title: 'Services appear', detail: 'About 10 s after the first span', state: 'now' },
            { id: 'slos', title: 'SLOs proposed', detail: 'About 2 minutes of traffic', state: 'todo' },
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
