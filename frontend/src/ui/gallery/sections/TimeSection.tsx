import { useLocation } from 'react-router-dom'
import { useTimeRange } from '@/contexts/TimeRangeContext'
import { TimeControl } from '../../TimeControl'
import { Demo, Row } from '../Demo'

export function TimeSection() {
  const { from, to, live, label } = useTimeRange()
  const { search } = useLocation()
  return (
    <Demo label="Time control">
      <Row>
        <TimeControl />
      </Row>
      {/* What every page reads: the params go to the API as they are */}
      <dl className="mt-3 grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 font-mono text-xs">
        <dt className="text-text-3">from</dt>
        <dd className="text-text">{from}</dd>
        <dt className="text-text-3">to</dt>
        <dd className="text-text">{to}</dd>
        <dt className="text-text-3">live</dt>
        <dd className="text-text">{String(live)}</dd>
        <dt className="text-text-3">label</dt>
        <dd className="text-text">{label}</dd>
        <dt className="text-text-3">URL</dt>
        <dd className="break-all text-text-2">{search || 'no range: the page default'}</dd>
      </dl>
    </Demo>
  )
}
