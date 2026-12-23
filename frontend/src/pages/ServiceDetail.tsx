import { useId, useLayoutEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { Link, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import type { ColumnDef } from '@tanstack/react-table'
import {
  api,
  isDecision,
  type OperationInfo,
  type ServiceDetail as ServiceDetailInfo,
  type SloInfo,
  type TimeseriesMeta,
  type TimeseriesPoint,
  type TopologyEdge,
  type TopologyNode,
  type SpanInfo,
} from '@/api/client'
import { DecisionQueue } from '@/components/decisions'
import { useSetPageLabel } from '@/components/layout/PageTitleContext'
import { noDataText } from '@/components/slo/sloText'
import { healthBreakdown, serviceVerdict, sloCount, windowPhrase, worstSlo } from '@/components/services/serviceText'
import { statusOf, useSloColumns } from '@/components/slo/sloColumns'
import { useTimeRange, type TimeRangeValue } from '@/contexts/TimeRangeContext'
import { useAuditLog } from '@/hooks/useAudit'
import { useDeployments } from '@/hooks/useDeployments'
import { chartResolution, chartStep, useRangeTimeseries } from '@/hooks/useMetrics'
import { useService, useServiceStatusHistory } from '@/hooks/useServices'
import { useShowMoreFocus } from '@/hooks/useShowMoreFocus'
import { useSloProposals, useSlos } from '@/hooks/useSlos'
import { useTopology } from '@/hooks/useTopology'
import { formatCount, formatMs, formatPercent, formatRate, formatRequests, formatSince, formatWhen } from '@/lib/format'
import { cn } from '@/lib/utils'
import {
  BudgetCell,
  Button,
  Card,
  ChartCard,
  DataTable,
  EmptyState,
  Metric,
  MetricRow,
  PageHeading,
  SectionHeader,
  StatusBar,
  StatusPill,
  Tabs,
  Tag,
  TimeChart,
  timeChartName,
  useChartRead,
  worstStatus,
  type ChartRead,
  type StatusBarSegment,
  type TimeChartDeploy,
} from '@/ui'
import { keepRange, mapLink, sloSummary, tracesLink } from './Services'

const KIND_LABEL: Record<NonNullable<TopologyNode['kind']>, string> = {
  service: 'Service',
  database: 'Database',
  messaging: 'Queue',
  external: 'External API',
}

/**
 * A service's page: is it OK, and if not, where and since when. Its status
 * comes from its SLOs, then the numbers over the top bar's range, then the evidence.
 */
export function ServiceDetail() {
  const { serviceName = '' } = useParams<{ serviceName: string }>()
  // React Router hands the param over decoded: decoding again breaks a name with a %
  const name = serviceName
  const range = useTimeRange()
  const service = useService(name, { refetchInterval: 30_000 })
  useSetPageLabel(name)

  if (service.isLoading) {
    return (
      <div aria-busy="true" aria-label="Loading the service" className="space-y-4">
        <div className="h-12 w-72 animate-pulse rounded-token bg-surface-2" />
        <div className="h-24 animate-pulse rounded-token bg-surface-2" />
        <div className="h-24 animate-pulse rounded-token bg-surface-2" />
      </div>
    )
  }
  if (service.isError || !service.data) {
    const missing = !service.isError || /not found/i.test(service.error?.message ?? '')
    return (
      <EmptyState
        pageHeading
        title={missing ? 'Service not found' : "Couldn't load this service"}
        action={
          missing ? (
            <Link to="/services" className="text-[13px] font-medium text-accent-text hover:underline">
              All services
            </Link>
          ) : (
            <Button onClick={() => void service.refetch()}>Try again</Button>
          )
        }
      >
        {missing ? `No service named ${name} has sent telemetry here.` : service.error?.message}
      </EmptyState>
    )
  }
  return <ServicePage service={service.data} range={range} />
}

function ServicePage({ service, range }: { service: ServiceDetailInfo; range: TimeRangeValue }) {
  const { name } = service
  const [params] = useSearchParams()
  const allSlos = useSlos({ refetchInterval: 30_000 })
  const proposals = useSloProposals({ refetchInterval: 60_000 })
  const latest = useDeployments(name, 'now-90d', 'now')
  const [showHealth, setShowHealth] = useState(false)
  const healthId = useId()

  // null while loading or failed: never an empty list that reads as "No SLO"
  const slos = useMemo(
    () => (allSlos.data ? allSlos.data.filter(s => s.service_name === name) : null),
    [allSlos.data, name],
  )
  const pending = proposals.data
    ? proposals.data.filter(p => p.status === 'pending' && p.service_name === name).length
    : null
  const count = sloCount(service)
  const status = service.status ?? 'no_data'
  const version = latest.data?.[0]?.version
  const health = healthBreakdown(service.health_components)
  // No score while the telemetry store can't answer the service's numbers: Health and its breakdown go until it does
  const score = health.length > 0 ? (service.health_score ?? null) : null
  const window = range.label.replace(/^Last/, 'last')

  return (
    <div className="space-y-4">
      <header className="flex flex-wrap items-start justify-between gap-x-4 gap-y-3">
        <div className="min-w-0">
          <PageHeading text={name} className="flex flex-wrap items-center gap-2 text-[22px] font-semibold tracking-[-0.01em] text-text">
            <span className="break-all">{name}</span>
            {service.tier && <Tag>{service.tier}</Tag>}
          </PageHeading>
          <p className="mt-1 flex flex-wrap gap-x-1.5 text-[13px] text-text-2">
            {service.first_seen && <span title={service.first_seen}>First seen {formatWhen(service.first_seen)}</span>}
            {version && <span>· Version {version}</span>}
            <span>
              ·{' '}
              <Link to={mapLink(name, params)} className="text-accent-text hover:underline">
                See on the map
              </Link>
            </span>
          </p>
        </div>
        {score != null && (
          <Button size="sm" aria-expanded={showHealth} aria-controls={healthId} onClick={() => setShowHealth(v => !v)}>
            Health {Math.round(score)} {showHealth ? '▴' : '▾'}
          </Button>
        )}
      </header>

      <Card aria-label="Status">
        <p className="flex flex-wrap items-center gap-x-2.5 gap-y-1">
          <StatusPill status={status} className={cn(status === 'no_slo' && 'rounded-full bg-surface-2 px-[9px] py-0.5')} />
          {status !== 'no_slo' && service.status_since && (
            <span className="text-[13px] text-text-2">{formatSince(service.status_since)}</span>
          )}
        </p>
        <p className="mt-2 max-w-[80ch] text-[14px] text-text">{serviceVerdict(service, slos, pending, range.label)}</p>
        {score != null && showHealth && (
          <div id={healthId} className="mt-3 border-t border-line pt-3">
            <table className="w-full max-w-md text-[13px]">
              <caption className="sr-only">Health score breakdown</caption>
              <thead className="sr-only">
                <tr>
                  <th>Part</th>
                  <th>Weight</th>
                  <th>Score</th>
                </tr>
              </thead>
              <tbody>
                {health.map(p => (
                  <tr key={p.label}>
                    <td className="py-1 pr-3 text-text-2">{p.label}</td>
                    <td className="py-1 pr-3 tabular-nums text-text-3">{Math.round(p.weight * 100)}%</td>
                    <td className="w-40 py-1 pr-3">
                      <span aria-hidden="true" className="block h-1.5 overflow-hidden rounded-[3px] bg-surface-2">
                        <span className="block h-full bg-text-3" style={{ width: `${Math.max(0, Math.min(100, p.score))}%` }} />
                      </span>
                    </td>
                    <td className="py-1 text-right tabular-nums text-text">{Math.round(p.score)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <p className="mt-2 max-w-[80ch] text-xs text-text-3">
              The health score weighs these parts. With failed requests it stays under 100 and never above the percentage of requests that succeeded. It is a neutral number: the status comes from SLOs.
            </p>
          </div>
        )}
      </Card>

      <MetricRow>
        <Metric
          label="Requests"
          value={formatRequests(service.requests_per_second, service.requests)}
          detail={window}
        />
        <Metric label="Errors" value={formatPercent(service.error_rate)} detail={`errors ÷ requests, ${window}`} />
        <Metric label="Latency P99" value={formatMs(service.p99_ms)} detail={`P50 ${formatMs(service.p50_ms)} · ${window}`} />
        <Metric
          label="SLOs"
          value={String(count)}
          detail={count ? sloSummary(service) : pending ? `${pending} ${pending === 1 ? 'proposal' : 'proposals'} waiting` : 'No SLO yet'}
        />
      </MetricRow>

      <Tabs
        label={`${name} sections`}
        tabs={[
          { id: 'overview', label: 'Overview' },
          { id: 'operations', label: 'Operations', count: service.operations.length },
          { id: 'slos', label: 'SLOs', count },
          { id: 'traces', label: 'Traces' },
          { id: 'dependencies', label: 'Dependencies' },
        ]}
      >
        {tab =>
          tab === 'operations' ? (
            <OperationsTab service={service} slos={slos} slosFailed={allSlos.isError} />
          ) : tab === 'slos' ? (
            <SlosTab
              service={service}
              slos={slos}
              loading={allSlos.isLoading}
              onRetry={() => void allSlos.refetch()}
              pending={pending}
              search={keepRange(params)}
            />
          ) : tab === 'traces' ? (
            <TracesTab name={name} />
          ) : tab === 'dependencies' ? (
            <DependenciesTab name={name} />
          ) : (
            <OverviewTab service={service} hasSlos={count > 0} range={range} />
          )
        }
      </Tabs>
    </div>
  )
}

// ─── Overview ───

function OverviewTab({
  service,
  hasSlos,
  range,
}: {
  service: ServiceDetailInfo
  hasSlos: boolean
  range: TimeRangeValue
}) {
  const { name } = service
  const history = useServiceStatusHistory(name)
  const deploysQuery = useDeployments(name, range.from, range.to)
  // The history API serves "No SLO" for time before the service had one: drawn as no data
  const segments: StatusBarSegment[] = useMemo(
    () =>
      (history.data?.segments ?? []).map(s => ({
        start: s.start,
        end: s.end,
        status: s.status === 'no_slo' ? 'no_data' : s.status,
        avg_sli: null,
      })),
    [history.data],
  )
  const deploys: TimeChartDeploy[] = useMemo(
    () => (deploysQuery.data ?? []).map(d => ({ at: d.deployed_at, label: d.version })),
    [deploysQuery.data],
  )
  const idle = service.requests_per_second === 0

  return (
    <div className="space-y-4">
      {hasSlos ? (
        <Card>
          <SectionHeader as="h2" title={`Status · ${range.label}`} description="The worst SLO status in each slice · click one to zoom in" />
          {history.isLoading ? (
            <div aria-busy="true" className="h-[30px] animate-pulse rounded-token-sm bg-surface-2" />
          ) : history.isError ? (
            <p className="text-[13px] text-text-2">Couldn&apos;t load the status history.</p>
          ) : (
            <StatusBar
              segments={segments}
              from={range.start}
              to={range.end}
              onZoom={range.zoomTo}
              label={`${name} status, ${range.label}`}
            />
          )}
        </Card>
      ) : (
        <Card className="text-[13px] text-text-2">No SLO yet, so there is no status history.</Card>
      )}

      <section aria-labelledby="decisions-title" className="space-y-2">
        <h2 id="decisions-title" className="text-[15px] font-semibold text-text">
          Decisions for {name}
        </h2>
        {/* The same cards and verbs as Decisions, filtered to this service */}
        <DecisionQueue
          service={name}
          as="h3"
          empty={
            <Card className="flex flex-wrap items-center justify-between gap-3 text-[13px]">
              <span className="text-text-2">Nothing needs you for {name}.</span>
              <Link to="/decisions" className="font-medium text-accent-text hover:underline">
                All decisions
              </Link>
            </Card>
          }
        />
      </section>

      {idle ? (
        <EmptyState
          title={`No requests in ${windowPhrase(range.label)}`}
          action={<Button onClick={() => range.setRange('now-7d', 'now')}>Show last 7 days</Button>}
        >
          {service.last_seen ? `${name} last sent a span ${formatWhen(service.last_seen)}. ` : ''}
          Its charts start again with its next request.
        </EmptyState>
      ) : (
        <ServiceCharts name={name} range={range} deploys={deploys} />
      )}

      {/* A new service or range starts again at its first page, with nothing read out */}
      <ServiceActivity key={[name, range.from, range.to].join('\n')} name={name} range={range} />
    </div>
  )
}

/** Rows "What the agents did here" reads at a time. */
const ACTIVITY_PAGE = 10

/** The list's own words when it can't load, read out as well when a next page fails. */
const NOT_LOADED = "Couldn't load the audit log."

/**
 * What the agents did for this service over the range, newest first, 10 rows at a time: Show 10
 * more reads the next page with the cursor the server returned, as the audit log does. It
 * refreshes every minute while only the first page is loaded. Focus stays on the button while
 * a page loads, then moves to the first row it added, unless the person has moved on meanwhile
 * (useShowMoreFocus), and the count is read out after that either way.
 * Its parent keys it on the service and range, so a new range starts again at its first page.
 */
function ServiceActivity({ name, range }: { name: string; range: TimeRangeValue }) {
  const audit = useAuditLog({ service: name, from: range.from, to: range.to, limit: ACTIVITY_PAGE }, { refetchInterval: 60_000 })
  const entries = audit.data?.pages.flatMap(p => p.data) ?? []
  const list = useRef<HTMLUListElement>(null)
  const pressed = useRef(false)
  const focus = useShowMoreFocus()
  // The row Show more moves focus to, and what's read out once it's there
  const [moved, setMoved] = useState<{ id: string; said: string } | null>(null)
  // What a press brought, and nothing else: a refresh that changes the total isn't read out
  const [said, setSaid] = useState('')
  // A next page or a refresh that failed keeps the rows, with the line under them until it tries again
  const failed = audit.isError && !audit.isFetching

  const showMore = async (button: HTMLElement) => {
    if (pressed.current) return
    pressed.current = true
    focus.press(button)
    setSaid('') // first, so the same words are read out again
    try {
      const before = audit.data?.pages.length ?? 0
      const next = await audit.fetchNextPage()
      if (next.isFetchNextPageError) {
        focus.drop()
        setSaid(NOT_LOADED)
        return
      }
      const pages = next.data?.pages ?? []
      const rows = pages.flatMap(p => p.data)
      const total = pages[0]?.meta.total
      const count = `Showing ${formatCount(rows.length)}${total != null ? ` of ${formatCount(total)}` : ''}`
      // The first row it added. A last page that came back empty takes the button away: the last row
      const to = pages[before]?.data[0] ?? (next.hasNextPage ? undefined : rows[rows.length - 1])
      if (to) setMoved({ id: to.id, said: count })
      else {
        focus.drop()
        setSaid(count)
      }
    } finally {
      pressed.current = false
    }
  }
  // Before paint. The render setMoved starts reads the query as it stands, so the rows are in
  useLayoutEffect(() => {
    if (!moved) return
    focus.land(Array.from(list.current?.querySelectorAll<HTMLElement>(':scope > li') ?? []).find(li => li.dataset.id === moved.id))
    // After the focus move, which would cut off a count already queued
    setSaid(moved.said)
    setMoved(null)
  }, [moved, focus])

  return (
    <Card>
      <SectionHeader as="h2" title="What the agents did here" description="Newest first" />
      {audit.isLoading ? (
        <div aria-busy="true" className="h-16 animate-pulse rounded-token-sm bg-surface-2" />
      ) : audit.isError && entries.length === 0 ? (
        // Only with no rows to keep: a failed next page or refresh leaves them, and the focused button
        <p className="text-[13px] text-text-2">{NOT_LOADED}</p>
      ) : entries.length === 0 ? (
        <p className="text-[13px] text-text-3">Nothing recorded for {name} in {windowPhrase(range.label)}.</p>
      ) : (
        <>
          {/* role="list": Safari drops a list's semantics once its bullets are styled away */}
          <ul ref={list} role="list" className="divide-y divide-line text-[13px]">
            {entries.map(entry => (
              <li
                key={entry.id}
                data-id={entry.id}
                // Show more moves focus to the first row it added
                tabIndex={-1}
                className="flex flex-wrap gap-x-3 gap-y-0.5 py-2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
              >
                <time dateTime={entry.timestamp} className="w-36 flex-none tabular-nums text-text-3">
                  {formatWhen(entry.timestamp)}
                </time>
                <span className="min-w-0 flex-1 text-text-2">
                  <b className="font-medium text-text">{entry.actor_label ?? entry.agent_id}</b> ·{' '}
                  {/* A person's decision says it all in its label; its description only says it again */}
                  {entry.action_label && isDecision(entry) ? entry.action_label : (
                    <>
                      {entry.action_label ? `${entry.action_label}: ` : ''}
                      {entry.description}
                    </>
                  )}
                </span>
              </li>
            ))}
          </ul>
          {/* The count a press brought, in the audit log's words, or the line when it failed, while it shows */}
          <span role="status" className="sr-only">
            {said === NOT_LOADED && !failed ? '' : said}
          </span>
          {failed && <p className="mt-2 text-[13px] text-text-2">{NOT_LOADED}</p>}
          {audit.hasNextPage && (
            <div className="mt-2">
              {/* aria-disabled, not disabled, while it loads: a disabled button would drop keyboard focus */}
              <Button
                size="sm"
                aria-disabled={audit.isFetchingNextPage}
                onClick={e => void showMore(e.currentTarget)}
              >
                {audit.isFetchingNextPage ? 'Loading…' : `Show ${ACTIVITY_PAGE} more`}
              </Button>
            </div>
          )}
        </>
      )}
    </Card>
  )
}

/** A series' read: its points, and the plan they were read with. */
type SeriesRead = { points: TimeseriesPoint[]; meta: TimeseriesMeta | null } | undefined

function points(read: SeriesRead, map: (v: number) => number = v => v): [string, number][] {
  return (read?.points ?? []).map(p => [p.timestamp, map(p.value)])
}

/**
 * A chart's clock, from its reads' meta: its now, when the server read its series, their as_of, the earliest where it
 * draws more than one (a bucket still filling up as of either read is still filling up on the chart); and how long a
 * closed bucket can still take late spans (settle_seconds, the platform's SETTLE). The browser's clock only where the
 * API says nothing of it.
 */
function readClock(...reads: SeriesRead[]): { now: number | undefined; settleMs: number | undefined } {
  const at = reads.flatMap(r => (r?.meta?.as_of ? [Date.parse(r.meta.as_of)] : [])).filter(Number.isFinite)
  const settle = reads.flatMap(r => (r?.meta?.settle_seconds != null ? [r.meta.settle_seconds * 1000] : [])).filter(Number.isFinite)
  return { now: at.length ? Math.min(...at) : undefined, settleMs: settle.length ? Math.max(...settle) : undefined }
}

/**
 * What a card drawn from more than one read shows (the Latency card, from P99 and P50), each read's state from its own
 * useChartRead: a chart drawn from more than one read shows its failed state when any of its reads fails, and when the
 * messages differ, the first read's message shows (P99's); the placeholder while any read loads with none failed, and
 * Try again reads again only what failed.
 */
function chartReads(...reads: ChartRead[]): ChartRead {
  const failed = reads.filter(r => r.error != null)
  return {
    loading: reads.some(r => r.loading),
    error: failed[0]?.error ?? null,
    onRetry: () => failed.forEach(r => r.onRetry()),
  }
}

function ServiceCharts({ name, range, deploys }: { name: string; range: TimeRangeValue; deploys: TimeChartDeploy[] }) {
  const { resolution, bucketMs: asked } = chartResolution(range.end.getTime() - range.start.getTime())
  const rpm = useRangeTimeseries(name, '', 'throughput_rpm', range, resolution)
  const errors = useRangeTimeseries(name, '', 'error_rate', range, resolution)
  const p99 = useRangeTimeseries(name, '', 'latency_p99_ms', range, resolution)
  const p50 = useRangeTimeseries(name, '', 'latency_p50_ms', range, resolution)
  // What each card shows of its reads, as on the SLO page (useChartRead): a failed read says so with Try again, never
  // "No data in this range", a refresh that fails with the figures drawn as well as a first load, and a refresh nobody
  // asked for keeps that on screen until a read succeeds; the placeholder shows only on a first load (this range's) and
  // on the person's own Try again. Each card on its own
  const reads = {
    requests: useChartRead(rpm),
    errors: useChartRead(errors),
    latency: chartReads(useChartRead(p99), useChartRead(p50)),
  }
  // A bucket with no requests is a gap, not a zero
  const perMinute = useMemo(() => points(rpm.data).filter(([, v]) => v > 0), [rpm.data])
  // Each chart's now is when its series were read, as_of from the API: one clock for which bucket is still filling up,
  // for its dashed last segment, its tooltip's "in progress" and its hatch, whatever the browser's clock says; and, from
  // the same reads, how long a closed bucket is settling, not hatched with no requests (readClock). And its step, the one
  // the store answered its reads at, not the one asked for (chartStep): past the minute horizon the hourly rollup's, so an
  // hour between two points isn't drawn as a gap. Its line, its hatch, its bucket still filling up, its tooltip's bucket
  // and the deploys that tooltip lists all go by that step; the asked one while its reads load
  const common = { from: range.start, to: range.end, deploys, height: 170 }
  // h3 titles, and a placeholder as tall as these charts while they load
  const card = { as: 'h3', height: common.height } as const
  // Each chart's name on the page's range: its card's placeholder carries it while it holds the chart's focus. The charts
  // take focus from a script (takesFocus), outside the Tab order, so their card's hand-off after Try again ends on them,
  // never on the page
  const labels = {
    requests: `${name} requests per minute, ${range.label}`,
    errors: `${name} error rate, ${range.label}`,
    latency: `${name} latency P99 and P50, ${range.label}`,
  }

  return (
    <div className="grid gap-3.5 lg:grid-cols-3">
      <ChartCard {...card} title="Requests" description="per minute" {...reads.requests} label={timeChartName(labels.requests, false)}>
        <TimeChart
          {...common}
          {...readClock(rpm.data)}
          bucketMs={chartStep(asked, rpm.data)}
          label={labels.requests}
          takesFocus
          series={[{ name: 'Requests/min', points: perMinute }]}
          formatValue={formatCount}
          yMin={0}
          yWhole
        />
      </ChartCard>
      <ChartCard {...card} title="Errors" description="share of requests" {...reads.errors} label={timeChartName(labels.errors, false)}>
        <TimeChart
          {...common}
          {...readClock(errors.data)}
          bucketMs={chartStep(asked, errors.data)}
          label={labels.errors}
          takesFocus
          series={[{ name: 'Errors', points: points(errors.data) }]}
          formatValue={v => formatPercent(v)}
          yMin={0}
          yCap={1}
        />
      </ChartCard>
      <ChartCard {...card} title="Latency" description="P99 and P50" {...reads.latency} label={timeChartName(labels.latency, false)}>
        <TimeChart
          {...common}
          {...readClock(p99.data, p50.data)}
          bucketMs={chartStep(asked, p99.data, p50.data)}
          label={labels.latency}
          takesFocus
          series={[
            { name: 'P99', points: points(p99.data) },
            { name: 'P50', points: points(p50.data), tone: 'text-3' },
          ]}
          formatValue={formatMs}
          yMin={0}
        />
      </ChartCard>
    </div>
  )
}

// ─── Operations ───

/** An operation with no requests has no error rate or latency, not 0 ms. */
function idle(o: OperationRow, text: string): ReactNode {
  return o.throughput_rpm > 0 ? text : <span className="text-text-3">—</span>
}

/** An operation's p50 or p99: the API sends 0 for one it has no figure for (no request takes 0 ms). */
function formatLatency(ms: number): string {
  return formatMs(ms > 0 ? ms : null)
}

interface OperationRow extends OperationInfo {
  /** Null while the SLOs load or after they failed. */
  slos: SloInfo[] | null
}

function OperationsTab({ service, slos, slosFailed }: { service: ServiceDetailInfo; slos: SloInfo[] | null; slosFailed: boolean }) {
  const navigate = useNavigate()
  const [params] = useSearchParams()
  const rows: OperationRow[] = useMemo(
    () => service.operations.map(op => ({ ...op, slos: slos ? slos.filter(s => s.operation_name === op.name) : null })),
    [service.operations, slos],
  )

  const columns = useMemo<ColumnDef<OperationRow, unknown>[]>(() => {
    const unknown = <span className="text-text-3">{slosFailed ? '—' : '…'}</span>
    return [
      { id: 'operation', header: 'Operation', accessorKey: 'name', meta: { primary: true }, cell: ({ getValue }) => <b className="font-medium">{getValue() as string}</b> },
      {
        id: 'slo',
        header: 'SLO',
        enableSorting: false,
        cell: ({ row }) => {
          const own = row.original.slos
          if (!own) return unknown
          if (!own.length) return <span className="text-text-3">No SLO</span>
          return (
            <span className="inline-flex flex-wrap items-center gap-x-2 gap-y-0.5">
              <StatusPill status={worstStatus(own.map(statusOf))} />
              <span className="text-xs text-text-3">{own.map(s => s.statement_short).join(' · ')}</span>
            </span>
          )
        },
      },
      {
        id: 'budget',
        header: 'Budget left',
        enableSorting: false,
        cell: ({ row }) => {
          if (!row.original.slos) return unknown
          // The one that sets the row's status, so the pill and the budget agree
          const slo = worstSlo(row.original.slos)
          if (!slo) return <span className="text-text-3">—</span>
          const status = statusOf(slo)
          return (
            <BudgetCell
              status={status}
              remaining={status === 'no_data' ? null : slo.budget_remaining}
              windowDays={slo.window_days}
              noDataText={noDataText(slo)}
              coveredFrom={slo.budget_covered_from}
              spanInTabOrder={false}
            />
          )
        },
      },
      { id: 'rps', header: 'Requests', meta: { align: 'right' }, accessorFn: o => o.throughput_rpm / 60, sortDescFirst: true, cell: ({ getValue }) => formatRate(getValue() as number) },
      { id: 'errors', header: 'Errors', meta: { align: 'right' }, accessorKey: 'error_rate', sortDescFirst: true, cell: ({ row }) => idle(row.original, formatPercent(row.original.error_rate)) },
      { id: 'p50', header: 'P50', meta: { align: 'right' }, accessorKey: 'latency_p50_ms', sortDescFirst: true, cell: ({ row }) => idle(row.original, formatLatency(row.original.latency_p50_ms)) },
      { id: 'p99', header: 'P99', meta: { align: 'right' }, accessorKey: 'latency_p99_ms', sortDescFirst: true, cell: ({ row }) => idle(row.original, formatLatency(row.original.latency_p99_ms)) },
      {
        id: 'measured',
        header: 'Measured',
        accessorKey: 'last_seen',
        enableSorting: false,
        cell: ({ getValue }) => <span className="text-text-3">{formatWhen(getValue() as string | null)}</span>,
      },
    ]
  }, [slosFailed])
  return (
    <div className="space-y-2">
      <p className="text-[13px] text-text-2">
        Each operation&apos;s latest measurement, not the selected range; the Measured column says when. A row opens this
        service&apos;s traces.
      </p>
      <DataTable
        data={rows}
        columns={columns}
        getRowId={o => o.name}
        label={`${service.name} operations`}
        initialSorting={[{ id: 'rps', desc: true }]}
        onOpen={() => navigate(tracesLink(service.name, params))}
        empty="No operations seen yet."
      />
    </div>
  )
}

// ─── SLOs ───

function SlosTab({
  service,
  slos,
  loading,
  onRetry,
  pending,
  search,
}: {
  service: ServiceDetailInfo
  slos: SloInfo[] | null
  loading: boolean
  onRetry: () => void
  pending: number | null
  search: string
}) {
  const navigate = useNavigate()
  const columns = useSloColumns()
  if (!slos) {
    return loading ? (
      <div aria-busy="true" aria-label="Loading SLOs" className="h-32 animate-pulse rounded-token bg-surface-2" />
    ) : (
      <EmptyState title="Couldn't load SLOs" action={<Button onClick={onRetry}>Try again</Button>} />
    )
  }
  if (!slos.length) {
    return (
      <EmptyState
        title={`No SLOs for ${service.name}`}
        action={
          pending ? (
            <Link to="/decisions" className="text-[13px] font-medium text-accent-text hover:underline">
              Review {pending} {pending === 1 ? 'proposal' : 'proposals'} in Decisions
            </Link>
          ) : undefined
        }
      >
        {pending
          ? 'The SLO agent has proposals for this service.'
          : 'The SLO agent proposes an availability SLO for each of your entry operations once its requests show what target they support, and a latency SLO once it has 5 hours with requests.'}
      </EmptyState>
    )
  }
  return (
    <DataTable
      data={slos}
      columns={columns}
      getRowId={s => s.id}
      label={`${service.name} SLOs`}
      initialSorting={[{ id: 'status', desc: true }]}
      onOpen={s => navigate(`/slos/${s.id}${search}`)}
    />
  )
}

// ─── Traces ───

interface TraceRow extends SpanInfo {
  key: string
}

function TracesTab({ name }: { name: string }) {
  const navigate = useNavigate()
  const [params] = useSearchParams()
  const errors = useQuery({
    queryKey: ['traces', 'errors', name],
    queryFn: () => api.listErrorTraces({ service_name: name, limit: 10 }),
    refetchInterval: 30_000,
  })
  const slow = useQuery({
    queryKey: ['traces', 'slow', name],
    queryFn: () => api.listSlowTraces(0, { service_name: name, limit: 10 }),
    refetchInterval: 30_000,
  })
  // Failed first, then the slowest; each span once
  const rows: TraceRow[] = useMemo(() => {
    const seen = new Set<string>()
    const out: TraceRow[] = []
    for (const span of [...(errors.data ?? []), ...(slow.data ?? [])]) {
      const key = `${span.trace_id}:${span.span_id ?? span.id}`
      if (seen.has(key)) continue
      seen.add(key)
      out.push({ ...span, key })
    }
    return out
  }, [errors.data, slow.data])
  const columns = useMemo<ColumnDef<TraceRow, unknown>[]>(
    () => [
      {
        id: 'operation',
        header: 'Operation',
        accessorKey: 'operation_name',
        enableSorting: false,
        meta: { primary: true },
        cell: ({ getValue }) => <b className="font-medium">{getValue() as string}</b>,
      },
      { id: 'when', header: 'Time', accessorKey: 'start_time', enableSorting: false, cell: ({ getValue }) => <span className="tabular-nums text-text-2">{formatWhen(getValue() as string)}</span> },
      { id: 'duration', header: 'Duration', meta: { align: 'right' }, accessorKey: 'duration_ms', enableSorting: false, cell: ({ getValue }) => formatMs(getValue() as number) },
      {
        id: 'status',
        header: 'Status',
        enableSorting: false,
        cell: ({ row }) => {
          const span = row.original
          if (!span.is_error) return <span className="text-text-3">OK</span>
          const code = span.attributes?.['http.response.status_code']
          const why = span.status_message || (code != null ? `HTTP ${String(code)}` : '')
          return (
            <span className="inline-flex flex-wrap items-baseline gap-x-1.5">
              <span className="font-semibold text-text">Error</span>
              {why && <span className="text-xs text-text-3">{why}</span>}
            </span>
          )
        },
      },
    ],
    [],
  )
  const loading = errors.isLoading || slow.isLoading
  return (
    <div className="space-y-2">
      <SectionHeader
        as="h2"
        title="Recent failed and slow requests"
        description="From the newest traces the server keeps, not the selected range: errors first, newest first, then the slowest spans"
        actions={
          <Link to={tracesLink(name, params)} className="text-[13px] font-medium text-accent-text hover:underline">
            Open in Traces
          </Link>
        }
      />
      {loading ? (
        <div aria-busy="true" className="h-32 animate-pulse rounded-token bg-surface-2" />
      ) : errors.isError && slow.isError ? (
        <EmptyState title="Couldn't load traces" action={<Button onClick={() => void errors.refetch()}>Try again</Button>} />
      ) : (
        <DataTable
          data={rows}
          columns={columns}
          getRowId={t => t.key}
          label={`${name} failed and slowest requests`}
          onOpen={t => navigate(`/traces/${t.trace_id}`)}
          empty={`No recent traces from ${name}.`}
        />
      )}
    </div>
  )
}

// ─── Dependencies ───

interface DependencyRow extends TopologyEdge {
  other: string
  kind: string
  direction: 'out' | 'in'
}

function DependenciesTab({ name }: { name: string }) {
  const navigate = useNavigate()
  const [params] = useSearchParams()
  const topology = useTopology()
  const kinds = useMemo(() => new Map((topology.data?.nodes ?? []).map(n => [n.id, n.kind ?? 'service'])), [topology.data])
  const rows: DependencyRow[] = useMemo(
    () =>
      (topology.data?.edges ?? []).flatMap((e): DependencyRow[] => {
        if (e.source === name) return [{ ...e, other: e.target, kind: kinds.get(e.target) ?? 'service', direction: 'out' }]
        if (e.target === name) return [{ ...e, other: e.source, kind: kinds.get(e.source) ?? 'service', direction: 'in' }]
        return []
      }),
    [topology.data, name, kinds],
  )
  const columns = useMemo<ColumnDef<DependencyRow, unknown>[]>(() => {
    const measured = (row: DependencyRow, text: string) => (row.seen ? text : <span className="text-text-3">—</span>)
    return [
      { id: 'other', header: 'Service', accessorKey: 'other', meta: { primary: true }, cell: ({ getValue }) => <b className="font-medium">{getValue() as string}</b> },
      { id: 'kind', header: 'Kind', accessorFn: r => KIND_LABEL[r.kind as keyof typeof KIND_LABEL] ?? r.kind, cell: ({ getValue }) => <span className="text-text-2">{getValue() as string}</span> },
      { id: 'rps', header: 'Requests', meta: { align: 'right' }, accessorKey: 'requests_per_second', cell: ({ row }) => measured(row.original, formatRequests(row.original.requests_per_second, row.original.requests)) },
      { id: 'errors', header: 'Errors', meta: { align: 'right' }, accessorKey: 'error_rate', cell: ({ row }) => measured(row.original, formatPercent(row.original.error_rate)) },
      { id: 'p50', header: 'P50', meta: { align: 'right' }, accessorKey: 'p50_latency_ms', cell: ({ row }) => measured(row.original, formatMs(row.original.p50_latency_ms)) },
      { id: 'p99', header: 'P99', meta: { align: 'right' }, accessorKey: 'p99_latency_ms', cell: ({ row }) => measured(row.original, formatMs(row.original.p99_latency_ms)) },
      {
        id: 'source',
        header: 'Source',
        enableSorting: false,
        cell: ({ row }) =>
          row.original.seen ? (
            <span className="text-text-2">Traces</span>
          ) : row.original.declared ? (
            <span className="text-text-3">Declared, not seen in the last 10 min</span>
          ) : (
            <span className="text-text-3">
              Not seen in the last 10 min
              {row.original.last_seen && ` · last seen ${formatWhen(row.original.last_seen)}`}
            </span>
          ),
      },
    ]
  }, [])

  if (topology.isLoading) return <div aria-busy="true" className="h-32 animate-pulse rounded-token bg-surface-2" />
  if (topology.isError) {
    return <EmptyState title="Couldn't load dependencies" action={<Button onClick={() => void topology.refetch()}>Try again</Button>} />
  }
  if (!rows.length) {
    return (
      <EmptyState
        title="No calls to or from other services seen yet"
        action={
          <Link to={mapLink(name, params)} className="text-[13px] font-medium text-accent-text hover:underline">
            See on the map
          </Link>
        }
      >
        Dependencies come from traces that cross services, or from calls the SDK declares. When {name}&apos;s requests
        arrive as one span each, trace context (the W3C traceparent header) isn&apos;t being passed between services.
      </EmptyState>
    )
  }
  const open = (row: DependencyRow) => {
    if (row.kind === 'service') navigate(`/services/${encodeURIComponent(row.other)}${keepRange(params)}`)
    else navigate(mapLink(row.other, params))
  }
  const outgoing = rows.filter(r => r.direction === 'out')
  const incoming = rows.filter(r => r.direction === 'in')
  return (
    <div className="space-y-4">
      <p className="text-[13px] text-text-2">
        Measured from traces over the last 10 minutes, as the caller saw each call, not the selected range. A call no
        trace showed in that time says so.
      </p>
      {outgoing.length > 0 && (
        <section className="space-y-2">
          <h2 className="text-[15px] font-semibold text-text">{name} calls</h2>
          <DataTable data={outgoing} columns={columns} getRowId={r => `out:${r.other}`} label={`Services ${name} calls`} onOpen={open} />
        </section>
      )}
      {incoming.length > 0 && (
        <section className="space-y-2">
          <h2 className="text-[15px] font-semibold text-text">Calls {name}</h2>
          <DataTable data={incoming} columns={columns} getRowId={r => `in:${r.other}`} label={`Services that call ${name}`} onOpen={open} />
        </section>
      )}
    </div>
  )
}
