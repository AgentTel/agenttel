import { auditLabel, isDecision, type AuditEntryInfo } from '@/api/client'
import { ACTIVITY_LIMIT, type DrillActivity, type DrillChanges } from '@/hooks/useDrillContext'
import { clockText, spanEnds } from '@/lib/drill'
import {
  AGENTS_HEADING,
  CHANGES_HEADING,
  CORRECTION,
  THIS_SLO,
  activityStops,
  agentsSpan,
  agentsSpanToNow,
  changesSpan,
  changesSpanToNow,
  correctionUntil,
  deployed,
  deployedWhere,
  lengthWords,
  noDeploys,
  noDeploysToNow,
  nothingRecorded,
  nothingRecordedToNow,
  olderActivityFrom,
  olderActivityNone,
  raisedBefore,
  wordsAfterLabel,
  type SelectionUnit,
} from '@/lib/drillWords'
import { spansDays } from '@/ui/timeBuckets'
import { DrillSection, EmptyLine, FailedLine, PendingLine, TimedList, TimedRow } from './parts'

const MINUTE = 60_000
const HOUR = 60 * MINUTE

/** A correction's rows: their descriptions say the label again and name the SLO ("Correction window for SLO …: {reason}"). */
const CORRECTION_ROWS = new Set(['correction_window_created', 'correction_window_removed'])
/** A request's close: a freeze request, or a request to lift a freeze (the agent's own, a person's override or a lift through a tool). */
const CLOSE_ROWS = new Set(['close_freeze_request', 'close_lift_request'])
/** The rows that create an SLO: the gate's create, and a person's accept of a proposal, saved with the SLO it makes. */
const CREATE_ROWS = new Set(['create_slo', 'accept_slo_proposal'])

/**
 * Of the rows of a lift, the Error Budget agent's own that read its notice, which quotes the budget it was decided on
 * (input_data.budget_remaining): done (by itself, or once a person approved it under a policy that asks), the
 * notice's body; only recorded, refused by its policy, or run once the freeze had ended (or another had replaced it),
 * so lifting nothing, its first sentence. That last one fails, as one whose run raised before it lifted does, but only
 * it says the freeze it was decided on isn't on (output_data.freeze_active): the other reads the question it's decided with ("Lift the deployment freeze on
 * checkout?"), as its ask under a policy that asks does. Older rows of the same kinds, from before they read the
 * notice, have those fields too, and read their label alone as well. A lift by hand, and an override's run, quote no
 * budget. A person's decision on one reads its label alone anyway.
 */
function ownLift(entry: AuditEntryInfo): boolean {
  if (typeof entry.input_data?.budget_remaining !== 'number') return false
  if (entry.outcome === 'failed') return entry.output_data?.freeze_active === false
  return entry.outcome === 'executed' || entry.outcome === 'skipped' || entry.outcome === 'denied'
}

/**
 * The action types of a freeze's rows: a freeze recorded (enforce_deploy_freeze from before the tool raised the name),
 * or a freeze lifted, by hand (lift_deployment_freeze) or through the chat's tool (lift_deploy_freeze).
 */
const FREEZE_ROWS = new Set(['enforce_deployment_freeze', 'enforce_deploy_freeze', 'lift_deployment_freeze', 'lift_deploy_freeze'])

/**
 * Of a freeze's rows, a person's own: done, by a person, and not their decision on a request. By hand (api/error_budget.py,
 * manual_freeze and manual_unfreeze), or asked for through the chat's tools and run at once (platform/actions.py, the row
 * the person's). Whether or not it names its freeze's SLO: one that names none is a freeze made by hand, its lift, or a
 * lift from before lifts by hand named their freeze's. A lift a person approved names them in its own words (auditLabel).
 */
function byHand(entry: AuditEntryInfo): boolean {
  return entry.actor_kind === 'person' && entry.outcome === 'executed' && !isDecision(entry) && FREEZE_ROWS.has(entry.action_type)
}

/**
 * The words a row says after its label, read from its input, never from its description: a correction's reason ("Added
 * a correction window: payment-gateway outage"), and a person's own words on their freeze or lift (byHand), the note
 * they gave by hand or the reason they gave the chat's tool, which the tool keeps on the row's input as their note too
 * ("sam · Lifted a freeze: release is out"). The tool's own reason, where they gave none, isn't kept as theirs.
 *
 * Words that are empty after trimming are none, whichever row has them (wordsAfterLabel, which What changed's
 * corrections read theirs through too): null, and the row reads its label alone ("sam · Added a correction window",
 * "sam · Lifted a freeze"), never "{label}:" with nothing after it, nor its description (UX, R6 answers, and R7 answers
 * 4). Words with something in them read as each row has read them: a correction's reason as the API kept it, padding and
 * all; a person's note trimmed. Undefined when the row's input has no such words at all.
 */
