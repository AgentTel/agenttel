/**
 * The Report's sentences, from GET /api/report, GET /api/audit/summary and
 * GET /api/deployments. Pure, so each rule is tested on its own; the page only lays
 * them out. Status words come from the API, never from here.
 *
 *   report.summary ─▶ verdict + tally ("3 of 5 measured SLOs met their target")
 *   report.slos/services/summary ─▶ Needs you (as of now)
 *   audit summary + report.summary.proposals + deploys ─▶ What the agents did
 */
import { LATENCY_WAIT_HOURS } from '@/api/client'
import type {
  AuditSummary,
  AuditSummaryGroup,
  Deployment,
  ReportNote,
  ReportResponse,
  ReportService,
  ReportSlo,
  ServiceInfo,
  SloInfo,
} from '@/api/client'
import { formatBudgetLeft, formatCount, formatDataSpan, formatMs, formatObjective, formatPercent, formatTarget, formatThreshold, measuredOver } from '@/lib/format'
import { previewStatementShort } from '@/components/slo/sloForm'
import { noDataText, stoppedServing } from '@/components/slo/sloText'

const HOUR_MS = 3_600_000

// ─── Names and dates ───

/** "checkout · POST /payments", or "checkout" for a service-wide SLO. */
export function sloName(slo: Pick<ReportSlo, 'service' | 'operation'>): string {
  return slo.operation ? `${slo.service} · ${slo.operation}` : slo.service
}

type Definition = Pick<ReportSlo, 'target' | 'objective' | 'threshold_ms'>

/** "99% < 300 ms". */
function latencyTarget(slo: Definition): string {
  return `${formatObjective(slo.objective)} < ${formatThreshold(slo.threshold_ms ?? slo.target)}`
}

/** "Availability, 99.90%" or "Latency, 99% < 300 ms". */
export function sloKind(slo: Pick<ReportSlo, 'type'> & Definition): string {
  return slo.type === 'availability'
    ? `Availability, ${formatTarget('availability', slo.target)}`
    : `Latency, ${latencyTarget(slo)}`
}

const UTC_DAY = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', timeZone: 'UTC' })
const UTC_DAY_YEAR = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })

/** A report day (YYYY-MM-DD, UTC) as "20 Oct". */
export function dayLabel(day: string): string {
  return UTC_DAY.format(new Date(`${day}T00:00:00Z`))
}

/** The range as its UTC days: "20 Oct – 27 Oct 2026", or one day alone. `to` is exclusive. */
export function spanLabel(fromIso: string, toIso: string): string {
  const from = new Date(fromIso)
  const last = new Date(new Date(toIso).getTime() - 1)
  const first = UTC_DAY.format(from)
  const end = UTC_DAY_YEAR.format(last)
  return first === UTC_DAY.format(last) ? end : `${first} – ${end}`
}

const UTC_TIME = new Intl.DateTimeFormat('en-GB', { hour: '2-digit', minute: '2-digit', hour12: false, timeZone: 'UTC' })

/**
 * "24 Oct, 18:02", or "24 Oct": the Report counts UTC days, so its times are UTC
 * too, and absolute, so a printed or exported copy stays true.
 */
export function when(iso: string, withTime = true): string {
  const d = new Date(iso)
  return withTime ? `${UTC_DAY.format(d)}, ${UTC_TIME.format(d)}` : UTC_DAY.format(d)
}

/**
 * "Based on 5 d 13 h of data, since 22 Oct": shown when the store's history starts inside
 * the range. A range wholly before the history (covered_from at `to`) has no data at all;
 * `firstData` (the earliest service's first span, now) says when it began.
 */
export function coverageText(
  report: Pick<ReportResponse, 'covered_from' | 'to'>,
  firstData?: string | null,
): { text: string; why: string } | null {
  if (!report.covered_from) return null
  const hours = (Date.parse(report.to) - Date.parse(report.covered_from)) / HOUR_MS
  if (hours <= 0) {
    return {
      text: firstData ? `No data in this range: the first arrived ${when(firstData, false)}` : 'No data in this range',
      why: 'The telemetry store has nothing from before its history starts, so nothing in this range is measured.',
    }
  }
  const since = when(report.covered_from, false)
  return {
    text: `Based on ${formatDataSpan(hours)} of data, since ${since}`,
    why: `The store had no data before ${since}, so the days before it show no data and don't count.`,
  }
}

function plural(n: number, noun: string): string {
  return `${formatCount(n)} ${noun}${n === 1 ? '' : 's'}`
}

