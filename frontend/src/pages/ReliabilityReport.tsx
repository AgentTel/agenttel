import { useEffect, type ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { createColumnHelper } from '@tanstack/react-table'
import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import { ChevronDown } from 'lucide-react'
import { api, type ReportService, type ReportSlo } from '../api/client'
import { useTimeRangeDefault } from '../contexts/TimeRangeContext'
import { copyText, copyWithToast } from '../lib/clipboard'
import { exportTableToCsv } from '../lib/export'
import dayjs from 'dayjs'
import { formatMs, formatPercent, formatRate, formatWhen } from '../lib/format'
import { lastWeekUtc, pagePreset, pagePresetFor, type PagePreset } from '../lib/time-range'
import { cn } from '../lib/utils'
import {
  BudgetCell,
  Button,
  Card,
  DataTable,
  DayStrip,
  EmptyState,
  Pill,
  StatusPill,
  toastDone,
  toastFailed,
} from '../ui'
import { CSV_HEADERS, csvFilename, csvRows, reportLink, reportMarkdown } from './report/exports'
import {
  coverageText,
  dayLabel,
  needsYou,
  noteText,
  resultValue,
  routineLeftOut,
  serviceSlos,
  sloKind,
  sloName,
  spanLabel,
  tally,
  verdict,
  whatTheyDid,
  type Part,
} from './report/words'

/** The Report's ranges (M8 3): the last 7 days by default, the last 30, and last week Mon–Sun in UTC. */
const REPORT_PRESETS: PagePreset[] = [
  pagePreset('now-7d'),
  pagePreset('now-30d'),
  { label: 'Last week', hint: 'Mon–Sun', range: lastWeekUtc },
]

/** The deploys endpoint's maximum: at the limit the line reads "500+ deploys". */
const DEPLOY_LIMIT = 500

/**
 * The Report (mock 8): did we meet our targets over the range, and what needs us?
 * Built from SLOs (GET /api/report), with what the agents did (GET /api/audit/summary)
 * and the deploys in the range. The range is in the URL; the PDF is the browser's print.
 */
export function ReliabilityReport() {
  const { from, to, live, label } = useTimeRangeDefault('now-7d', { presets: REPORT_PRESETS })
  // "Last 7 days", "Last week": a preset's own name reads better than its dates
  const preset = pagePresetFor(REPORT_PRESETS, from, to, new Date())
  usePrintInLight()

  const report = useQuery({
    queryKey: ['report', from, to],
    queryFn: () => api.getReport({ from, to }),
    refetchInterval: live ? 60_000 : false,
  })
  const audit = useQuery({
    queryKey: ['audit', 'summary', from, to],
    queryFn: () => api.getAuditSummary({ from, to }),
    refetchInterval: live ? 60_000 : false,
  })
  const deploys = useQuery({
    queryKey: ['deployments', 'report', from, to],
    queryFn: () => api.listDeployments({ from, to, limit: DEPLOY_LIMIT }),
    refetchInterval: live ? 60_000 : false,
  })

  if (report.isPending) {
    return (
      <Page>
        <Header title={preset?.label ?? label} />
        <p role="status" className="py-10 text-center text-[13px] text-text-3">Loading the report…</p>
      </Page>
    )
  }

  if (report.isError) {
    return (
      <Page>
        <Header title={preset?.label ?? label} />
        <EmptyState title="The report didn’t load" action={<Button onClick={() => void report.refetch()}>Try again</Button>}>
          {report.error instanceof Error ? report.error.message : 'The server didn’t answer.'}
        </EmptyState>
      </Page>
    )
  }

  const data = report.data
  const span = spanLabel(data.from, data.to)

  // A fresh install: nothing has arrived, so there's nothing to report or export (E7)
  if (data.services.length === 0) {
    return (
      <Page>
        <Header title={span} />
        <Card className="grid max-w-[680px] gap-2 px-[18px] py-[22px]">
          <h2 className="text-base font-semibold text-text">The report starts with your first day of data</h2>
          <p className="text-[13.5px] text-text-2">
            It shows which SLOs met their targets over the range you pick, what needs you, and what the agents did.
            Nothing has arrived yet: connect an app, and it fills in from the first day of traffic.
          </p>
          <div className="mt-1">
            <Link to="/settings/connect" className={LINK_BUTTON}>Connect your app</Link>
          </div>
        </Card>
      </Page>
    )
  }

  const needs = needsYou(data)
  const did = whatTheyDid(data, audit.data, deploys.data, live, DEPLOY_LIMIT)
  const link = reportLink(window.location.origin, data)
  const coverage = coverageText(data)
  // Else the UTC days the range covers, as the header says them
  const rangeName = preset ? preset.label.toLowerCase() : span
  const routine = routineLeftOut(audit.data)

  const exportMarkdown = async () => {
    const copied = await copyText(reportMarkdown(data, needs, did, link))
    if (copied) toastDone('Copied as Markdown', { detail: 'The verdict, Needs you, SLO results, services and what the agents did.' })
    else toastFailed('Couldn’t copy the Markdown', 'Your browser blocked the clipboard.')
  }
  const exportCsv = () => {
    exportTableToCsv(csvFilename(data), CSV_HEADERS, csvRows(data))
    toastDone(`Downloaded ${csvFilename(data)}.csv`)
  }

  return (
    <Page>
      <div className="hidden items-center justify-between border-b border-line pb-2.5 text-xs text-text-3 print:flex">
        <b className="text-[13px] text-text">AgentTel · Reliability report</b>
        <span>{span} · printed {dayjs().format('D MMM YYYY, HH:mm')} · {link}</span>
      </div>

      <Header
        title={span}
        coverage={coverage}
        actions={
          <ExportMenu
            onLink={() => void copyWithToast(link, 'link to this range', { hint: null })}
            onMarkdown={() => void exportMarkdown()}
            onCsv={exportCsv}
            onPdf={() => window.print()}
            csvDisabled={data.slos.length === 0}
          />
        }
      />

      <Card aria-label="Verdict" className="grid gap-2.5 px-[18px] py-4">
        <p className="text-[17px] font-semibold leading-snug tracking-[-0.01em] text-text">
          <Sentence parts={verdict(data)} />
        </p>
        <p className="flex flex-wrap gap-x-[18px] gap-y-1.5 text-[13px] text-text-2">
          {tally(data).map(t => (
            <span key={t.label}><b className="font-semibold tabular-nums text-text">{t.count}</b> {t.label}</span>
          ))}
        </p>
      </Card>

      <Section title="Needs you" note="as of now">
        <Card padding="none">
          {needs.length ? (
            <ul>
              {needs.map(n => (
                <li key={n.key} className="flex flex-wrap items-center justify-between gap-2.5 border-t border-line px-4 py-2.5 text-[13.5px] first:border-t-0">
                  <span className="min-w-[220px] flex-1 text-text-2">
                    <span
                      className={cn(
                        'mr-2 inline-grid h-[22px] min-w-6 place-items-center rounded-full px-1.5 text-xs font-semibold tabular-nums',
                        n.tone === 'bad' ? 'bg-bad-soft text-bad-text' : n.tone === 'warn' ? 'bg-warn-soft text-warn-text' : 'bg-accent-soft text-accent-text',
                      )}
                    >
                      {n.count}
                    </span>
                    <Sentence parts={n.parts} />
                  </span>
                  <Link to={n.link.to} className="text-[13px] text-accent-text hover:underline print:hidden">{n.link.label} →</Link>
                </li>
              ))}
            </ul>
          ) : (
            <p className="px-4 py-3 text-[13.5px] text-text-2">Nothing needs you right now.</p>
          )}
        </Card>
      </Section>

      <Section title="SLO results" note={`met over ${rangeName} · budget left now, over each SLO’s own window`}>
        {data.slos.length ? (
          <>
            <DataTable data={data.slos} columns={sloColumns(data.days)} getRowId={s => s.slo_id} label="SLO results" />
            <p className="mt-1.5 text-xs text-text-3">
              Each day is a UTC day. Warming-up days (an SLO’s first 24 h of data) are shown and counted; hatched days had no requests.
            </p>
          </>
        ) : (
          <EmptyState title="No SLOs yet">
            The SLO agent proposes SLOs from your traffic; accept one in <Link to="/decisions" className="text-accent-text hover:underline">Decisions</Link> and it shows here.
          </EmptyState>
        )}
      </Section>

      <Section title="Services" note={`${rangeName} · the same numbers as the Services page`}>
        <DataTable data={data.services} columns={SERVICE_COLUMNS} getRowId={s => s.name} label="Services" />
      </Section>

      <Section title="What the agents did" note={`${rangeName} · routine bookkeeping left out`}>
        <Card padding="none">
          {audit.isPending ? (
            <p role="status" className="px-4 py-3 text-[13px] text-text-3">Loading what the agents did…</p>
          ) : audit.isError ? (
            <p className="px-4 py-3 text-[13px] text-text-2">
              The activity counts didn’t load.{' '}
              <button type="button" onClick={() => void audit.refetch()} className="text-accent-text hover:underline">Try again</button>
            </p>
          ) : did.length ? (
            <ul>
              {did.map(d => (
                <li key={d.key} className="grid gap-x-2.5 gap-y-0.5 border-t border-line px-4 py-[9px] text-[13px] text-text-2 first:border-t-0 sm:grid-cols-[150px_minmax(0,1fr)]">
                  <span className="text-[12.5px] text-text-3">
                    {d.who}
                    {d.paused && <Pill tone="nodata" dot="none" className="ml-1.5 h-[18px] px-1.5 text-[11px]">Paused now</Pill>}
                  </span>
                  <span><Sentence parts={d.parts} /></span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="px-4 py-3 text-[13.5px] text-text-2">Nothing in this range.</p>
          )}
        </Card>
        {routine > 0 && (
          <p className="mt-1.5 text-xs text-text-3">
            {routine} routine {routine === 1 ? 'entry' : 'entries'} left out (hourly reports and re-checks) ·{' '}
            <Link to="/settings/audit?routine=1" className="text-accent-text hover:underline print:hidden">Open the audit log</Link>
          </p>
        )}
      </Section>
    </Page>
  )
}

const LINK_BUTTON =
  'inline-flex h-control items-center rounded-lg border border-accent bg-accent px-3 text-[13px] font-medium text-on-accent hover:bg-accent-hover'

function Page({ children }: { children: ReactNode }) {
  return <div className="mx-auto grid max-w-5xl grid-cols-[minmax(0,1fr)] gap-4 print:max-w-none">{children}</div>
}

function Header({ title, coverage, actions }: {
  title: string
  coverage?: { text: string; why: string } | null
  actions?: ReactNode
}) {
  return (
    <div className="flex flex-wrap items-start justify-between gap-3">
      <div>
        <h1 className="text-xl font-semibold tracking-[-0.01em] text-text">Reliability report</h1>
        <p className="mt-0.5 text-[13px] text-text-2">{title}</p>
        {coverage && (
          <p className="mt-0.5 text-[12.5px] text-text-3">
            <span title={coverage.why} className="cursor-help border-b border-dotted border-text-3">{coverage.text}</span>
          </p>
        )}
      </div>
      {actions && <div className="print:hidden">{actions}</div>}
    </div>
  )
}

function Section({ title, note, children }: { title: string; note: string; children: ReactNode }) {
  return (
    <section className="grid grid-cols-[minmax(0,1fr)] gap-2 break-inside-avoid-page">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="text-[15px] font-semibold text-text">{title}</h2>
        <span className="text-xs text-text-3">{note}</span>
      </div>
      {children}
    </section>
  )
}

/** A sentence from report/words.ts: bold where it says, red or amber only for SLO state. */
function Sentence({ parts }: { parts: Part[] }) {
  return (
    <>
      {parts.map((p, i) => (
        <span
          key={i}
          className={cn(
            p.strong && 'font-medium text-text',
            p.tone === 'bad' && 'text-bad-text',
            p.tone === 'warn' && 'text-warn-text',
          )}
        >
          {p.text}
        </span>
      ))}
    </>
  )
}

function ExportMenu({ onLink, onMarkdown, onCsv, onPdf, csvDisabled }: {
  onLink: () => void
  onMarkdown: () => void
  onCsv: () => void
  onPdf: () => void
  csvDisabled: boolean
}) {
  const items: { label: string; hint: string; onSelect: () => void; disabled?: boolean }[] = [
    { label: 'Copy link', hint: 'Opens this range for whoever you send it to', onSelect: onLink },
    { label: 'Copy as Markdown', hint: 'For a doc, a ticket or chat', onSelect: onMarkdown },
    { label: 'Download CSV', hint: 'SLO results, one row per SLO', onSelect: onCsv, disabled: csvDisabled },
    { label: 'Save as PDF', hint: 'Opens your browser’s print dialog', onSelect: onPdf },
  ]
  return (
    <DropdownMenu.Root>
      <DropdownMenu.Trigger asChild>
        <Button>
          Export
          <ChevronDown size={14} aria-hidden="true" />
        </Button>
      </DropdownMenu.Trigger>
      <DropdownMenu.Portal>
        <DropdownMenu.Content
          align="end"
          sideOffset={4}
          className="z-50 min-w-[250px] rounded-lg border border-line bg-surface p-1 text-[13px] text-text shadow-pop"
        >
          {items.map(item => (
            <DropdownMenu.Item
              key={item.label}
              onSelect={item.onSelect}
              disabled={item.disabled}
              className="cursor-pointer rounded-md px-2.5 py-[7px] outline-none data-[disabled]:cursor-not-allowed data-[highlighted]:bg-surface-2 data-[disabled]:opacity-50"
            >
              {item.label}
              <span className="block text-[11.5px] text-text-3">{item.hint}</span>
            </DropdownMenu.Item>
          ))}
        </DropdownMenu.Content>
      </DropdownMenu.Portal>
    </DropdownMenu.Root>
  )
}

const slo = createColumnHelper<ReportSlo>()

const RESULT_PILL: Record<ReportSlo['result'], { tone: 'ok' | 'bad' | 'nodata'; text: string }> = {
  met: { tone: 'ok', text: 'Met' },
  missed: { tone: 'bad', text: 'Missed' },
  warming_up: { tone: 'nodata', text: 'Not counted' },
  no_data: { tone: 'nodata', text: 'Not counted' },
}

function sloColumns(days: string[]) {
  return [
    slo.display({
      id: 'slo',
      header: 'SLO',
      meta: { primary: true },
      cell: ({ row }) => (
        <span className="block min-w-48 whitespace-normal py-1 leading-snug">
          <span className="font-medium">{sloName(row.original)}</span>
          <span className="text-text-3"> · {sloKind(row.original)}</span>
        </span>
      ),
    }),
    slo.display({
      id: 'result',
      header: 'Over the range',
      meta: { label: 'Over the range' },
      cell: ({ row }) => {
        const s = row.original
        const pill = RESULT_PILL[s.result]
        const reason = s.result === 'warming_up' ? 'Warming up' : s.result === 'no_data' ? 'No data' : null
        const note = noteText(s.note, s)
        return (
          <span className="block min-w-44 whitespace-normal py-1 leading-snug">
            <Pill tone={pill.tone} dot="none">{pill.text}</Pill>
            <span className="ml-1.5 tabular-nums">{reason ?? resultValue(s)}</span>
            {note && <span className="block text-[11px] text-text-3">{note}</span>}
          </span>
        )
      },
    }),
    slo.display({
      id: 'days',
      header: 'Each day',
      meta: { label: 'Each day' },
      cell: ({ row }) => (
        <DayStrip
          label={`${sloName(row.original)}, each day`}
          days={row.original.days.map((d, i) => ({
            label: dayLabel(days[i] ?? ''),
            // Warm-up days in the warming-up colour, as the status bar draws them (M8 API, Q12)
            status: d.warming_up && d.status !== 'no_data' ? 'warming_up' : d.status,
          }))}
        />
      ),
    }),
    slo.display({
      id: 'budget',
      header: 'Budget left now',
      meta: { label: 'Budget left' },
      cell: ({ row }) => {
        const s = row.original
        if (s.type === 'latency') {
          return <span className="text-text-3" title="Latency SLOs read in hours over target until request-based budgets land">—</span>
        }
        return <BudgetCell status={s.status_now} remaining={s.budget_left_now} windowDays={s.window_days} />
      },
    }),
    slo.display({
      id: 'status',
      header: 'Status now',
      meta: { label: 'Status now' },
      cell: ({ row }) => (
        <span className="block py-1 leading-snug">
          <StatusPill status={row.original.status_now} />
          {row.original.quiet_since && (
            <span className="block text-[11px] text-text-3">no requests since {formatWhen(row.original.quiet_since)}</span>
          )}
        </span>
      ),
    }),
  ]
}

const svc = createColumnHelper<ReportService>()

const SERVICE_COLUMNS = [
  svc.accessor('name', {
    header: 'Service',
    meta: { primary: true },
    cell: ({ row }) => <Link to={`/services/${encodeURIComponent(row.original.name)}`} className="font-medium text-text hover:underline">{row.original.name}</Link>,
  }),
  svc.display({
    id: 'status',
    header: 'Status now',
    meta: { label: 'Status' },
    cell: ({ row }) => (
      <span className="block py-1 leading-snug">
        <StatusPill status={row.original.status} />
        {row.original.quiet_since
          ? <span className="block text-[11px] text-text-3">no requests since {formatWhen(row.original.quiet_since)}</span>
          : row.original.status_since && row.original.status !== 'no_slo' && (
            <span className="block text-[11px] text-text-3">since {formatWhen(row.original.status_since)}</span>
          )}
      </span>
    ),
  }),
  svc.display({ id: 'slos', header: 'SLOs over the range', meta: { label: 'SLOs' }, cell: ({ row }) => serviceSlos(row.original) }),
  svc.accessor('requests_per_second', { header: 'Requests/s', meta: { align: 'right' }, cell: ({ getValue }) => formatRate(getValue()) }),
  svc.accessor('error_rate', { header: 'Errors', meta: { align: 'right' }, cell: ({ getValue }) => formatPercent(getValue()) }),
  svc.accessor('p99_ms', { header: 'P99', meta: { align: 'right' }, cell: ({ getValue }) => formatMs(getValue()) }),
]

/**
 * Prints in the light theme whatever the screen shows: paper is white, and dark-theme
 * text would vanish on it. Covers the menu's Save as PDF and the browser's own Print.
 */
function usePrintInLight() {
  useEffect(() => {
    const root = document.documentElement
    let wasDark = false
    const before = () => {
      wasDark = root.classList.contains('dark')
      root.classList.remove('dark')
    }
    const after = () => {
      if (wasDark) root.classList.add('dark')
    }
    window.addEventListener('beforeprint', before)
    window.addEventListener('afterprint', after)
    return () => {
      window.removeEventListener('beforeprint', before)
      window.removeEventListener('afterprint', after)
    }
  }, [])
}
