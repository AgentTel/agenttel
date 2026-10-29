import { useSearchParams } from 'react-router-dom'
import { PageHeader } from '../components/PageHeader'
import { cn } from '@/lib/utils'
import { Services } from './Services'
import { Topology } from './Topology'

export type ServicesView = 'list' | 'map'

/** The URL keys the map (Topology) keeps for its filters and selection. */
const MAP_PARAMS = ['layout', 'health', 'tier', 'search', 'node', 'edge']

/**
 * Services as a list or a map (DS3): the map was the Topology page, and lives
 * here now so services have one place and one health model. The view is kept in
 * the URL (?view=map); the list leaves it clean.
 */
export function ServicesViews() {
  const [params] = useSearchParams()
  const view: ServicesView = params.get('view') === 'map' ? 'map' : 'list'
  const toggle = <ViewSwitch view={view} />

  if (view === 'list') return <Services viewSwitch={toggle} />
  return (
    <div className="space-y-3">
      <PageHeader title="Services" subtitle="How services call each other" actions={toggle} />
      <Topology />
    </div>
  )
}

function ViewSwitch({ view }: { view: ServicesView }) {
  const [, setParams] = useSearchParams()
  const pick = (next: ServicesView) =>
    setParams(p => {
      if (next === 'list') {
        p.delete('view')
        // The map's own filters and selection don't apply to the list
        for (const key of MAP_PARAMS) p.delete(key)
      } else p.set('view', next)
      return p
    })

  return (
    <div role="group" aria-label="View" className="inline-flex rounded-lg border border-line-strong bg-surface p-0.5">
      {(['list', 'map'] as const).map(v => (
        <button
          key={v}
          type="button"
          aria-pressed={view === v}
          onClick={() => pick(v)}
          className={cn(
            'h-[26px] rounded-md px-3 text-xs capitalize',
            'focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent',
            view === v ? 'bg-accent-soft font-medium text-accent-text' : 'text-text-2 hover:text-text',
          )}
        >
          {v}
        </button>
      ))}
    </div>
  )
}
