import { useState } from 'react'
import { DecisionCard } from '../../DecisionCard'
import { Pill } from '../../Pill'
import { Demo } from '../Demo'

export function DecisionSection() {
  const [last, setLast] = useState('Nothing decided yet.')
  return (
    <Demo label="Decision card">
      <div className="grid gap-3 lg:grid-cols-2">
        <DecisionCard
          agent="SLO agent"
          meta="proposed 4 days ago · re-checked today"
          title="Add 2 SLOs for checkout · POST /payments"
          lines={[
            { content: <><b>99.9%</b> of requests succeed</>, aside: <Pill tone="ok">Roomy</Pill> },
            {
              content: <><b>99% of requests under 725 ms</b> <span className="text-text-3">(99.68% over the last 14 days)</span></>,
              aside: <Pill tone="warn">Tight</Pill>,
            },
          ]}
          evidence={[
            { term: 'Measured over', detail: '4 days 6 h, 1.2 M requests' },
            { term: 'Baseline', detail: '99.95% · 99.68% under 725 ms · p99 659 ms' },
            { term: 'Backtest', detail: 'Within target in 99% and 96% of past hours' },
            { term: 'Industry, standard tier', detail: '99.9% · 99% under 1000 ms' },
          ]}
          accept={{ label: 'Accept 2 SLOs', onClick: () => setLast('Accepted 2 SLOs.') }}
          secondary={{ label: 'Change target', onClick: () => setLast('Opened Change target.') }}
          notNow={[
            { label: 'Ask again in 7 days', onSelect: () => setLast('Snoozed for 7 days.') },
            { label: "Don't propose this again", onSelect: () => setLast('Dismissed.') },
          ]}
        />
        <DecisionCard
          agent="Error Budget agent"
          meta="raised 20 min ago"
          title="Freeze deploys to payments until the budget recovers"
          lines={[{ content: <><b>4.1%</b> of the 30-day budget left, burning at <b>6.2×</b></> }]}
          accept={{ label: 'Freeze deploys', onClick: () => setLast('Froze deploys.') }}
          notNow={[{ label: 'Ask again in 1 hour', onSelect: () => setLast('Snoozed for 1 hour.') }]}
        />
      </div>
      <p className="mt-3 text-xs text-text-3" role="status">
        {last}
      </p>
    </Demo>
  )
}
