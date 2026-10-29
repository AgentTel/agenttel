import { useMemo, useState, type ReactNode } from 'react'
import { Link, useParams } from 'react-router-dom'
import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import { MoreHorizontal } from 'lucide-react'
import type { SloInfo, SloStatusCode, TimeseriesPoint } from '@/api/client'
import { useSetPageLabel } from '@/components/layout/PageTitleContext'
import { ModifyTargetDialog } from '@/components/slo/ModifyTargetDialog'
import {
  hoursOverTarget,
  historyPeriod,
  runsOutText,
  sloDefinitionText,
  sloKind,
  sloStatus,
  sloTitle,
  statusDetail,
  statusSentence,
  warmupHours,
  type Budget,
} from '@/components/slo/sloText'
import { useTimeRangeDefault, type TimeRangeValue } from '@/contexts/TimeRangeContext'
import { useDeployments } from '@/hooks/useDeployments'
import { chartResolution, useRangeTimeseries } from '@/hooks/useMetrics'
import { useSloBudget, useSloStatusHistory } from '@/hooks/useSlos'
import { copyWithToast } from '@/lib/clipboard'
import {
  formatBudgetLeft,
  formatBurn,
  formatCount,
  formatCoverage,
  formatMs,
  formatPercent,
  formatSloTarget,
  formatWhen,
} from '@/lib/format'
import { cn } from '@/lib/utils'
import {
  Button,
  Card,
  Coverage,
  EmptyState,
  Metric,
  MetricRow,
  SectionHeader,
  StatusBar,
  StatusPill,
  TimeChart,
  type StatusBarSegment,
  type TimeChartDeploy,
} from '@/ui'

/** The status-history periods the API serves; a window outside them has no history read. */
const HISTORY_PERIODS = new Set([7, 28, 30, 90])

const DOT: Record<SloStatusCode, string> = {
  healthy: 'bg-ok',
  at_risk: 'bg-warn',
  breached: 'bg-bad',
  warming_up: 'bg-wu',
  no_data: 'bg-nodata',
}

const TONE: Partial<Record<SloStatusCode, 'ok' | 'warn' | 'bad'>> = { healthy: 'ok', at_risk: 'warn', breached: 'bad' }

/**
 * The SLO page (mock 3): the one detail view of an SLO (D1). The answer row first,
 * then the status bar and charts over the top bar's range (D2), which opens at the
 * SLO's own window, or the last 24 hours while it warms up.
 */
export function SloDetail() {
  const { sloId = '' } = useParams<{ sloId: string }>()
  const query = useSloBudget(sloId)
  const slo = query.data?.slo
  const budget = query.data?.budget ?? null
  const status: SloStatusCode = slo ? sloStatus(slo, budget) : 'no_data'
  const range = useTimeRangeDefault(status === 'warming_up' ? 'now-24h' : `now-${slo?.window_days ?? 30}d`)
  useSetPageLabel(slo ? sloTitle(slo) : 'SLO')

  if (query.isLoading) {
    return (
      <div aria-busy="true" aria-label="Loading the SLO" className="space-y-4">
        <div className="h-12 w-72 animate-pulse rounded-token bg-surface-2" />
        <div className="h-28 animate-pulse rounded-token bg-surface-2" />
        <div className="h-24 animate-pulse rounded-token bg-surface-2" />
      </div>
    )
  }

  if (query.isError || !slo) {
    const missing = !query.isError || /not found/i.test(query.error?.message ?? '')
    return (
      <EmptyState
        title={missing ? 'SLO not found' : "Couldn't load this SLO"}
        action={
          missing ? (
            <Link to="/slos" className="text-[13px] font-medium text-accent-text hover:underline">
              All SLOs
            </Link>
          ) : (
            <Button onClick={() => query.refetch()}>Try again</Button>
          )
        }
      >
        {missing ? 'It may have been removed, or the link is wrong.' : query.error?.message}
      </EmptyState>
    )
  }

  return <SloPage slo={slo} budget={budget} status={status} range={range} />
}

