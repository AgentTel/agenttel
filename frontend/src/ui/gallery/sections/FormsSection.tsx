import { useState } from 'react'
import { FilterChips } from '../../FilterChips'
import { Demo, Row } from '../Demo'

const ACTORS = [
  { value: 'all', label: 'All' },
  { value: 'agent', label: 'Agents' },
  { value: 'person', label: 'People' },
] as const

export function FormsSection() {
  const [actor, setActor] = useState<(typeof ACTORS)[number]['value']>('agent')
  return (
    <Demo label="Filter chips">
      <Row>
        <FilterChips label="Who acted" options={[...ACTORS]} value={actor} onChange={setActor} />
      </Row>
    </Demo>
  )
}