function times(n: number): string {
  return n === 1 ? 'once' : n === 2 ? 'twice' : `${n} times`
}

/** "a, b and c"; past `max`, "a, b and 3 more". */
export function listOf(items: string[], max = 3, total = items.length): string {
  const shown = items.slice(0, max)
  const more = total - shown.length
  if (more > 0) return `${shown.join(', ')} and ${more} more`
  if (shown.length <= 1) return shown[0] ?? ''
  return `${shown.slice(0, -1).join(', ')} and ${shown[shown.length - 1]}`
}

// ─── One SLO's row ───

/** What the SLO did over the range: "99.87%" or "97.80% under 300 ms · p99 455 ms". */
export function resultValue(slo: ReportSlo): string {
  if (slo.type === 'availability') return slo.sli == null ? '' : formatPercent(slo.sli)
  const share = slo.sli == null ? null : `${formatPercent(slo.sli)} under ${formatThreshold(slo.threshold_ms ?? slo.target)}`
  const p99 = slo.p99_ms == null ? null : `p99 ${formatMs(slo.p99_ms)}`
  return [share, p99].filter(Boolean).join(' · ')
}

export const NEEDS_OPERATION = 'needs an operation'

/** A latency SLO saved on a whole service: not measured, however much traffic it sees. */
export function rowNeedsOperation(slo: Pick<ReportSlo, 'unmeasurable_reason' | 'status_reason'>): boolean {
  return slo.unmeasurable_reason === 'needs_operation' || slo.status_reason === 'needs_operation'
}

/** The note under a row, in words. */
export function noteText(note: ReportNote | null, slo: Pick<ReportSlo, 'type' | 'window_days' | 'objective' | 'target'>): string | null {
  if (!note) return null
  const at = note.at
  switch (note.code) {
    case 'alert_firing':
      return 'a burn alert is firing'
    case 'first_span_after_range':
      return at ? `first span ${when(at, false)}, after this range` : 'first span after this range'
    case 'needs_operation':
      return NEEDS_OPERATION
    case 'no_requests_since':
      return at ? `no requests since ${when(at)}` : 'no requests in this range'
    case 'target_changed': {
      const date = at ? ` on ${when(at, false)}` : ''
      const was = slo.type === 'availability'
        ? (note.previous_target != null ? formatTarget('availability', note.previous_target) : null)
        : (note.previous_target != null || note.previous_objective != null
          ? previewStatementShort('latency', note.previous_target ?? slo.target, note.previous_objective ?? slo.objective)
          : null)
      const from = was ? ` from ${was}` : ''
      const window = note.previous_window_days != null ? `, window from ${note.previous_window_days} days` : ''
      return `target changed${date}${from}${window}`
    }
    case 'window_changed':
      return `window changed${at ? ` on ${when(at, false)}` : ''}${note.previous_window_days != null ? ` from ${note.previous_window_days} days` : ''}`
    case 'first_span':
      return at ? `first span ${when(at)}` : 'first span in this range'
    case 'no_requests_after':
      return at ? `no requests after ${when(at, false)}` : 'no requests near the end of this range'
    case 'created_in_range':
      return at ? `created ${when(at, false)}` : 'created in this range'
  }
}

/**
 * A row's note. Traffic may be flowing on a row that needs an operation, so it never reads "no requests".
 * Nor on one whose operation stopped serving: its outgoing calls go on, so it says it served none.
 */
export function rowNote(slo: ReportSlo): string | null {
  if (slo.note?.code === 'no_requests_since') {
    if (rowNeedsOperation(slo)) return NEEDS_OPERATION
    // Its last span before the range is one of its calls, not a request it served, so no date
    if (stoppedServing(slo.status_reason)) return 'no requests served in this range'
  }
  return noteText(slo.note, slo)
}

/** The budget cell's words for a row with no budget, as the SLO list has them, when nothing called it isn't why. */
export function rowNoDataText(slo: Pick<ReportSlo, 'unmeasurable_reason' | 'status_reason'>): string | undefined {
  return noDataText({ unmeasurable_reason: slo.unmeasurable_reason, budget_status_reason: slo.status_reason })
}

/**
 * The line under a row's status now. Once its operation has served nothing for a day while its outgoing
 * calls go on, "no requests served since 24 Oct, 18:00", the end of the last hour it served, in UTC like
 * the Report's other times, or "no requests served" when the store can't say when; else, once nothing at
 * all has come for a day, its last span.
 */
export function statusNowNote(slo: Pick<ReportSlo, 'stopped_serving' | 'last_served' | 'quiet_since'>): string | null {
  if (slo.stopped_serving) return slo.last_served ? `no requests served since ${when(slo.last_served)}` : 'no requests served'
  return slo.quiet_since ? `no requests since ${when(slo.quiet_since)}` : null
}

