import { useState } from 'react'
import { FilterChips } from '../../FilterChips'
import { Segmented } from '../../Segmented'
import { Switch } from '../../Switch'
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
  const [on, setOn] = useState(true)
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
      <Demo label="Switch: on or off, saved with its form">
        <Row>
          <Switch label="Use the LLM in agent cycles" description="Off: agents use rules only; chat still uses the LLM." checked={on} onChange={setOn} />
          <Switch label="Turned off, and can't change" checked={false} onChange={() => {}} disabled />
        </Row>
      </Demo>
    </>
  )
}
