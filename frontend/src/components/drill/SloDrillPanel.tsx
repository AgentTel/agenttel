import { useSloDrill, type SloDrillInput } from '@/hooks/useSloDrill'
import { tracesHref } from '@/lib/drill'
import { DrillPanel, type DrillPanelProps } from './DrillPanel'
import { Activity, Changes } from './sections/Activity'
import { Breakdown } from './sections/Breakdown'
import { ByTime, Figures } from './sections/Figures'
import { Requests } from './sections/Requests'

export type SloDrillPanelProps = SloDrillInput & {
  /** The panel itself: its header, where it sits and its footer's actions. */
  panel: Omit<DrillPanelProps, 'children' | 'tracesHref'>
}

/**
 * The SLO page's Errors (or Slow requests) panel on a bucket or a range: the selection's own figures, By
 * time, what the agents did, what changed, where the bad requests came from, and the requests themselves.
 * The sections are always in that order, and each says in its own place when it's empty or failed.
 */
export function SloDrillPanel({ panel, ...input }: SloDrillPanelProps) {
  const drill = useSloDrill(input)
  const { slo } = input
  const figures = drill.breakdown.data?.figures
  const page = drill.requests.query.data?.page
  // Open in Traces lands on the list's own population; there's none to open with nothing bad, or nothing kept
  const href = figures && figures.bad > 0 && page && !page.traces.expired ? tracesHref(page.traces_link, { heldFrom: page.traces.held_from }) : null

  return (
    <DrillPanel {...panel} tracesHref={href}>
      <Figures drill={drill} slo={slo} />
      <ByTime drill={drill} slo={slo} />
      <Activity activity={drill.activity} unit={drill.unit} service={slo.service_name} keptFrom={drill.breakdown.data?.activity_from} />
      <Changes changes={drill.changes} unit={drill.unit} />
      <Breakdown drill={drill} slo={slo} />
      <Requests drill={drill} slo={slo} />
    </DrillPanel>
  )
}