/** "Removed 28 Oct", under the name of an SLO removed since the range began. */
export function removedText(slo: Pick<ReportSlo, 'removed_at'>): string | null {
  return slo.removed_at ? `Removed ${when(slo.removed_at, false)}` : null
}

/**
 * What the SLO did over the range, saying where the numbers stop when it was removed inside it.
 * Only the day: a row stops at the last whole bucket before the removal.
 */
export function resultOverRange(slo: ReportSlo, to: string): string {
  const value = resultValue(slo)
  if (!slo.removed_at || Date.parse(slo.removed_at) >= Date.parse(to)) return value
  const upTo = `up to ${when(slo.removed_at, false)}`
  return value ? `${value}, ${upTo}` : upTo
}

// ─── Verdict and tally ───

export type Tone = 'bad' | 'warn'
export interface Part {
  text: string
  tone?: Tone
  /** Set in bold. */
  strong?: boolean
}

function missedPhrase(slo: ReportSlo): Part[] {
  const target = slo.type === 'availability' ? formatTarget('availability', slo.target) : latencyTarget(slo)
  const measured = slo.sli == null ? null : formatPercent(slo.sli)
  return [
    { text: sloName(slo), tone: 'bad' },
    { text: ` missed ${target}${measured ? ` (${measured})` : ''}` },
  ]
}

/** What the install has now, beyond the range: for "nothing yet" against "nothing in this range". */
export interface NowFacts {
  /** The earliest SLO's created_at, now; null when there are none; undefined while unknown. */
  firstSloAt?: string | null
  /** The earliest service's first span, now; null when there are none; undefined while unknown. */
  firstDataAt?: string | null
}

/**
 * The headline, from SLOs over the range: met of measured, naming what missed.
 * "No SLOs yet" is about the install now; a range from before its first SLO says so.
 */
export function verdict(report: ReportResponse, now: NowFacts = {}): Part[] {
  const { summary } = report
  const measured = summary.met + summary.missed
  if (summary.slos === 0) {
    if (now.firstSloAt) {
      return [{ text: `No SLOs existed by ${when(lastInstant(report), false)}. The first was created ${when(now.firstSloAt, false)}.` }]
    }
    return [{ text: 'No SLOs to report on yet.' }]
  }
  if (measured === 0) {
    const warming = summary.not_counted.filter(n => n.reason === 'warming_up').length
    // A row that needs an operation isn't quiet: its own cells say why
    const unmeasured = new Set(report.slos.filter(rowNeedsOperation).map(s => s.slo_id))
    const quiet = summary.not_counted.filter(n => n.reason !== 'warming_up' && !unmeasured.has(n.slo_id)).length
    const why = [
      warming ? `${formatCount(warming)} ${warming === 1 ? 'is' : 'are'} warming up` : '',
      quiet ? `${formatCount(quiet)} had no requests` : '',
    ].filter(Boolean).join(' and ')
    const subject = summary.slos === 1 ? 'The one SLO' : `None of the ${plural(summary.slos, 'SLO')}`
    return [{ text: `${subject} could${summary.slos === 1 ? ' not' : ''} be measured over this range${why ? `: ${why}` : ''}.` }]
  }
  if (summary.missed === 0) {
    const all = measured === 1 ? 'The one measured SLO met its target.'
      : measured === 2 ? 'Both measured SLOs met their target.'
        : `All ${formatCount(measured)} measured SLOs met their target.`
    return [{ text: all }]
  }
  const missed = report.slos.filter(s => s.result === 'missed')
  const lead = measured === 1
    ? 'The one measured SLO missed its target: '
    : `${formatCount(summary.met)} of ${formatCount(measured)} measured SLOs met their target. `
  const parts: Part[] = [{ text: lead }]
  const named = missed.slice(0, 3)
  named.forEach((slo, i) => {
    if (i > 0) parts.push({ text: i === named.length - 1 && missed.length <= 3 ? ', and ' : ', ' })
    parts.push(...missedPhrase(slo))
  })
  if (missed.length > 3) parts.push({ text: `, and ${formatCount(missed.length - 3)} more` })
  parts.push({ text: '.' })
  return parts
}

/** The last instant the range covers (`to` is exclusive), for "by 25 Oct". */
function lastInstant(report: Pick<ReportResponse, 'to'>): string {
  return new Date(Date.parse(report.to) - 1).toISOString()
}