function inputWords(entry: AuditEntryInfo): string | null | undefined {
  const input = entry.input_data
  const correction = CORRECTION_ROWS.has(entry.action_type)
  const words = correction ? input?.reason : byHand(entry) ? input?.note : undefined
  if (typeof words !== 'string') return undefined
  const kept = wordsAfterLabel(words)
  return kept == null || correction ? kept : kept.trim()
}

/**
 * A row the panel reads by its label alone, as the agent page reads it. Some say all their description does: a close
 * the agent only recorded, under record-only, which closed nothing ("Would have closed a freeze request"), and an SLO
 * created, by the gate or by accepting a proposal, which the row names, so it's on that SLO's panel alone ("Created an
 * SLO", "Accepted an SLO proposal"). A create that names no SLO made none (refused, failed or only recorded), and keeps
 * the description that says which; so does an accept from before accepts named their SLO, which is on each SLO's
 * panel of the service. A person's own freeze or lift (byHand) reads its label alone, "sam · Recorded a freeze", "sam ·
 * Lifted a freeze", by hand or through the chat's tools, whether or not it names its freeze's SLO (UX, pass P retake
 * rulings 1): a description by hand ("Manual freeze: checkout by sam", "Manual unfreeze: checkout by sam") only says
 * the service and the person again. Unless the person gave a reason: then their words follow the label, as a
 * correction's reason does (inputWords; UX, R6 answers, in place of the note staying unshown). The agent's own lift
 * (ownLift), done, only recorded, refused or lifting nothing, reads "Lifted a freeze" ("Would have lifted a freeze",
 * "Tried to lift a freeze"): its notice's "Its budget is back to 18.4% left." follows a title naming the service in
 * the bell, but here reads as this SLO's, though it's the service's least budget left, and the SLO the row names, its
 * freeze's, can have more.
 */
function saidByLabel(entry: AuditEntryInfo): boolean {
  if (CREATE_ROWS.has(entry.action_type)) return typeof entry.input_data?.slo_id === 'string'
  if (byHand(entry)) return true
  if (entry.action_type === 'lift_deployment_freeze') return ownLift(entry)
  return CLOSE_ROWS.has(entry.action_type) && entry.outcome === 'skipped'
}

/**
 * An audit row as the service page has it: who, then what they did ("Raised a burn-rate alert: …"). A row the agent
 * page has words of its own for (auditLabel) reads those, as that page's row does, since its description only says
 * them again after the label: a request closed and why ("Closed the freeze request: budget recovered"), and a lift
 * a person approved, by them. So does a row the agent page reads by its label alone (saidByLabel), and a person's
 * decision. A row with words in its input (inputWords) reads them after the label in place of its description: a
 * correction's reason ("Added a correction window: payment-gateway outage"), the panel showing only this SLO's, so
 * naming it again says nothing; and a person's own words on their freeze or lift ("Lifted a freeze: release is out").
 */
function AuditText({ entry }: { entry: AuditEntryInfo }) {
  const label = auditLabel(entry)
  // Its own words; for any other row auditLabel gives the API's label, which the row reads before its description
  const own = label && label !== entry.action_label ? label : null
  const words = entry.action_label ? inputWords(entry) : undefined
  const what = words ?? entry.description
  return (
    <>
      <b className="font-medium text-text">{entry.actor_label ?? entry.agent_id}</b> ·{' '}
      {/* A person's decision says it all in its label; its description only says it again. Words of only spaces are none */}
      {own ??
        (entry.action_label && (words === null || (!words && (isDecision(entry) || saidByLabel(entry))))
          ? entry.action_label
          : `${entry.action_label ? `${entry.action_label}: ` : ''}${what}`)}
    </>
  )
}

/**
 * What the agents did, from the selection's start to an hour after its end (or now, before that hour is
 * over): the audit log's rows for the chart's service (on an SLO's chart, those that name this SLO or none, and
 * on a service-wide SLO's the burn-rate alerts of its service's operation SLOs too), oldest first. The burn-rate
 * alerts raised before the selection and still in their long windows at its start come first, newest first, one for
 * each window, each with a line saying so, since none is raised again inside its window. `keptFrom` is where the audit
 * log starts, when it doesn't reach back to
 * the selection. With no rows, a line says nothing was recorded for this SLO (on a service's chart, for the
 * service, as the list then holds its every row), over the span, or under the line saying older activity isn't
 * kept, from where the log starts: to its end, or to now while the hour after hasn't ended, as the span line
 * reads. With more rows in the span than the 100 read, the list ends
 * saying it stops there, and that only a later start shows what came after where one lists the first row left out
 * (`later`): the 100 are the oldest from the span's start, so a shorter span with the same start shows the same rows.
 */
