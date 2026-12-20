import { useSloDrill, type SloDrillInput } from '@/hooks/useSloDrill'
import { listTracesLink, nothingToList, tracesHref } from '@/lib/drill'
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
  const b = drill.breakdown.data
  const page = drill.requests.query.data?.page
  // Open in Traces lands on the list's own population, whatever the list's read is doing: where the list reads once
  // it's in, and while it's read or when its read failed, where the figures' traces say it reads, as the server gives
  // it. As the list's own section, it waits for the figures: there's none to open where they say there's nothing bad,
  // or with nothing kept, and once the list is in holding none because it has nothing to list, there's none either: it
  // would open an empty list
  const href =
    b && (b.figures.bad > 0 || !drill.requests.figuresSay) && !(b.traces.expired || page?.traces.expired) && !(page && nothingToList(page))
      ? tracesHref(page ? page.traces_link : listTracesLink(slo, drill.pin, b.traces, b.rule.sli_set))
      : null

  return (
    <DrillPanel {...panel} tracesHref={href}>
      <Figures drill={drill} slo={slo} />
      <ByTime drill={drill} slo={slo} />
      <Activity
        activity={drill.activity}
        unit={drill.unit}
        service={slo.service_name}
        keptFrom={drill.breakdown.data?.activity_from}
        later={drill.laterLists}
      />
      <Changes changes={drill.changes} unit={drill.unit} />
      <Breakdown drill={drill} slo={slo} />
      <Requests drill={drill} slo={slo} />
    </DrillPanel>
  )
}