export interface TallyItem {
  count: number
  label: string
}

/** The line under the verdict: met, missed, not counted (and why), services, decisions waiting. */
export function tally(report: ReportResponse): TallyItem[] {
  const { summary } = report
  const warming = summary.not_counted.filter(n => n.reason === 'warming_up').length
  const quiet = summary.not_counted.length - warming
  const reasons = [warming ? 'warming up' : '', quiet ? 'no data' : ''].filter(Boolean).join(', ')
  const items: TallyItem[] = [
    { count: summary.met, label: 'met' },
    { count: summary.missed, label: 'missed' },
  ]
  if (summary.not_counted.length) items.push({ count: summary.not_counted.length, label: `not counted (${reasons})` })
  items.push({ count: report.services.length, label: report.services.length === 1 ? 'service' : 'services' })
  const waiting = summary.pending_proposals + summary.pending_approvals
  items.push({ count: waiting, label: waiting === 1 ? 'decision waiting' : 'decisions waiting' })
  return items
}

// ─── Needs you ───

export interface NeedsItem {
  key: string
  count: number
  tone?: Tone
  parts: Part[]
  link: { to: string; label: string }
}

/** "failing 0.64%": the last hour's error rate, from the burn rate and the target. */
function failing(slo: ReportSlo): string | null {
  if (slo.type !== 'availability' || slo.burn_rate_now == null || slo.burn_rate_now <= 0) return null
  return `failing ${formatPercent(slo.burn_rate_now * (1 - slo.target))}`
}

function stateDetail(slo: ReportSlo): string {
  const since = slo.status_since ? ` since ${when(slo.status_since)}` : ''
  if (slo.type === 'latency' && slo.sli_now != null) {
    return `${formatPercent(slo.sli_now)} of requests under ${formatThreshold(slo.threshold_ms ?? slo.target)} against ${formatObjective(slo.objective)}${since}`
  }
  // With the span that budget covers when it's less than the SLO's window, as the agents' messages give it
  const measured = slo.budget_left_now != null ? measuredOver(slo.budget_covered_from, slo.window_days) : ''
  return [`${formatBudgetLeft(slo.budget_left_now)} of its budget left${measured}`, failing(slo)].filter(Boolean).join(', ') + since
}

/** The same detail for an SLO the range left out (created after it), from the SLO list now. */
function stateDetailNow(slo: SloInfo): string {
  const since = slo.budget_status_since ? ` since ${when(slo.budget_status_since)}` : ''
  if (slo.slo_type !== 'availability' && slo.budget_sli != null) {
    return `${formatPercent(slo.budget_sli)} of requests under ${formatThreshold(slo.threshold_ms ?? slo.target)} against ${formatObjective(slo.objective)}${since}`
  }
  const burning = slo.slo_type === 'availability' && slo.burn_rate != null && slo.burn_rate > 0 ? `failing ${formatPercent(slo.burn_rate * (1 - slo.target))}` : null
  const measured = slo.budget_remaining != null ? measuredOver(slo.budget_covered_from, slo.window_days) : ''
  return [`${formatBudgetLeft(slo.budget_remaining)} of its budget left${measured}`, burning].filter(Boolean).join(', ') + since
}

/** The lists as of now, beyond the range: SLOs created and services first seen after it. */
export interface NowLists {
  slos?: SloInfo[]
  services?: ServiceInfo[]
}

/**
 * What needs someone now: each row says what and links to where you act. Every
 * SLO and service counts, not only those the range covers: a past range leaves out
 * what came after it, but "as of now" doesn't.
 */
