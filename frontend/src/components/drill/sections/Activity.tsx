import { isDecision, type AuditEntryInfo, type SloInfo } from '@/api/client'
import type { SloDrill } from '@/hooks/useSloDrill'
import { clockText, spanEnds } from '@/lib/drill'
import {
  AGENTS_HEADING,
  CHANGES_HEADING,
  CORRECTION,
  agentsSpan,
  agentsSpanToNow,
  changesSpan,
  correctionUntil,
  deployed,
  deployedWhere,
  noDeploys,
  nothingRecorded,
  olderActivityFrom,
  olderActivityNone,
  raisedBefore,
  rangeLength,
} from '@/lib/drillWords'
import { spansDays } from '@/ui/timeBuckets'
import { DrillSection, EmptyLine, FailedLine, PendingLine, TimedRow } from './parts'

const MINUTE = 60_000
const HOUR = 60 * MINUTE

/** An audit row as the service page has it: who, then what they did. */
function AuditText({ entry }: { entry: AuditEntryInfo }) {
  return (
    <>
      <b className="font-medium text-text">{entry.actor_label ?? entry.agent_id}</b> ·{' '}
      {/* A person's decision says it all in its label; its description only says it again */}
      {entry.action_label && isDecision(entry) ? entry.action_label : `${entry.action_label ? `${entry.action_label}: ` : ''}${entry.description}`}
    </>
  )
}

/**
 * What the agents did, from the selection's start to an hour after its end (or now, before that hour is
 * over): the audit log's rows for the SLO's service that name this SLO or none, oldest first. A burn-rate
 * alert raised before the selection and still in its long window comes first, with a line saying so,
 * since it isn't raised again inside that window.
 */
export function Activity({ drill, slo }: { drill: SloDrill; slo: SloInfo }) {
  const { activity, unit } = drill
  const now = Date.now()
  const toNow = activity.to > now
  const [fromText, toText] = spanEnds(activity.from, toNow ? now : activity.to)
  const description = toNow ? agentsSpanToNow(fromText, unit) : agentsSpan(fromText, toText, unit)
  const end = toNow ? now : activity.to
  const dated = spansDays(activity.from, end)
  const time = (iso: string) => clockText(Date.parse(iso), { withDate: dated, day: activity.from })

  if (activity.failed) {
    return (
      <DrillSection title={AGENTS_HEADING} description={description}>
        <FailedLine onRetry={activity.retry} />
      </DrillSection>
    )
  }
  if (activity.pending) {
    return (
      <DrillSection title={AGENTS_HEADING} description={description} busy>
        <PendingLine />
      </DrillSection>
    )
  }

  // The audit log may not reach back to the selection's start
  const keptFrom = drill.breakdown.data?.activity_from
  const keptAt = keptFrom ? Date.parse(keptFrom) : null
  const notKept =
    keptAt == null || !(keptAt > activity.from)
      ? null
      : keptAt >= end
        ? olderActivityNone(unit)
        : olderActivityFrom(clockText(keptAt, { withDate: true }))
  const alert = activity.earlierAlert
  const empty = !alert && activity.rows.length === 0

  return (
    <DrillSection title={AGENTS_HEADING} description={description}>
      {notKept && <EmptyLine className={empty ? undefined : 'mb-1'}>{notKept}</EmptyLine>}
      {empty ? (
        !notKept && <EmptyLine>{nothingRecorded(slo.service_name, fromText, toNow ? 'now' : toText)}</EmptyLine>
      ) : (
        <ul role="list">
          {alert && (
            <TimedRow time={time(alert.entry.timestamp)} dateTime={alert.entry.timestamp}>
              <AuditText entry={alert.entry} />
              <span className="mt-0.5 block text-xs text-text-3">{raisedBefore(unit, rangeLength(alert.hours * HOUR) ?? `${alert.hours} h`)}</span>
            </TimedRow>
          )}
          {activity.rows.map(entry => (
            <TimedRow key={entry.id} time={time(entry.timestamp)} dateTime={entry.timestamp}>
              <AuditText entry={entry} />
            </TimedRow>
          ))}
        </ul>
      )}
    </DrillSection>
  )
}

/**
 * What changed, from an hour before the selection to its end: deploys of the SLO's service, and the SLO's
 * corrections that overlap it, in time order.
 */
export function Changes({ drill }: { drill: SloDrill }) {
  const { changes, unit } = drill
  const [fromText, toText] = spanEnds(changes.from, changes.to)
  const description = changesSpan(fromText, toText, unit)
  const selectionFrom = changes.from + HOUR
  const dated = spansDays(changes.from, changes.to)
  const time = (t: number) => clockText(t, { withDate: dated, day: changes.from })

  if (changes.failed) {
    return (
      <DrillSection title={CHANGES_HEADING} description={description}>
        <FailedLine onRetry={changes.retry} />
      </DrillSection>
    )
  }
  if (changes.pending) {
    return (
      <DrillSection title={CHANGES_HEADING} description={description} busy>
        <PendingLine />
      </DrillSection>
    )
  }
  return (
    <DrillSection title={CHANGES_HEADING} description={description}>
      {!changes.hasDeploys && <EmptyLine className={changes.rows.length ? 'mb-1' : undefined}>{noDeploys(fromText, toText)}</EmptyLine>}
      {changes.rows.length > 0 && (
        <ul role="list">
          {changes.rows.map(row =>
            row.kind === 'deploy' ? (
              <TimedRow key={`d-${row.id}`} time={time(row.at)} dateTime={new Date(row.at).toISOString()}>
                <span aria-hidden="true" className="mr-1.5 inline-block h-3 w-0.5 bg-accent align-[-1px] opacity-80" />
                <b className="font-medium text-text">{deployed(row.version)}</b>
                {/* Minutes as the time beside it reads them: 14:12 is 18 min before 14:30 */}
                {deployedWhere(row.service, row.at < selectionFrom ? Math.round((selectionFrom - Math.floor(row.at / MINUTE) * MINUTE) / MINUTE) : null, unit)}
              </TimedRow>
            ) : (
              <TimedRow key={`c-${row.id}`} time={time(row.at)} dateTime={new Date(row.at).toISOString()}>
                <b className="font-medium text-text">{CORRECTION}</b>
                {correctionUntil(clockText(row.end, { day: selectionFrom }), row.reason)}
              </TimedRow>
            ),
          )}
        </ul>
      )}
    </DrillSection>
  )
}
