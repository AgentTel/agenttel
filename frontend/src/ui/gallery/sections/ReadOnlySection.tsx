import { DecisionCard } from '../../DecisionCard'
import { Pill } from '../../Pill'
import { WriteAccessProvider, type WriteAccessInput } from '../../WriteAccess'
import { Demo } from '../Demo'

const WHO: { label: string; access: WriteAccessInput }[] = [
  { label: 'Operator', access: { readOnlyDemo: false, role: 'operator' } },
  { label: 'Viewer', access: { readOnlyDemo: false, role: 'viewer' } },
  { label: 'Live demo visitor', access: { readOnlyDemo: true, role: 'viewer' } },
]

export function ReadOnlySection() {
  return (
    <Demo label="The same card for three people · click Accept">
      <div className="grid gap-3 lg:grid-cols-3">
        {WHO.map(({ label, access }) => (
          <div key={label}>
            <div className="mb-1.5 text-xs font-medium text-text-3">{label}</div>
            <WriteAccessProvider {...access}>
              <DecisionCard
                agent="SLO agent"
                meta="proposed 2 days ago"
                title="Add an SLO for checkout · POST /cart"
                lines={[{ content: <><b>99% of requests under 180 ms</b></>, aside: <Pill tone="ok">Roomy</Pill> }]}
                evidence={[{ term: 'Baseline', detail: '99.30% under 180 ms · p99 152 ms' }]}
                accept={{ label: 'Accept SLO', onClick: () => {} }}
                secondary={{ label: 'Change target', onClick: () => {} }}
                notNow={[{ label: 'Ask again in 7 days', onSelect: () => {} }]}
              />
            </WriteAccessProvider>
          </div>
        ))}
      </div>
    </Demo>
  )
}