export function needsYou(report: ReportResponse, now: NowLists = {}): NeedsItem[] {
  const items: NeedsItem[] = []
  const { summary } = report

  if (summary.pending_proposals > 0) {
    const subjects = summary.pending_proposal_subjects
    const names = [...new Set(subjects.map(s => sloName(s)))]
    const n = summary.pending_proposals
    items.push({
      key: 'proposals',
      count: n,
      parts: [
        { text: `${n === 1 ? 'SLO proposal is' : 'SLO proposals are'} waiting`, strong: true },
        ...(names.length ? [{ text: ` for ${listOf(names)}` }] : []),
      ],
      link: { to: '/decisions', label: 'Open Decisions' },
    })
  }
  if (summary.pending_approvals > 0) {
    const n = summary.pending_approvals
    items.push({
      key: 'approvals',
      count: n,
      parts: [{ text: `${n === 1 ? 'agent request is' : 'agent requests are'} waiting for your answer`, strong: true }],
      link: { to: '/decisions', label: 'Open Decisions' },
    })
  }

  // Breached, then at risk: the report's SLOs with its detail, plus any the range left out
  const inReport = new Map(report.slos.map(s => [s.slo_id, s]))
  const later = (now.slos ?? []).filter(s => !inReport.has(s.id))
  for (const status of ['breached', 'at_risk'] as const) {
    const word = status === 'breached' ? 'breached' : 'at risk'
    const rows: { id: string; service: string; name: string; detail: string }[] = [
      ...report.slos.filter(s => s.status_now === status).map(s => ({ id: s.slo_id, service: s.service, name: sloName(s), detail: stateDetail(s) })),
      ...later.filter(s => s.budget_status === status).map(s => ({
        id: s.id,
        service: s.service_name,
        name: sloName({ service: s.service_name, operation: s.operation_name }),
        detail: stateDetailNow(s),
      })),
    ]
    for (const row of rows) {
      items.push({
        key: `${status}:${row.id}`,
        count: 1,
        tone: status === 'breached' ? 'bad' : 'warn',
        parts: [{ text: `${row.name} is ${word}:`, strong: true }, { text: ` ${row.detail}` }],
        link: status === 'breached'
          ? { to: `/slos/${encodeURIComponent(row.id)}`, label: 'Open the SLO' }
          : { to: `/services/${encodeURIComponent(row.service)}`, label: `Open ${row.service}` },
      })
    }
  }

  for (const svc of report.services.filter(s => s.quiet_since)) {
    const hasSlos = Object.values(svc.slo_counts).some(n => (n ?? 0) > 0)
    items.push({
      key: `quiet:${svc.name}`,
      count: 1,
      parts: [
        { text: `${svc.name} has sent nothing since ${when(svc.quiet_since!)}.`, strong: true },
        { text: hasSlos ? ' If it was retired, remove it and its SLO' : ' If it was retired, remove it' },
      ],
      link: { to: `/services/${encodeURIComponent(svc.name)}`, label: `Open ${svc.name}` },
    })
  }
  // Services with no SLO and nothing proposed: from the list now when it's loaded
  const quiet = new Set(report.services.filter(s => s.quiet_since).map(s => s.name))
  const services: { name: string; status?: string; pending_proposals?: number }[] = now.services ?? report.services
  for (const svc of services.filter(s => s.status === 'no_slo' && !s.pending_proposals && !quiet.has(s.name))) {
    items.push({
      key: `no_slo:${svc.name}`,
      count: 1,
      parts: [{ text: `${svc.name} has no SLO`, strong: true }],
      link: { to: `/services/${encodeURIComponent(svc.name)}`, label: `Open ${svc.name}` },
    })
  }
  return items
}

// ─── Services ───

/** "1 missed · 1 met", "1 warming up", "No SLO · 2 proposals". */
export function serviceSlos(svc: ReportService): string {
  const r = svc.slo_results
  const parts = [
    r.missed ? `${r.missed} missed` : '',
    r.met ? `${r.met} met` : '',
    r.warming_up ? `${r.warming_up} warming up` : '',
    r.no_data ? `${r.no_data} no data` : '',
  ].filter(Boolean)
  if (parts.length) return parts.join(' · ')
  if (svc.status === 'no_slo') {
    return svc.pending_proposals ? `No SLO · ${plural(svc.pending_proposals, 'proposal')}` : 'No SLO'
  }
  return 'None in this range'
}

// ─── What the agents did ───