function SloPage({
  slo,
  budget,
  status,
  range,
}: {
  slo: SloInfo
  budget: Budget | null
  status: SloStatusCode
  range: TimeRangeValue
}) {
  const [modifying, setModifying] = useState(false)
  const kind = sloKind(slo)
  const createdBy = !slo.created_by ? null : slo.created_by === 'slo-agent' ? 'the SLO agent' : slo.created_by

  return (
    <div className="space-y-4">
      <header className="flex flex-wrap items-start justify-between gap-x-4 gap-y-3">
        <div className="min-w-0 flex-[1_1_280px]">
          <h1 className="break-words text-[22px] font-semibold tracking-[-0.01em] text-text">{sloTitle(slo)}</h1>
          <p className="mt-0.5 text-[13px]">
            <Link to={`/services/${encodeURIComponent(slo.service_name)}`} className="text-accent-text hover:underline">
              {slo.service_name}
            </Link>
          </p>
          <p className="mt-1.5 break-words text-[13px] text-text-2">
            {sloDefinitionText(slo)}
            {createdBy && ` · created by ${createdBy}`}
          </p>
        </div>
        <div className="flex flex-none gap-2 max-sm:w-full">
          <Button write onClick={() => setModifying(true)} className="max-sm:flex-1">
            Modify target
          </Button>
          <MoreMenu slo={slo} />
        </div>
      </header>

      <AnswerRow slo={slo} budget={budget} status={status} />

      {status === 'no_data' && (
        <Card className="border-l-[3px] border-l-nodata">
          <p className="text-[13px] font-semibold text-text">
            {kind === 'latency' ? 'No requests in the last hour' : `No requests in ${slo.window_days} days`}
          </p>
          <p className="mt-1 max-w-[62ch] text-[13px] text-text-2">
            Nothing called {slo.operation_name || slo.service_name} on {slo.service_name}
            {kind === 'latency' ? ' in the last hour' : ' in the SLO window'}, so there is nothing to measure and nothing
            alerts. If the route was renamed, the SLO agent proposes an SLO for the new one once it sees traffic.
          </p>
        </Card>
      )}

      <p className="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-[13px] text-text-2">
        <span>Charts and status follow the top-bar range:</span>
        <b className="font-semibold text-text">{range.label}</b>
      </p>

      <StatusSection slo={slo} status={status} range={range} />
      <ChartsSection slo={slo} status={status} range={range} />

      <ModifyTargetDialog open={modifying} onClose={() => setModifying(false)} slo={slo} p99Ms={budget?.p99_ms} />
    </div>
  )
}

function MoreMenu({ slo }: { slo: SloInfo }) {
  return (
    <DropdownMenu.Root>
      <DropdownMenu.Trigger asChild>
        <Button aria-label="More actions" icon={<MoreHorizontal aria-hidden="true" className="h-4 w-4" />} />
      </DropdownMenu.Trigger>
      <DropdownMenu.Portal>
        <DropdownMenu.Content
          align="end"
          sideOffset={4}
          className="z-50 min-w-[200px] rounded-lg border border-line bg-surface p-1 text-[13px] text-text shadow-pop"
        >
          <DropdownMenu.Item
            onSelect={() => void copyWithToast(slo.id, 'SLO ID', { hint: null })}
            className="cursor-pointer rounded-md px-2.5 py-[7px] outline-none data-[highlighted]:bg-surface-2"
          >
            Copy SLO ID
          </DropdownMenu.Item>
          <DropdownMenu.Item asChild className="block cursor-pointer rounded-md px-2.5 py-[7px] outline-none data-[highlighted]:bg-surface-2">
            <Link to="/agents/slo-agent?tab=active">Open in the SLO agent</Link>
          </DropdownMenu.Item>
        </DropdownMenu.Content>
      </DropdownMenu.Portal>
    </DropdownMenu.Root>
  )
}

