/**
 * The Report's exports (mock 8, E8): a link that opens exactly this range, Markdown
 * for a doc or chat, and a CSV of SLO results. Names come from telemetry, so every
 * cell is escaped: Markdown can't be broken out of, and a spreadsheet won't run a
 * cell as a formula.
 */
import type { ReportResponse, ReportService } from '@/api/client'
import { formatBudgetLeft, formatMs, formatPercent, formatRate } from '@/lib/format'
import { STATUS_LABEL } from '@/ui/status'
import {
  coverageText,
  noteText,
  plain,
  resultValue,
  serviceSlos,
  sloKind,
  sloName,
  spanLabel,
  tally,
  verdict,
  type DidLine,
  type NeedsItem,
} from './words'

/**
 * The page's URL with the range pinned to the instants the report covered, so a
 * forwarded "Last 7 days" still shows the week the sender saw.
 */
export function reportLink(origin: string, report: Pick<ReportResponse, 'from' | 'to'>): string {
  const sp = new URLSearchParams({ from: report.from, to: report.to })
  return `${origin}/report?${sp.toString()}`
}

/** Text that reads as itself in Markdown, wherever it sits (a table cell included). */
export function mdEscape(text: string): string {
  return text.replace(/[\\`*_[\]{}()<>#+!|~]/g, ch => `\\${ch}`).replace(/\r?\n/g, ' ')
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

/** The page as Markdown: the verdict, Needs you, SLO results, services and what the agents did. */
export function reportMarkdown(
  report: ReportResponse,
  needs: NeedsItem[],
  did: DidLine[],
  link: string,
): string {
  const e = mdEscape
  const row = (cells: string[]) => `| ${cells.map(e).join(' | ')} |`
  const lines: string[] = [`# Reliability report: ${e(spanLabel(report.from, report.to))}`, '']
  const cov = coverageText(report)
  if (cov) lines.push(`_${e(cov.text)}_`, '')
  lines.push(`**${e(plain(verdict(report)))}**`, '')
  lines.push(tally(report).map(t => `${t.count} ${e(t.label)}`).join(' · '), '')

  lines.push('## Needs you (as of now)', '')
  if (needs.length) for (const n of needs) lines.push(`- ${e(plain(n.parts))}`)
  else lines.push('Nothing needs you right now.')
  lines.push('')

  if (report.slos.length) {
    lines.push('## SLO results', '', row(['SLO', 'Target', 'Over the range', 'Budget left now', 'Status now']), '| --- | --- | --- | --- | --- |')
    for (const s of report.slos) {
      const note = noteText(s.note, s)
      lines.push(row([
        sloName(s),
        sloKind(s),
        [RESULT_WORD[s.result], resultValue(s), note].filter(Boolean).join(' · '),
        s.type === 'latency' ? '—' : formatBudgetLeft(s.budget_left_now),
        STATUS_LABEL[s.status_now],
      ]))
    }
    lines.push('')
  }

  if (report.services.length) {
    lines.push('## Services', '', row(['Service', 'Status now', 'SLOs over the range', 'Requests/s', 'Errors', 'P99']), '| --- | --- | --- | ---: | ---: | ---: |')
    for (const s of report.services) lines.push(row(serviceRow(s)))
    lines.push('')
  }

  if (did.length) {
    lines.push('## What the agents did', '')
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
  'service', 'operation', 'type', 'target', 'window_days', 'result', 'requests', 'errors', 'sli',
  'p99_ms', 'hours_over_target', 'hours_measured', 'budget_used_in_range', 'budget_left_now',
  'status_now', 'note',
]

/** One row per SLO, with the API's own numbers (fractions as fractions), for a spreadsheet. */
export function csvRows(report: ReportResponse): (string | number)[][] {
  return report.slos.map(s => [
    s.service, s.operation ?? '', s.type, s.target, s.window_days, s.result, s.requests,
    s.errors ?? '', s.sli ?? '', s.p99_ms ?? '', s.hours_over_target ?? '', s.hours_measured ?? '',
    s.budget_used_in_range ?? '', s.budget_left_now ?? '', s.status_now, noteText(s.note, s) ?? '',
  ].map(csvSafe))
}

/** slo-results-2026-10-20-to-2026-10-27 (UTC days; the end is the range's last day). */
export function csvFilename(report: Pick<ReportResponse, 'from' | 'to'>): string {
  const day = (ms: number) => new Date(ms).toISOString().slice(0, 10)
  return `slo-results-${day(Date.parse(report.from))}-to-${day(Date.parse(report.to) - 1)}`
}