/** Each action type's sentence for a count. Labels are singular English, so plurals are keyed on types. */
const COUNTED: Record<string, (n: number) => string> = {
  propose_slo: n => `Proposed ${plural(n, 'SLO')}`,
  skip_slo_proposal: n => (n === 1 ? 'Skipped proposing an SLO' : `Skipped proposing ${plural(n, 'SLO')}`),
  create_slo: n => `Created ${plural(n, 'SLO')}`,
  adjust_slo_target: n => `Changed ${plural(n, 'SLO target')}`,
  slo_target_edited: n => `Changed ${plural(n, 'SLO target')}`,
  burn_rate_alert: n => `Raised ${plural(n, 'burn alert')}`,
  burn_rate_alert_cleared: n => `Cleared ${plural(n, 'burn alert')}`,
  slo_risk_warning: n => `Warned ${times(n)} that an SLO is at risk`,
  recommend_target_adjustment: n => `Recommended ${plural(n, 'new SLO target')}`,
  incident_budget_impact: n => `Measured the budget impact of ${plural(n, 'incident')}`,
  budget_warning: n => `Raised ${plural(n, 'budget warning')}`,
  enforce_deployment_freeze: n => `Recorded ${plural(n, 'freeze')}`,
  enforce_deploy_freeze: n => `Recorded ${plural(n, 'freeze')}`,
  lift_deployment_freeze: n => `Lifted ${plural(n, 'freeze')}`,
  lift_deploy_freeze: n => `Lifted ${plural(n, 'freeze')}`,
  override_deployment_freeze: n => `Overrode ${plural(n, 'freeze')}`,
  recommend_budget_reallocation: n => `Recommended moving error budget ${times(n)}`,
  custom_alert: n => `Raised ${plural(n, 'alert')}`,
  alert_oncall: n => `Alerted on-call ${times(n)}`,
  accept_slo_proposal: n => `Accepted ${plural(n, 'SLO proposal')}`,
  dismiss_slo_proposal: n => `Dismissed ${plural(n, 'SLO proposal')}`,
  snooze_slo_proposal: n => `Snoozed ${plural(n, 'SLO proposal')}`,
  update_agent_settings: n => `Changed agent settings ${times(n)}`,
  correction_window_created: n => `Added ${plural(n, 'correction')}`,
  correction_window_removed: n => `Removed ${plural(n, 'correction')}`,
  cardinality_warning: n => `Warned about too many operations ${times(n)}`,
}

/**
 * The latency SLOs that wait (a group's latency_wait): recorded as skips, but not skipped. The API's group holds
 * only the operations still waiting at the range's end, so with none still waiting there is no group and no line.
 * `live`: the range ends now. A range that ended before now says they were waiting at its end, as the Proposed
 * line says "N still waiting" rather than "N are waiting" (proposalSentence).
 */
function latencyWaits(n: number, live: boolean): string {
  const which = plural(n, 'latency SLO')
  const who = n === 1 ? 'it' : 'each'
  return live
    ? `Waiting to propose ${which} until ${who} has ${LATENCY_WAIT_HOURS} hours with requests`
    : `Waiting at the end of this range to propose ${which} until ${who} had ${LATENCY_WAIT_HOURS} hours with requests`
}

/**
 * The availability SLOs that wait (a group's availability_wait) for their requests to settle a target the operation
 * can keep, as latencyWaits says the latency ones. How many requests each needs differs, so the line says what for,
 * and the SLO agent's Activity says how many.
 */
function availabilityWaits(n: number, live: boolean): string {
  const which = plural(n, 'availability SLO')
  const who = n === 1 ? 'it' : 'each'
  return live
    ? `Waiting to propose ${which} until ${who} has enough requests to set a target`
    : `Waiting at the end of this range to propose ${which} until ${who} had enough requests to set a target`
}

/**
 * How many SLOs a wait line says (latency or availability): one an operation (its subjects; its rows if none names one), as an
 * operation that keeps waiting is recorded again a week later (the SLO agent's recommendation_repeat_hours). A
 * wait isn't gated by policy, so the ones only recorded under record-only (outcomes.skipped) wait too.
 */
function waitCount(g: AuditSummaryGroup): number {
  return g.subjects_total || g.count + skippedOf(g)
}

/** The action each agent is judged by: a line says "Raised no burn alerts" when it has none. */
const HEADLINE: Record<string, { types: string[]; none: string }> = {
  'slo-agent': { types: ['burn_rate_alert'], none: 'Raised no burn alerts' },
  'error-budget-agent': { types: ['budget_warning'], none: 'Raised no budget warnings' },
}

export interface DidLine {
  key: string
  who: string
  /** The agent isn't running now, so "Raised no …" doesn't imply it was watching. */
  paused?: boolean
  parts: Part[]
}

/** Actions an agent on "Off: record only" would have taken. */
function skippedOf(g: AuditSummaryGroup): number {
  return g.outcomes.skipped ?? 0
}

/** The irregular verbs in COUNTED: after "would have" they take a different form. */
const PARTICIPLE: Record<string, string> = { overrode: 'overridden' }

/** "Would have recorded 1 freeze": a record-only group, never counted as an action taken. */
function wouldHave(g: AuditSummaryGroup): string {
  const n = skippedOf(g)
  const say = g.action_types.map(t => COUNTED[t]).find(Boolean)
  if (say) {
    const sentence = say(n)
    const verb = sentence.split(' ', 1)[0]!.toLowerCase()
    return `Would have ${PARTICIPLE[verb] ?? verb}${sentence.slice(verb.length)}`
  }
  return n === 1 ? g.action_label : `${g.action_label} · ${times(n)}`
}