// ─── The answer row ───

function AnswerRow({ slo, budget, status }: { slo: SloInfo; budget: Budget | null; status: SloStatusCode }) {
  const now = new Date()
  const kind = sloKind(slo)
  const target = formatSloTarget(kind, slo.target)
  const warm = status === 'warming_up'
  // Latency SLOs count hours over target in their window, from the status history
  const latencyHistory = useSloStatusHistory(slo.id, `${slo.window_days}d`, {
    enabled: kind === 'latency' && HISTORY_PERIODS.has(slo.window_days),
  })
  const coverage = formatCoverage(budget?.covered_from, slo.window_days, now)
  const coverageLine = warm ? (
    `Measured over the last ${warmupHours(budget?.warming_up_until, now) ?? 0} h · warnings start ${formatWhen(budget?.warming_up_until, now)}`
  ) : coverage ? (
    <Coverage explanation={coverage.explanation}>{coverage.text}</Coverage>
  ) : (
    `Over the full ${slo.window_days}-day window`
  )

  let cells
  if (kind === 'latency') {
    const p99 = budget?.p99_ms
    const hours = latencyHistory.data ? hoursOverTarget(latencyHistory.data.segments) : null
    const spare = p99 != null ? Math.abs(slo.target - p99) : null
    cells = (
      <>
        <Metric label="Status" value={<StatusPill status={status} />} detail={statusDetail(slo, status, budget, now)} />
        <Metric
          label="p99, last hour"
          value={p99 != null ? formatMs(p99) : <Muted>No requests</Muted>}
          compare={p99 != null ? `vs ${target}` : undefined}
          detail={
            p99 == null
              ? `Target ${target}`
              : p99 <= slo.target
                ? `Within target · ${formatMs(spare)} to spare`
                : `Over target by ${formatMs(spare)}`
          }
        />
        <Metric
          label={`Hours over target, ${slo.window_days}-day window`}
          value={hours && hours.measured > 0 ? String(hours.over) : <Muted>{latencyHistory.isLoading ? '…' : 'No data'}</Muted>}
          compare={hours && hours.measured > 0 ? `of ${hours.measured} h` : undefined}
          detail={coverageLine}
        />
        <Metric
          label="Budget, burn, runs out"
          value={<Muted>Not for latency yet</Muted>}
          detail="Request-based latency budgets come later"
        />
      </>
    )
  } else if (status === 'no_data' || !budget) {
    cells = (
      <>
        <Metric label="Status" value={<StatusPill status={status} />} detail={statusDetail(slo, status, budget, now)} />
        <Metric label={`SLI, ${slo.window_days}-day window`} value={<Muted>No requests</Muted>} detail={`Target ${target}`} />
        <Metric label="Budget left" value={<Muted>Not measured</Muted>} detail={`Over the full ${slo.window_days}-day window`} />
        <Metric label="Burn, last 1 h" value={<Muted>No data</Muted>} detail="No requests in the last hour" />
      </>
    )
  } else {
    const sli = budget.sli
    cells = (
      <>
        <Metric label="Status" value={<StatusPill status={status} />} detail={statusDetail(slo, status, budget, now)} />
        <Metric
          label={`SLI, ${slo.window_days}-day window`}
          value={formatPercent(sli)}
          compare={`vs ${target}`}
          detail={
            warm
              ? `Over ${warmupHours(budget.warming_up_until, now) ?? 0} h so far`
              : sli == null
                ? 'No requests'
                : sli >= slo.target
                  ? 'Within target'
                  : 'Under target'
          }
        />
        <Metric label="Budget left" value={formatBudgetLeft(budget.budget_remaining)} tone={TONE[status]} detail={coverageLine} />
        <Metric
          label="Burn, last 1 h"
          value={formatBurn(budget.burn_rate)}
          detail={runsOutText(status, budget, slo.window_days)}
        />
      </>
    )
  }

  return (
    <section aria-label="Answer">
      <MetricRow className="rounded-b-none">{cells}</MetricRow>
      <p
        aria-live="polite"
        className="flex items-start gap-2.5 rounded-b-token border border-t-0 border-line bg-surface px-4 py-2.5 text-[13px] text-text-2"
      >
        <span aria-hidden="true" className={cn('mt-[5px] h-2 w-2 flex-none rounded-full', DOT[status])} />
        <span>{statusSentence(slo, status, budget, now)}</span>
      </p>
    </section>
  )
}

