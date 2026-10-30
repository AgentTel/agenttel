import { useState } from 'react'
import { FilterChips } from '../../FilterChips'
import { Segmented } from '../../Segmented'
import { Demo, Row } from '../Demo'

const THEMES = [
  { value: 'system', label: 'System' },
  { value: 'light', label: 'Light' },
  { value: 'dark', label: 'Dark' },
] as const

const ACTORS = [
  { value: 'all', label: 'All' },
  { value: 'agent', label: 'Agents' },
  { value: 'person', label: 'People' },
] as const

export function FormsSection() {
  const [actor, setActor] = useState<(typeof ACTORS)[number]['value']>('agent')
  const [theme, setTheme] = useState<(typeof THEMES)[number]['value']>('system')
  return (
    <>
      <Demo label="Filter chips">
        <Row>
          <FilterChips label="Who acted" options={[...ACTORS]} value={actor} onChange={setActor} />
        </Row>
      </Demo>
      <Demo label="Segmented: one setting, applied at once">
        <Row>
          <Segmented label="Appearance" options={[...THEMES]} value={theme} onChange={setTheme} />
        </Row>
      </Demo>
    </>
  )
}
