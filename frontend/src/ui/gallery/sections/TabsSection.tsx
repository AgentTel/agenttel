import { Tabs } from '../../Tabs'
import { Demo } from '../Demo'

export function TabsSection() {
  return (
    <Demo label="Tabs · kept in the URL">
      <Tabs
        label="Service sections"
        param="demo-tab"
        tabs={[
          { id: 'overview', label: 'Overview' },
          { id: 'slos', label: 'SLOs', count: 2 },
          { id: 'operations', label: 'Operations' },
          { id: 'traces', label: 'Traces' },
          { id: 'dependencies', label: 'Dependencies' },
        ]}
      >
        {active => (
          <p className="text-[13px] text-text-2">
            The {active} tab. Arrow keys move between tabs; the URL keeps the tab, so a link opens it.
          </p>
        )}
      </Tabs>
    </Demo>
  )
}