function Muted({ children }: { children: string }) {
  return <span className="text-[18px] font-medium leading-[1.3] text-text-3">{children}</span>
}

// ─── Status over the range ───

function StatusSection({ slo, status, range }: { slo: SloInfo; status: SloStatusCode; range: TimeRangeValue }) {
  const period = historyPeriod(range.start, new Date())
  const history = useSloStatusHistory(slo.id, period)
  const kind = sloKind(slo)
  // No zones while warming up (DS6): every measured slice is drawn as warming up
  const segments: StatusBarSegment[] = useMemo(
    () =>
      (history.data?.segments ?? []).map(s => ({
        ...s,
        status: status === 'warming_up' && s.status !== 'no_data' ? 'warming_up' : s.status,
      })),
    [history.data, status],
  )

  return (
    <Card>
      <SectionHeader
        as="h2"
        title={`Status · ${range.label}`}
        description="60 cells · the worst status in each, from hourly slices · click a cell to zoom in"
      />
      {history.isError ? (
        <p className="text-[13px] text-text-2">
          Couldn&apos;t load the status history.{' '}
          <button type="button" onClick={() => history.refetch()} className="font-medium text-accent-text hover:underline">
            Try again
          </button>
        </p>
      ) : history.isLoading ? (
        <div aria-busy="true" className="h-[30px] animate-pulse rounded-token-sm bg-surface-2" />
      ) : (
        <StatusBar
          segments={segments}
          from={range.start}
          to={range.end}
          onZoom={range.zoomTo}
          label={`${sloTitle(slo)} status, ${range.label}`}
          formatSli={kind === 'latency' ? v => `p99 ${formatMs(v)}` : undefined}
        />
      )}
    </Card>
  )
}

// ─── Charts over the range ───

function points(data: TimeseriesPoint[] | undefined, map: (v: number) => number = v => v): [string, number][] {
  return (data ?? []).map(p => [p.timestamp, map(p.value)])
}