/** What an agent asks before it acts, as "to <verb>": keyed on action types, since labels are past tense. */
const ASKED_TO: Record<string, string> = {
  propose_slo: 'add an SLO',
  create_slo: 'create an SLO',
  adjust_slo_target: 'change an SLO target',
  recommend_target_adjustment: 'change an SLO target',
  burn_rate_alert: 'raise a burn alert',
  burn_rate_alert_cleared: 'clear a burn alert',
  slo_risk_warning: 'warn that an SLO is at risk',
  budget_warning: 'raise a budget warning',
  enforce_deployment_freeze: 'record a freeze',
  enforce_deploy_freeze: 'record a freeze',
  lift_deployment_freeze: 'lift a freeze',
  lift_deploy_freeze: 'lift a freeze',
  override_deployment_freeze: 'override a freeze',
  recommend_budget_reallocation: 'move error budget',
  custom_alert: 'raise an alert',
  alert_oncall: 'alert on-call',
}

/**
 * A group with requests but nothing carried out is what was asked, never an action
 * taken: "Asked you once to record a freeze", answered in groupDetail.
 */
function askedSentence(g: AuditSummaryGroup): string {
  const verb = g.action_types.map(t => ASKED_TO[t]).find(Boolean)
  const asked = g.approvals.asked
  return verb ? `Asked you ${times(asked)} to ${verb}` : `Asked you ${times(asked)} about "${g.action_label}"`
}

/** `live`: the range ends now (whatTheyDid). */
function groupSentence(g: AuditSummaryGroup, live: boolean): string {
  // The same under every policy: a wait isn't gated by policy, so never "Would have …"
  if (g.latency_wait) return latencyWaits(waitCount(g), live)
  if (g.availability_wait) return availabilityWaits(waitCount(g), live)
  const say = g.action_types.map(t => COUNTED[t]).find(Boolean)
  if (g.count === 0 && skippedOf(g) > 0) return wouldHave(g)
  if (g.count === 0 && g.approvals.asked > 0) return askedSentence(g)
  if (g.count === 0) return g.action_label
  if (say) return say(g.count)
  return g.count === 1 ? g.action_label : `${g.action_label} · ${times(g.count)}`
}

function groupDetail(g: AuditSummaryGroup): string {
  const bits: string[] = []
  const { asked, approved, rejected, waiting_now, closed } = g.approvals
  const answers = [
    approved ? `${formatCount(approved)} approved` : '',
    rejected ? `${formatCount(rejected)} rejected` : '',
    waiting_now ? `${formatCount(waiting_now)} waiting for you` : '',
    closed ? `${formatCount(closed)} closed` : '',
  ].filter(Boolean).join(', ')
  if (asked > 0 && g.count > 0) bits.push(`asked you ${times(asked)}${answers ? `: ${answers}` : ''}`)
  // Requests alone: the sentence already says what was asked
  else if (asked > 0 && answers) bits.push(answers)
  if (g.count === 0 && skippedOf(g) > 0 && !g.latency_wait && !g.availability_wait) bits.push('Off: record only')
  if (g.outcomes.failed) bits.push(`${g.outcomes.failed} failed`)
  if (g.outcomes.denied) bits.push(`${g.outcomes.denied} refused by policy`)
  const subjects = g.subjects.map(s => sloName(s))
  const where = subjects.length ? ` (${listOf(subjects, 5, Math.max(g.subjects_total, subjects.length))})` : ''
  return `${where}${bits.length ? ` · ${bits.join(' · ')}` : ''}`
}

function proposalSentence(report: ReportResponse, live: boolean): Part[] {
  const p = report.summary.proposals
  const after = [
    p.accepted ? (live ? `you accepted ${p.accepted}` : `${p.accepted} accepted since`) : '',
    p.waiting ? `${p.waiting} ${live ? (p.waiting === 1 ? 'is' : 'are') + ' waiting' : 'still waiting'}` : '',
    p.snoozed ? `${p.snoozed} snoozed` : '',
    p.dismissed ? `${p.dismissed} dismissed` : '',
  ].filter(Boolean)
  return [{ text: `Proposed ${plural(p.made, 'SLO')}`, strong: true }, ...(after.length ? [{ text: ` · ${after.join('; ')}` }] : [])]
}

/**
 * What the agents and people did in the range, in plain verbs. Agents in their
 * display order, then AgentTel itself, then people. `live`: the range ends now, so
 * "are waiting" is true of the range; otherwise the counts are as of now.
 */
