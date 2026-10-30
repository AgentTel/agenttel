import type { SloStatusCode } from '@/api/client'
import { DayStrip } from '../../DayStrip'
import { Demo, Row } from '../Demo'

const DAYS = ['20 Oct', '21 Oct', '22 Oct', '23 Oct', '24 Oct', '25 Oct', '26 Oct', '27 Oct']
const strip = (statuses: SloStatusCode[]) => statuses.map((status, i) => ({ label: DAYS[i]!, status }))

const ROWS: { name: string; days: SloStatusCode[] }[] = [
  { name: 'search · GET /q', days: ['no_data', 'no_data', 'healthy', 'healthy', 'healthy', 'healthy', 'at_risk', 'breached'] },
  { name: 'checkout · POST /payments', days: ['no_data', 'no_data', 'warming_up', 'warming_up', 'healthy', 'healthy', 'healthy', 'at_risk'] },
  { name: 'inventory · GET /stock', days: ['no_data', 'no_data', 'warming_up', 'healthy', 'healthy', 'no_data', 'no_data', 'no_data'] },
]

export function ReportSection() {
  return (
    <Demo label="Day strip: one cell per UTC day, in a table cell">
      <div className="grid gap-2.5">
        {ROWS.map(r => (
          <Row key={r.name}>
            <span className="w-52 text-[13px] text-text">{r.name}</span>
            <DayStrip label={`${r.name}, each day`} days={strip(r.days)} />
          </Row>
        ))}
      </div>
    </Demo>
  )
}