function ChartsSection({ slo, status, range }: { slo: SloInfo; status: SloStatusCode; range: TimeRangeValue }) {
  const kind = sloKind(slo)
  const op = slo.operation_name && slo.operation_name !== slo.service_name ? slo.operation_name : ''
  const { resolution, bucketMs } = chartResolution(range.end.getTime() - range.start.getTime())
  const step = resolution === '1d' ? '1-day' : resolution.replace('m', ' min').replace('h', ' h')
  const rate = useRangeTimeseries(slo.service_name, op, 'error_rate', range, resolution, { enabled: kind === 'availability' })
  const p99 = useRangeTimeseries(slo.service_name, op, 'latency_p99_ms', range, resolution, { enabled: kind === 'latency' })
  const rpm = useRangeTimeseries(slo.service_name, op, 'throughput_rpm', range, resolution)
  const deploysQuery = useDeployments(slo.service_name, range.from, range.to)
  const deploys: TimeChartDeploy[] = useMemo(
    () => (deploysQuery.data ?? []).map(d => ({ at: d.deployed_at, label: d.version })),
    [deploysQuery.data],
  )

  // Requests in each bucket, from the per-minute rate the API serves over that bucket
  const bucketMinutes = bucketMs / 60_000
  // A bucket with no requests is a gap, as on the other charts, not a zero
  const requests = useMemo(
    () => points(rpm.data, v => v * bucketMinutes).filter(([, v]) => v > 0),
    [rpm.data, bucketMinutes],
  )
  const requestsAt = useMemo(() => new Map(requests.map(([t, v]) => [Date.parse(t), v])), [requests])
  const target = formatSloTarget(kind, slo.target)
  const warm = status === 'warming_up'
  const common = { from: range.start, to: range.end, bucketMs, deploys, height: 190 }

  let first
  let second
  if (kind === 'latency') {
    const series = points(p99.data)
    const total = requests.reduce((sum, [, v]) => sum + v, 0)
    first = (
      <ChartCard title="p99 latency" description={`${step} buckets · target ${target}`} loading={p99.isLoading}>
        <TimeChart
          {...common}
          label={`${sloTitle(slo)} p99 latency, ${range.label}`}
          series={[{ name: 'p99', points: series, tone: warm ? 'text-3' : 'accent' }]}
          target={{ value: slo.target, label: `Target ${target}` }}
          formatValue={formatMs}
          yMin={0}
        />
      </ChartCard>
    )
    second = (
      <ChartCard title="Requests" description={`${step} buckets · ${formatCount(total)} in range`} loading={rpm.isLoading}>
        <TimeChart
          {...common}
          label={`${sloTitle(slo)} requests, ${range.label}`}
          series={[{ name: 'Requests', points: requests, tone: 'text-3' }]}
          formatValue={formatCount}
          yMin={0}
        />
      </ChartCard>
    )
  } else {
    const sli = points(rate.data, v => 1 - v)
    // Errors in each bucket: its error rate times its requests
    const errors: [string, number][] = (rate.data ?? []).flatMap(p => {
      const n = requestsAt.get(Date.parse(p.timestamp))
      return n == null ? [] : [[p.timestamp, p.value * n] as [string, number]]
    })
    const errorTotal = errors.reduce((sum, [, v]) => sum + v, 0)
    const requestTotal = requests.reduce((sum, [, v]) => sum + v, 0)
    // The axis starts a little under the target, or the lowest point, rounded down to a step
    const lowest = Math.min(slo.target - (1 - slo.target) * 0.6, ...sli.map(([, v]) => v))
    const axisStep = 10 ** Math.floor(Math.log10(Math.max(1 - lowest, 1e-6)))
    const yMin = Math.max(0, Math.floor(lowest / axisStep) * axisStep)
    first = (
      <ChartCard title="Availability (SLI)" description={`${step} buckets · target ${target}`} loading={rate.isLoading}>
        <TimeChart
          {...common}
          label={`${sloTitle(slo)} availability, ${range.label}`}
          series={[{ name: 'SLI', points: sli, tone: warm ? 'text-3' : 'accent' }]}
          target={{ value: slo.target, label: `Target ${target}` }}
          formatValue={v => formatPercent(v)}
          yMin={yMin}
          yMax={1}
        />
      </ChartCard>
    )
    second = (
      <ChartCard
        title="Errors"
        description={
          errors.length
            ? `${step} buckets · ${formatCount(errorTotal)} errors in ${formatCount(requestTotal)} requests`
            : `${step} buckets`
        }
        loading={rate.isLoading || rpm.isLoading}
      >
        <TimeChart
          {...common}
          label={`${sloTitle(slo)} errors, ${range.label}`}
          series={[{ name: 'Errors', points: errors, tone: 'text-3' }]}
          formatValue={formatCount}
          yMin={0}
        />
      </ChartCard>
    )
  }

  return (
    <div className="grid gap-3.5 lg:grid-cols-2">
      {first}
      {second}
    </div>
  )
}

function ChartCard({
  title,
  description,
  loading,
  children,
}: {
  title: string
  description: string
  loading: boolean
  children: ReactNode
}) {
  return (
    <Card className="min-w-0">
      <SectionHeader as="h2" title={title} description={description} />
      {loading ? <div aria-busy="true" className="h-[190px] animate-pulse rounded-token-sm bg-surface-2" /> : children}
    </Card>
  )
}