export function whatTheyDid(
  report: ReportResponse,
  audit: AuditSummary | undefined,
  deploys: Deployment[] | undefined,
  live: boolean,
  deployLimit = 500,
  /** The deploys request failed: the line says so rather than leaving them out. */
  deploysFailed = false,
): DidLine[] {
  const lines: DidLine[] = []
  const groups = (audit?.data ?? []).filter(g => !g.routine)
  const agents = audit?.meta.agents ?? []

  for (const agent of agents) {
    const own = groups.filter(g => g.actor_kind === 'agent' && g.actor === agent.actor)
    const paused = !agent.running
    for (const g of own) {
      // A record-only group keeps its would-have line: proposalSentence is for proposals made
      const proposes = g.action_types.includes('propose_slo') && skippedOf(g) === 0
      lines.push({
        key: `${agent.actor}:${g.action_label}`,
        who: agent.actor_label,
        paused,
        parts: proposes && report.summary.proposals.made > 0
          ? proposalSentence(report, live)
          : [{ text: groupSentence(g, live), strong: true }, { text: groupDetail(g) }],
      })
    }
    // Proposals the audit didn't group (made through the API) still count
    if (!own.some(g => g.action_types.includes('propose_slo') && skippedOf(g) === 0) && agent.actor === 'slo-agent' && report.summary.proposals.made > 0) {
      lines.push({ key: `${agent.actor}:proposals`, who: agent.actor_label, paused, parts: proposalSentence(report, live) })
    }
    const headline = HEADLINE[agent.actor]
    if (headline && !own.some(g => g.count > 0 && g.action_types.some(t => headline.types.includes(t)))) {
      lines.push({ key: `${agent.actor}:none`, who: agent.actor_label, paused, parts: [{ text: headline.none, strong: true }] })
    }
  }

  // Agents no longer registered, and AgentTel's own rows
  const known = new Set(agents.map(a => a.actor))
  for (const g of groups.filter(g => g.actor_kind === 'agent' && !known.has(g.actor))) {
    lines.push({ key: `${g.actor}:${g.action_label}`, who: g.actor_label, parts: [{ text: groupSentence(g, live), strong: true }, { text: groupDetail(g) }] })
  }

  const platform = platformLine(report, deploys, deployLimit, deploysFailed)
  if (platform) lines.push(platform)

  const people = groups.filter(g => g.actor_kind === 'person')
  const several = new Set(people.map(g => g.actor)).size > 1
  for (const g of people) {
    lines.push({
      key: `person:${g.actor}:${g.action_label}`,
      who: 'People',
      parts: [{ text: groupSentence(g, live), strong: true }, { text: `${groupDetail(g)}${several ? ` · by ${g.actor_label}` : ''}` }],
    })
  }
  return lines
}

/** AgentTel's line: new services, deploys, and services that went quiet in the range. */
function platformLine(report: ReportResponse, deploys: Deployment[] | undefined, deployLimit: number, deploysFailed: boolean): DidLine | null {
  const from = Date.parse(report.from)
  const to = Date.parse(report.to)
  const inRange = (iso: string | null) => iso != null && Date.parse(iso) >= from && Date.parse(iso) < to
  const parts: Part[] = []
  const add = (strong: string, rest = '') => {
    if (parts.length) parts.push({ text: ', and ' })
    parts.push({ text: strong, strong: true })
    if (rest) parts.push({ text: rest })
  }

  const fresh = report.services.filter(s => inRange(s.first_seen)).map(s => s.name)
  if (fresh.length) add(`Saw ${plural(fresh.length, 'new service')}`, ` (${listOf(fresh)})`)
  if (deploys?.length) {
    const many = deploys.length >= deployLimit
    const named = deploys.map(d => `${d.service} ${d.version}`)
    add(many ? `${deployLimit}+ deploys` : plural(deploys.length, 'deploy'), many ? '' : ` (${listOf(named)})`)
  }
  for (const svc of report.services.filter(s => inRange(s.quiet_since))) {
    add(`${svc.name} went quiet`, ` on ${when(svc.quiet_since!, false)}`)
  }
  if (deploysFailed) {
    if (parts.length) parts.push({ text: '. ' })
    parts.push({ text: 'Deploys couldn’t load.', strong: true })
  }
  if (!parts.length) return null
  return { key: 'agenttel', who: 'AgentTel', parts }
}

/** "4 routine entries left out": hourly reports and re-checks, one link from the audit log. */
export function routineLeftOut(audit: AuditSummary | undefined): number {
  return audit?.meta.routine_left_out ?? 0
}

/** Plain text of a sentence, for Markdown and screen readers. */
export function plain(parts: Part[]): string {
  return parts.map(p => p.text).join('')
}
