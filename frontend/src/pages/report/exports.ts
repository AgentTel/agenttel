/**
 * The Report's exports: a link that opens exactly this range, Markdown
 * for a doc or chat, and a CSV of SLO results. Names come from telemetry, so every
 * cell is escaped: Markdown can't be broken out of, and a spreadsheet won't run a
 * cell as a formula.
 */
import type { ReportResponse, ReportService, ReportSlo } from '@/api/client'
import { formatBudgetLeft, formatMs, formatPercent, formatRate, measuredOver } from '@/lib/format'
import { STATUS_LABEL } from '@/ui/status'
import {
  coverageText,
  NEEDS_OPERATION,
  plain,
  removedText,
  resultOverRange,
  rowNeedsOperation,
  rowNote,
  serviceSlos,
  sloKind,
  sloName,
  spanLabel,
  tally,
  verdict,
  type DidLine,
  type NeedsItem,
  type NowFacts,
} from './words'

/** A UTC midnight as a bare date ("2026-10-19"), which the API and the time control read as UTC. */
function pinned(iso: string): string {
  const d = new Date(iso)
  const midnight = d.getUTCHours() === 0 && d.getUTCMinutes() === 0 && d.getUTCSeconds() === 0 && d.getUTCMilliseconds() === 0
  return midnight ? d.toISOString().slice(0, 10) : iso
}

/**
 * The page's URL with the range pinned to what the report covered, so a forwarded
 * "Last 7 days" still shows the week the sender saw. Whole UTC days stay dates, so the
 * time control names them "Oct 19 – Oct 25 UTC" anywhere in the world.
 */
export function reportLink(origin: string, report: Pick<ReportResponse, 'from' | 'to'>): string {
  const sp = new URLSearchParams({ from: pinned(report.from), to: pinned(report.to) })
  return `${origin}/report?${sp.toString()}`
}

/** Text that reads as itself in Markdown, wherever it sits (a table cell included). */
export function mdEscape(text: string): string {
  return text.replace(/[\\`*_[\]{}()<>#+!|~]/g, ch => `\\${ch}`).replace(/\r?\n/g, ' ')
}

/**
 * What follows a row's budget left now, as its cell gives it: " (measured over 1.1 of 30 days)" while that budget
 * covers less than the SLO's window; nothing over the whole window, with no data, or while it warms up, where the
 * cell gives its hours instead.
 */
function budgetMeasured(s: ReportSlo): string {
  if (s.budget_left_now == null || s.status_now === 'no_data' || s.status_now === 'warming_up') return ''
  return measuredOver(s.budget_covered_from, s.window_days)
}

const RESULT_WORD = { met: 'Met', missed: 'Missed', warming_up: 'Not counted: warming up', no_data: 'Not counted: no data' } as const

function serviceRow(s: ReportService): string[] {
  return [
    s.name,
    STATUS_LABEL[s.status],
    serviceSlos(s),
    formatRate(s.requests_per_second),
    formatPercent(s.error_rate),
    formatMs(s.p99_ms),
  ]
}

/**
 * The page as Markdown: the verdict, Needs you, SLO results, services and what the
 * agents did. Days and times are UTC, as on the page.
 */
export function reportMarkdown(
  report: ReportResponse,
  needs: NeedsItem[],
  did: DidLine[],
  link: string,
  options: { now?: NowFacts; auditFailed?: boolean } = {},
): string {
  const e = mdEscape
  const row = (cells: string[]) => `| ${cells.map(e).join(' | ')} |`
  const lines: string[] = [`# Reliability report: ${e(spanLabel(report.from, report.to))} (UTC)`, '']
  const cov = coverageText(report, options.now?.firstDataAt)
  if (cov) lines.push(`_${e(cov.text)}_`, '')
  lines.push(`**${e(plain(verdict(report, options.now)))}**`, '')
  lines.push(tally(report).map(t => `${t.count} ${e(t.label)}`).join(' · '), '')

  lines.push('## Needs you (as of now)', '')
  if (needs.length) for (const n of needs) lines.push(`- ${e(plain(n.parts))}`)
  else lines.push('Nothing needs you right now.')
  lines.push('')

  if (report.slos.length) {
    lines.push('## SLO results', '', row(['SLO', 'Target', 'Over the range', 'Budget left now', 'Status now']), '| --- | --- | --- | --- | --- |')
    for (const s of report.slos) {
      const note = rowNote(s)
      const unmeasured = rowNeedsOperation(s) ? `No data · ${NEEDS_OPERATION}` : null
      lines.push(row([
        sloName(s),
        [sloKind(s), removedText(s)].filter(Boolean).join(' · '),
        [RESULT_WORD[s.result], resultOverRange(s, report.to), note].filter(Boolean).join(' · '),
        s.removed_at ? '—' : unmeasured ?? `${formatBudgetLeft(s.budget_left_now)}${budgetMeasured(s)}`,
        s.status_now ? unmeasured ?? STATUS_LABEL[s.status_now] : '—',
      ]))
    }
    lines.push('')
  }

  if (report.services.length) {
    lines.push('## Services', '', row(['Service', 'Status now', 'SLOs over the range', 'Requests/s', 'Errors', 'P99']), '| --- | --- | --- | ---: | ---: | ---: |')
    for (const s of report.services) lines.push(row(serviceRow(s)))
    lines.push('')
  }

  if (did.length || options.auditFailed) {
    lines.push('## What the agents did', '')
    if (options.auditFailed) lines.push('_The agents’ counts couldn’t load._')
    for (const d of did) lines.push(`- **${e(d.who)}:** ${e(plain(d.parts))}`)
    lines.push('')
  }

  lines.push(`[Open this report](${link.replace(/[()]/g, ch => encodeURIComponent(ch))})`)
  return lines.join('\n')
}

/**
 * A text cell a spreadsheet would run as a formula (=, +, -, @, tab, return first)
 * gets a leading apostrophe. Numbers stay numbers.
 */
export function csvSafe(value: string | number | null | undefined): string | number {
  if (value == null) return ''
  if (typeof value === 'number') return value
  return /^[=+\-@\t\r]/.test(value) ? `'${value}` : value
}

export const CSV_HEADERS = [
  'service', 'operation', 'type', 'target', 'objective', 'window_days', 'result', 'requests', 'errors', 'bad', 'sli',
  'p99_ms', 'budget_used_in_range', 'budget_left_now',
  'status_now', 'note', 'removed_at',
]

/** One row per SLO, with the API's own numbers (fractions as fractions), for a spreadsheet. */
export function csvRows(report: ReportResponse): (string | number)[][] {
  return report.slos.map(s => {
    // Not measured, however much traffic it sees: a 0 would say it had none
    const unmeasured = rowNeedsOperation(s)
    return [
      s.service, s.operation ?? '', s.type, s.target, s.objective, s.window_days, s.result, unmeasured ? '' : s.requests,
      s.errors ?? '', unmeasured ? '' : s.bad ?? '', s.sli ?? '', s.p99_ms ?? '',
      s.budget_used_in_range ?? '', s.budget_left_now ?? '', s.status_now ?? '', rowNote(s) ?? '',
      s.removed_at ?? '',
    ].map(csvSafe)
  })
}

/** slo-results-2026-10-20-to-2026-10-27 (UTC days; the end is the range's last day). */
export function csvFilename(report: Pick<ReportResponse, 'from' | 'to'>): string {
  const day = (ms: number) => new Date(ms).toISOString().slice(0, 10)
  return `slo-results-${day(Date.parse(report.from))}-to-${day(Date.parse(report.to) - 1)}`
}