export function Activity({
  activity,
  unit,
  service,
  keptFrom,
  later,
}: {
  activity: DrillActivity
  unit: SelectionUnit
  service: string
  keptFrom: string | null | undefined
  /** A later start on the chart lists the first row the list leaves out (laterStartLists). */
  later: boolean
}) {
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

  // The audit log may not reach back to the selection's start: where it starts, when that's later
  const keptAt = keptFrom ? Date.parse(keptFrom) : null
  const late = keptAt != null && keptAt > activity.from ? keptAt : null
  const notKept = late == null ? null : late >= end ? olderActivityNone(unit) : olderActivityFrom(clockText(late, { withDate: true }))
  const alerts = activity.earlierAlerts
  const empty = alerts.length === 0 && activity.rows.length === 0
  // The log has rows in the span past the 100 read, each one listed: the list ends saying it stops there
  const stops = activity.more ? activityStops(ACTIVITY_LIMIT, unit, later) : null
  // With no rows, a line says so: over the span, or over the part of it the log keeps, when it keeps any. On an SLO's
  // chart it names this SLO, on a service's the service
  const nothingFrom = !empty ? null : late == null ? activity.from : late < end ? late : null
  const [nothingFromText, nothingToText] = spanEnds(nothingFrom ?? activity.from, end)
  const of = activity.forSlo ? THIS_SLO : service

  return (
    <DrillSection title={AGENTS_HEADING} description={description}>
      {notKept && <EmptyLine className={empty && nothingFrom == null ? undefined : 'mb-1'}>{notKept}</EmptyLine>}
      {nothingFrom != null && (
        <EmptyLine>{toNow ? nothingRecordedToNow(of, nothingFromText) : nothingRecorded(of, nothingFromText, nothingToText)}</EmptyLine>
      )}
      {!empty && (
        <TimedList>
          {/* Each alert raised before it still covering its start, newest first: the alert table's long windows (1 h, 6 h,
              24 h, 72 h) are whole hours, so each has its length in words */}
          {alerts.map(alert => {
            const alertWindow = lengthWords(alert.hours * HOUR)
            return (
              <TimedRow key={`before-${alert.entry.id}`} time={time(alert.entry.timestamp)} dateTime={alert.entry.timestamp}>
                <AuditText entry={alert.entry} />
                {alertWindow && <span className="mt-0.5 block text-xs text-text-3">{raisedBefore(unit, alertWindow)}</span>}
              </TimedRow>
            )
          })}
          {activity.rows.map(entry => (
            <TimedRow key={entry.id} time={time(entry.timestamp)} dateTime={entry.timestamp}>
              <AuditText entry={entry} />
            </TimedRow>
          ))}
        </TimedList>
      )}
      {stops && <EmptyLine className="mt-1.5">{stops}</EmptyLine>}
    </DrillSection>
  )
}

/**
 * What changed, from an hour before the selection to its end (or now, while its last bucket is still filling
 * up): deploys of the chart's service, and on an SLO's chart the SLO's corrections that overlap it, in time
 * order. With no deploys, a line says so above any corrections.
 */
export function Changes({ changes, unit }: { changes: DrillChanges; unit: SelectionUnit }) {
  const now = Date.now()
  const toNow = changes.to > now
  const end = toNow ? now : changes.to
  const [fromText, toText] = spanEnds(changes.from, end)
  const description = toNow ? changesSpanToNow(fromText, unit) : changesSpan(fromText, toText, unit)
  const selectionFrom = changes.from + HOUR
  const dated = spansDays(changes.from, end)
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
      {!changes.hasDeploys && (
        <EmptyLine className={changes.rows.length ? 'mb-1' : undefined}>{toNow ? noDeploysToNow(fromText) : noDeploys(fromText, toText)}</EmptyLine>
      )}
      {changes.rows.length > 0 && (
        <TimedList>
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
                {/* Its end against its own start, as every span's (spanEnds): 24 h or more by the clock, or covering a whole local day, dated; otherwise dated only on a later local day, "00:00" at midnight */}
                {correctionUntil(spanEnds(row.at, row.end)[1], row.reason)}
              </TimedRow>
            ),
          )}
        </TimedList>
      )}
    </DrillSection>
  )
}
