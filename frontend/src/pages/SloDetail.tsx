import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type RefObject } from 'react'
import { Link, useLocation, useParams, type Location } from 'react-router-dom'
import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import { MoreHorizontal } from 'lucide-react'
import { ResponseError, type CorrectionWindowInfo, type SloInfo, type SloStatusCode, type SloStatusReason } from '@/api/client'
import { DRILL_PANEL_WIDTH, createOwedFocus, focusBack, type ClosedBy, type OwedFocus } from '@/components/drill/DrillPanel'
import { SloDrillPanel } from '@/components/drill/SloDrillPanel'
import { useDock, useDockedWidth } from '@/components/layout/DockContext'
import { useSetPageLabel } from '@/components/layout/PageTitleContext'
import { BurnTable } from '@/components/slo/BurnTable'
import { AddCorrectionDialog, RemoveCorrectionDialog } from '@/components/slo/CorrectionDialogs'
import { CreateSloDialog } from '@/components/slo/CreateSloDialog'
import { ModifyTargetDialog } from '@/components/slo/ModifyTargetDialog'
import { RemoveSloDialog } from '@/components/slo/RemoveSloDialog'
import { SuggestionNote } from '@/components/slo/SuggestionNote'
import {
  LATENCY_PRECISION,
  atRiskLine,
  atRiskMarker,
  budgetHistoryNote,
  burnLinesText,
  runsOutText,
  needsOperation,
  sloDefinitionText,
  sloKind,
  sloStatus,
  sloTitle,
  statusDetail,
  statusSentence,
  stoppedServing,
  thresholdText,
  tooFewRequests,
  warmupHours,
  type Budget,
} from '@/components/slo/sloText'
import { useTimeRangeDefault, type TimeRangeValue } from '@/contexts/TimeRangeContext'
import { useDeployments } from '@/hooks/useDeployments'
import { useHeldDrillEscape, useLinkedDrillClose } from '@/hooks/useDrillLink'
import { useDrillState } from '@/hooks/useDrillState'
import { useMediaQuery } from '@/hooks/useMediaQuery'
import { useSloCorrectionWindows } from '@/hooks/useSloAgent'
import { useSloBudget, useSloBudgetHistory, useSloSeries, useSloStatusHistoryInRange } from '@/hooks/useSlos'
import { copyWithToast } from '@/lib/clipboard'
import { copyDrillLink, moveSelection, seriesGridStart, snapSelection } from '@/lib/drill'
import { CLICK_FOR_DETAILS, NBHY, TAP_FOR_DETAILS, badWords } from '@/lib/drillWords'
import { onMovingOn } from '@/lib/focus'
import {
  formatAt,
  formatBudgetLeft,
  formatBurn,
  formatCount,
  formatCoverage,
  formatMs,
  formatObjective,
  formatPercent,
  formatSli,
  formatSloTarget,
  formatWhen,
} from '@/lib/format'
import { DAY, HOUR, PRESETS } from '@/lib/time-range'
import { cn } from '@/lib/utils'
import {
  AlignedTimeCharts,
  Button,
  Card,
  ChartCard,
  Coverage,
  EmptyState,
  Metric,
  MetricRow,
  PageHeading,
  SectionHeader,
  StatusBar,
  StatusPill,
  TimeChart,
  timeChartName,
  useChartRead,
  type ChartPoint,
  type StatusBarSegment,
  type TimeChartDeploy,
  type TimeChartProps,
  type TimeChartSelection,
} from '@/ui'
import { NO_DATA, chartBuckets, selectionLength, selectionText, toMs } from '@/ui/timeBuckets'

/** The levels drawn on the burn chart: the sustainable rate and the two fastest alerts. */
const BURN_LINES = [1, 6, 14.4]

const DOT: Record<SloStatusCode, string> = {
  healthy: 'bg-ok',
  at_risk: 'bg-warn',
  breached: 'bg-bad',
  stale: 'bg-nodata',
  warming_up: 'bg-wu',
  no_data: 'bg-nodata',
}

const TONE: Partial<Record<SloStatusCode, 'ok' | 'warn' | 'bad'>> = { healthy: 'ok', at_risk: 'warn', breached: 'bad' }

/** What an SLO with less than a day of history opens on, shortest first: Last 1 hour, Last 6 hours, Last 24 hours. */
const FIRST_DAY_PRESETS = PRESETS.filter(p => p.ms >= HOUR && p.ms <= DAY)

/**
 * The shortest of FIRST_DAY_PRESETS that holds all of an SLO's history, while it has less than a day of it; null
 * otherwise. Its history runs from its budget's covered_from, the later of its own first request and the store's
 * start, to now: where its charts' data starts. None set: it has its whole window, or no budget yet.
 */
function firstDayRange(budget: Budget | null, now: number): string | null {
  const start = budget?.covered_from ? Date.parse(budget.covered_from) : NaN
  if (Number.isNaN(start)) return null
  const held = Math.max(0, now - start)
  return held < DAY ? FIRST_DAY_PRESETS.find(p => held <= p.ms)?.from ?? null : null
}

/**
 * The range an SLO with less than a day of history opens on, chosen when its page first has its budget, and kept while
 * the page stays on that SLO and its history is under a day: the page doesn't move under the person, or under an
 * open drill-down, as its history grows past it. Chosen in the render that first draws the page, never in an effect, so
 * the page is never drawn at another range first.
 */
function useFirstDayRange(sloId: string, budget: Budget | null): string | null {
  const [kept, setKept] = useState<{ sloId: string; from: string } | null>(null)
  const found = firstDayRange(budget, Date.now())
  if (found != null && kept?.sloId !== sloId) setKept({ sloId, from: found })
  return found != null && kept?.sloId === sloId ? kept.from : found
}

/**
 * The SLO page: the one detail view of an SLO. The answer row first,
 * then the status bar and charts over the top bar's range. With none picked (none in the URL), it opens at the SLO's
 * own window, or the last 24 hours while it warms up; with less than a day of history, the shortest of the last 1, 6
 * and 24 hours that holds all of it.
 */
export function SloDetail() {
  const { sloId = '' } = useParams<{ sloId: string }>()
  const query = useSloBudget(sloId)
  const slo = query.data?.slo
  const budget = query.data?.budget ?? null
  // Why it has its status: the budget's, or GET budget's beside a null budget ("No data")
  const reason = budget?.status_reason ?? query.data?.status_reason
  const status: SloStatusCode = slo ? sloStatus(slo, budget) : 'no_data'
  const firstDay = useFirstDayRange(sloId, budget)
  // warming_up can hold while an alert fires and the status reads At risk
  const range = useTimeRangeDefault(
    firstDay ?? (budget?.warming_up || status === 'warming_up' ? 'now-24h' : `now-${slo?.window_days ?? 30}d`),
  )
  const removed = removedSlo(query.error)
  useSetPageLabel(removed ? removed.name : slo ? sloTitle(slo) : 'SLO')
  // Focus a close of a drill-down owes its chart (ChartsSection), kept here: the page stays as the route moves from one
  // SLO to another, where the charts' section may be drawn anew, and lets it go as it leaves
  const [owedFocus] = useState(() => createOwedFocus<Location>())
  useEffect(() => () => owedFocus.drop(), [owedFocus])

  if (query.isLoading) {
    return (
      <div aria-busy="true" aria-label="Loading the SLO" className="space-y-4">
        <div className="h-12 w-72 animate-pulse rounded-token bg-surface-2" />
        <div className="h-28 animate-pulse rounded-token bg-surface-2" />
        <div className="h-24 animate-pulse rounded-token bg-surface-2" />
      </div>
    )
  }

  if (removed) return <RemovedSlo removed={removed} />

  // error stays set after a failed refresh with the SLO still held: keep the page, unless it's gone
  const gone = query.isError && /not found/i.test(query.error?.message ?? '')
  if (gone || !slo) {
    const missing = gone || !query.isError
    return (
      <EmptyState
        pageHeading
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

  return (
    <SloPage
      slo={slo}
      budget={budget}
      status={status}
      reason={reason}
      range={range}
      frozen={!!query.data?.service_frozen}
      owedFocus={owedFocus}
    />
  )
}

/** The fields of a removed SLO's 404; an unknown id's 404 has none. */
function removedSlo(error: Error | null) {
  const body = error instanceof ResponseError && error.status === 404 ? error.body : undefined
  if (typeof body?.removed_at !== 'string') return null
  return {
    removedAt: body.removed_at,
    removedBy: typeof body.removed_by === 'string' ? body.removed_by : null,
    name: typeof body.name === 'string' ? body.name : 'This SLO',
    statement: typeof body.statement === 'string' ? body.statement : null,
  }
}

/** An old link: says what it was and when it went, with the audit log around that moment. */
function RemovedSlo({ removed }: { removed: NonNullable<ReturnType<typeof removedSlo>> }) {
  const at = Date.parse(removed.removedAt)
  const around = new URLSearchParams({
    routine: '1',
    from: new Date(at - 60_000).toISOString(),
    to: new Date(at + 60_000).toISOString(),
  })
  return (
    <EmptyState
      pageHeading
      title="This SLO was removed"
      action={
        <span className="flex flex-wrap justify-center gap-x-5 gap-y-1">
          <Link to={`/settings/audit?${around.toString()}`} className="text-[13px] font-medium text-accent-text hover:underline">
            Open the audit log
          </Link>
          <Link to="/slos" className="text-[13px] font-medium text-accent-text hover:underline">
            All SLOs
          </Link>
        </span>
      }
    >
      <p className="break-words font-medium text-text">{removed.name}</p>
      {removed.statement && <p>{removed.statement}</p>}
      <p className="mt-1">
        Removed {removed.removedBy ? `by ${removed.removedBy} ` : ''}
        {formatWhen(removed.removedAt)}. Its history stays in the audit log and past reports.
      </p>
    </EmptyState>
  )
}

function SloPage({
  slo,
  budget,
  status,
  reason,
  range,
  frozen,
  owedFocus,
}: {
  slo: SloInfo
  budget: Budget | null
  status: SloStatusCode
  /** Why it has its status: the budget's, or GET budget's beside a null budget. */
  reason: SloStatusReason | null | undefined
  range: TimeRangeValue
  frozen: boolean
  owedFocus: OwedFocus<Location>
}) {
  const [modifying, setModifying] = useState(false)
  const [removing, setRemoving] = useState(false)
  const [correcting, setCorrecting] = useState(false)
  const modifyButton = useRef<HTMLButtonElement>(null)
  const menuButton = useRef<HTMLButtonElement>(null)
  const cardButton = useRef<HTMLButtonElement>(null)
  const [opener, setOpener] = useState<RefObject<HTMLElement>>(menuButton)
  const [creating, setCreating] = useState(false)
  // What the No data card says it's on: "POST /checkout on checkout", or the service once for a whole service
  const subject = slo.operation_name ? `${slo.operation_name} on ${slo.service_name}` : slo.service_name
  // A saved service-wide latency SLO: the API refuses a new target, and the card says what to do instead
  const unmeasurable = needsOperation(slo)
  const createdBy = !slo.created_by ? null : slo.created_by === 'slo-agent' ? 'the SLO agent' : slo.created_by

  return (
    <div className="space-y-4">
      <header className="flex flex-wrap items-start justify-between gap-x-4 gap-y-3">
        <div className="min-w-0 flex-[1_1_280px]">
          <PageHeading text={sloTitle(slo)} className="break-words text-[22px] font-semibold tracking-[-0.01em] text-text" />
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
          <Button
            ref={modifyButton}
            write
            refuse={unmeasurable ? 'needs_operation' : undefined}
            onClick={() => setModifying(true)}
            className="max-sm:flex-1"
          >
            Modify target
          </Button>
          <MoreMenu
            slo={slo}
            trigger={menuButton}
            onAddCorrection={() => setCorrecting(true)}
            onRemove={() => {
              setOpener(menuButton)
              setRemoving(true)
            }}
          />
        </div>
      </header>

      <AnswerRow slo={slo} budget={budget} status={status} reason={reason} />
      {/* The SLO agent's open suggestion, in its notice's words; nothing while none is open */}
      <SuggestionNote slo={slo} />

      {unmeasurable ? (
        <Card className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3 border-l-[3px] border-l-nodata">
          <div className="min-w-0 flex-[1_1_280px]">
            <p className="text-[13px] font-semibold text-text">This SLO needs an operation</p>
            <p className="mt-1 max-w-[62ch] text-[13px] text-text-2">
              It covers all of {slo.service_name}. A latency SLO counts slow requests on one operation, so this one isn&apos;t measured and
              sets no zone, warning or freeze. Remove it, and create one on the operation you care about.
            </p>
          </div>
          <div className="flex flex-none gap-2">
            <Button
              ref={cardButton}
              variant="danger"
              write
              onClick={() => {
                setOpener(cardButton)
                setRemoving(true)
              }}
            >
              Remove SLO
            </Button>
            <Button write onClick={() => setCreating(true)}>
              Create SLO
            </Button>
          </div>
        </Card>
      ) : status === 'no_data' && (
        <Card className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3 border-l-[3px] border-l-nodata">
          <div className="min-w-0 flex-[1_1_280px]">
            <p className="text-[13px] font-semibold text-text">
              {/* The status line's words: "No requests served in 30 days" for an operation that stopped serving */}
              {statusDetail(slo, status, budget, new Date(), reason)}
            </p>
            <p className="mt-1 max-w-[62ch] text-[13px] text-text-2">
              {/* One that stopped serving still has spans on its charts, its calls out: it served none, rather than nothing called it. Its why line names the calls */}
              {tooFewRequests(reason) ? (
                `${subject} had too few requests in the SLO window to measure, so nothing alerts yet. `
              ) : (
                <>
                  {stoppedServing(reason)
                    ? `${subject} served no requests in the SLO window, so there is nothing to measure and nothing alerts. `
                    : `Nothing called ${subject} in the SLO window, so there is nothing to measure and nothing alerts. `}
                  If the route was renamed, remove this SLO: the SLO agent proposes one for the new route once it sees traffic.
                </>
              )}
            </p>
          </div>
          <Button
            ref={cardButton}
            variant="danger"
            write
            onClick={() => {
              setOpener(cardButton)
              setRemoving(true)
            }}
          >
            Remove SLO
          </Button>
        </Card>
      )}

      {/* Nothing below it is measured: the card says so, and an empty bar or a "0 slow" chart wouldn't */}
      {!unmeasurable && (
        <>
          <p className="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-[13px] text-text-2">
            <span>Charts and status follow the top-bar range:</span>
            <b className="font-semibold text-text">{range.label}</b>
            <span>· the burn-down always shows the {slo.window_days}-day window</span>
          </p>
          <CorrectionsNote slo={slo} range={range} fallbackFocus={menuButton} />

          <StatusSection slo={slo} warm={!!budget?.warming_up} range={range} />
          {/* One y-axis width for all its charts, so their plots, and the band on them, line up one above another */}
          <AlignedTimeCharts>
            <ChartsSection slo={slo} budget={budget} range={range} owedFocus={owedFocus} />
          </AlignedTimeCharts>
          <BurnSection slo={slo} budget={budget} now={new Date()} />
        </>
      )}

      <ModifyTargetDialog open={modifying} onClose={() => setModifying(false)} slo={slo} returnFocus={modifyButton} />
      {!unmeasurable && <AddCorrectionDialog open={correcting} onClose={() => setCorrecting(false)} slo={slo} returnFocus={menuButton} />}
      {unmeasurable && <CreateSloDialog open={creating} onClose={() => setCreating(false)} />}
      <RemoveSloDialog open={removing} onClose={() => setRemoving(false)} slo={slo} frozen={frozen} returnFocus={opener} />
    </div>
  )
}

function MoreMenu({
  slo,
  trigger,
  onAddCorrection,
  onRemove,
}: {
  slo: SloInfo
  trigger: RefObject<HTMLButtonElement>
  onAddCorrection: () => void
  onRemove: () => void
}) {
  return (
    <DropdownMenu.Root>
      <DropdownMenu.Trigger asChild>
        <Button ref={trigger} aria-label="More actions" icon={<MoreHorizontal aria-hidden="true" className="h-4 w-4" />} />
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
          {/* A person who can't stays in the menu, and the click explains; so does an SLO that isn't measured */}
          <DropdownMenu.Item asChild onSelect={onAddCorrection}>
            <Button
              write
              bare
              refuse={needsOperation(slo) ? 'needs_operation' : undefined}
              className="block w-full cursor-pointer rounded-md px-2.5 py-[7px] text-left outline-none data-[highlighted]:bg-surface-2"
            >
              Add correction
            </Button>
          </DropdownMenu.Item>
          <DropdownMenu.Separator className="my-1 h-px bg-line" />
          <DropdownMenu.Item asChild onSelect={onRemove}>
            <Button write bare className="block w-full cursor-pointer rounded-md px-2.5 py-[7px] text-left text-bad-text outline-none data-[highlighted]:bg-surface-2">
              Remove SLO
            </Button>
          </DropdownMenu.Item>
        </DropdownMenu.Content>
      </DropdownMenu.Portal>
    </DropdownMenu.Root>
  )
}

// ─── The answer row ───

function AnswerRow({
  slo,
  budget,
  status,
  reason,
}: {
  slo: SloInfo
  budget: Budget | null
  status: SloStatusCode
  /** Why it has its status: the budget's, or GET budget's beside a null budget. */
  reason: SloStatusReason | null | undefined
}) {
  const now = new Date()
  const latency = sloKind(slo) === 'latency'
  const target = latency ? formatObjective(slo.objective) : formatSloTarget('availability', slo.target)
  // warming_up can hold while an alert fires and the status reads At risk
  const warm = !!budget?.warming_up
  const warmHours = warmupHours(budget?.warming_up_until, now) ?? 0
  const coverage = formatCoverage(budget?.covered_from, slo.window_days, now)
  const coverageLine = warm ? (
    `Measured over ${warmHours ? `the last ${warmHours} h` : 'less than 1 h'} · budget warnings start ${formatWhen(budget?.warming_up_until, now)}`
  ) : coverage ? (
    <Coverage explanation={coverage.explanation}>{coverage.text}</Coverage>
  ) : (
    `Over the full ${slo.window_days}-day window`
  )

  const window = `${slo.window_days}-day window`
  const sliLabel = latency ? <Coverage explanation={LATENCY_PRECISION}>Under {thresholdText(slo)}, {window}</Coverage> : `SLI, ${window}`

  let cells
  if (status === 'no_data' || !budget) {
    // An operation that stopped serving still calls out, and its charts show it: it served none
    const none = stoppedServing(reason) ? 'No requests served' : 'No requests'
    const sliNone = tooFewRequests(reason) ? 'Too few requests' : none
    cells = (
      <>
        <Metric label="Status" value={<StatusPill status={status} />} detail={statusDetail(slo, status, budget, now, reason)} />
        <Metric
          label={sliLabel}
          value={<Muted>{needsOperation(slo) ? 'Not measured' : sliNone}</Muted>}
          detail={`${latency ? 'Objective' : 'Target'} ${target}`}
        />
        <Metric label="Budget left" value={<Muted>Not measured</Muted>} detail={needsOperation(slo) ? 'Needs an operation' : `Over the full ${window}`} />
        <Metric
          label="Burn, last 1 h"
          value={<Muted>No data</Muted>}
          // Too few requests in the window may still have some in the last hour
          detail={needsOperation(slo) ? 'Needs an operation' : tooFewRequests(reason) ? 'Too few requests to measure' : `${none} in the last hour`}
        />
      </>
    )
  } else {
    const sli = budget.sli
    const within = sli != null && sli >= slo.objective
    // p99 is a number to read: small, under the figure, and it decides nothing
    const p99 = latency ? (budget.p99_ms == null ? 'no requests in the last hour' : `p99, last hour ${formatMs(budget.p99_ms)}`) : null
    cells = (
      <>
        <Metric label="Status" value={<StatusPill status={status} />} detail={statusDetail(slo, status, budget, now, reason)} />
        <Metric
          label={sliLabel}
          // From its counts, rounded once, as the drill-down's is (formatSli)
          value={formatSli(budget)}
          compare={`vs ${target}`}
          detail={
            <>
              {warm ? (
                `Over ${warmHours ? `${warmHours} h` : 'less than 1 h'} so far`
              ) : sli == null ? (
                'No requests'
              ) : (
                <span className={within ? 'text-ok-text' : 'text-bad-text'}>
                  {latency ? (within ? 'Within objective' : 'Below objective') : within ? 'Within target' : 'Under target'}
                </span>
              )}
              {p99 && (
                <>
                  {' · '}
                  <span className="whitespace-nowrap">{p99}</span>
                </>
              )}
            </>
          }
        />
        <Metric label="Budget left" value={formatBudgetLeft(budget.budget_remaining)} tone={warm ? undefined : TONE[status]} detail={coverageLine} />
        <Metric
          label="Burn, last 1 h"
          value={budget.burn_rate == null ? <Muted>No data</Muted> : formatBurn(budget.burn_rate)}
          detail={runsOutText(status, budget)}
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
        <span>{statusSentence(slo, status, budget, now, reason)}</span>
      </p>
    </section>
  )
}

function Muted({ children }: { children: string }) {
  return <span className="text-[18px] font-medium leading-[1.3] text-text-3">{children}</span>
}

// ─── Status over the range ───

function StatusSection({ slo, warm, range }: { slo: SloInfo; warm: boolean; range: TimeRangeValue }) {
  const history = useSloStatusHistoryInRange(slo.id, { from: range.from, to: range.to })
  // No zones while warming up: every measured slice is drawn as warming up, firing or not
  const segments: StatusBarSegment[] = useMemo(
    () =>
      (history.data?.segments ?? []).map(s => ({
        ...s,
        status: warm && s.status !== 'no_data' ? 'warming_up' : s.status,
      })),
    [history.data, warm],
  )

  return (
    <Card>
      <SectionHeader
        as="h2"
        title={`Status · ${range.label}`}
        description="60 cells · worst status in each · click a cell to zoom in"
      />
      {history.isError && !history.data ? (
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
          formatSli={sloKind(slo) === 'latency' ? v => `${formatPercent(v)} under ${thresholdText(slo)}` : undefined}
        />
      )}
    </Card>
  )
}

// ─── Charts over the range ───

function stepText(seconds: number): string {
  if (seconds >= 86_400) return `${seconds / 86_400}-day`
  return seconds >= 3600 ? `${seconds / 3600} h` : `${seconds / 60} min`
}

/**
 * The chart on this page that opens a drill-down panel, by its name in the URL (?drill=). The other
 * charts' panels wait for their design; they share the band.
 */
const PANEL_CHART = { availability: 'errors', latency: 'slow' } as const

/** A range held where the charts that read it subscribe to it, rather than in the page's state. */
interface RangeStore {
  get: () => TimeChartSelection | null
  set: (range: TimeChartSelection | null) => void
  subscribe: (listener: () => void) => () => void
}

function useRangeStore(): RangeStore {
  const [store] = useState<RangeStore>(() => {
    let range: TimeChartSelection | null = null
    const listeners = new Set<() => void>()
    return {
      get: () => range,
      set: next => {
        range = next
        for (const listener of listeners) listener()
      },
      subscribe: listener => {
        listeners.add(listener)
        return () => listeners.delete(listener)
      },
    }
  })
  return store
}

/**
 * A chart on the time axis of the chart that opens the panel: it bands the range being picked there, over `selection`,
 * the open panel's. As that range changes only this draws again, with the same option, never the page and the other
 * charts: a chart handed a new option draws it again and puts away its tooltip, the one under the pointer too.
 */
function SharedBandChart({
  picking,
  selection,
  ...chart
}: Omit<TimeChartProps, 'onSelect' | 'describeSelection' | 'onPending'> & { picking: RangeStore }) {
  const range = useSyncExternalStore(picking.subscribe, picking.get)
  return <TimeChart {...chart} selection={range ?? selection} />
}

function ChartsSection({
  slo,
  budget,
  range,
  owedFocus,
}: {
  slo: SloInfo
  budget: Budget | null
  range: TimeRangeValue
  owedFocus: OwedFocus<Location>
}) {
  const latency = sloKind(slo) === 'latency'
  const panelChart = latency ? PANEL_CHART.latency : PANEL_CHART.availability
  // The cards of the charts that open a panel, by the chart's name in the URL: the open panel's card is
  // outlined and kept in view, and focus goes back to its chart when the panel closes, or when the chat that
  // opened in its place closes (useDrillState)
  const panelCards = useRef(new Map<string, HTMLDivElement>())
  // The chart a reader picks on, or, with no data in the range, the figure that says so in its place (it takes focus too)
  const chartElement = useCallback(
    (chart: string) => panelCards.current.get(chart)?.querySelector<HTMLElement>('[role="application"], [data-empty-range]') ?? null,
    [],
  )
  const drillState = useDrillState([panelChart], chartElement)
  const { drill } = drillState
  const query = useSloSeries(slo.id, { from: range.from, to: range.to }, { frozen: drill != null })
  const deploysQuery = useDeployments(slo.service_name, range.from, range.to)
  const deploys: TimeChartDeploy[] = useMemo(
    () => (deploysQuery.data ?? []).map(d => ({ at: d.deployed_at, label: d.version })),
    [deploysQuery.data],
  )

  const series = query.data
  const buckets = series?.buckets ?? []
  // A bucket with no requests has no figures: a gap, never a zero
  const measured = buckets.filter(b => b.total > 0)
  const line = (figure: (b: (typeof buckets)[number]) => number | null): ChartPoint[] => measured.map(b => [b.start, figure(b)])
  const requestTotal = measured.reduce((sum, b) => sum + b.total, 0)
  const badTotal = measured.reduce((sum, b) => sum + b.bad, 0)
  const step = series ? `${stepText(series.step_seconds)} buckets` : 'Buckets'
  const target = latency ? `Objective ${formatObjective(slo.objective)}` : `Target ${formatSloTarget('availability', slo.target)}`
  const warm = !!budget?.warming_up
  const common = {
    // The buckets' own grid: the first can start before series.from, the time it counts from
    from: series ? seriesGridStart(series) : range.start,
    to: series?.to ?? range.end,
    bucketMs: (series?.step_seconds ?? 0) * 1000,
    // The chart's now is when its figures were read, the series' as_of: one clock for which bucket is still filling up,
    // for its dashed last segment, its tooltip's and live region's "in progress" and its hatch, as for the panel's "in
    // progress", whatever the browser's clock says, and however late the page draws again (with the panel open its
    // figures are held, and the clock goes on)
    now: series ? Date.parse(series.as_of) : undefined,
    // And how long a closed bucket can still take late spans, from the same read (the platform's SETTLE): one closed
    // less than that before as_of is settling, as the drill-down's own reads report it (settling), and not hatched
    // with no requests
    settleMs: series ? series.settle_seconds * 1000 : undefined,
    deploys,
    height: 190,
  }
  // What the four cards on this read show: a refresh nobody asked for keeps a failed state on screen, and the placeholder
  // shows only on a first load and on the person's own Try again (useChartRead). A refresh that fails with the last
  // figures drawn shows the failed state in their place, as a first load that fails does. While a drill-down is open the
  // charts hold their figures, the panel's band on them, whatever the panel's read of the chart again does
  const state = useChartRead(query, { holdFigures: drill != null })

  const slis = measured.flatMap(b => (b.sli == null ? [] : [b.sli]))
  // The SLI chart's tooltip reads a bucket's SLI from its counts, rounded once, as the drill-down's figure for the
  // same bucket does (formatSli): its line is drawn from the API's
  const byStart = new Map(measured.map(b => [Date.parse(b.start), b]))
  const sliAt = (at: number, v: number) => formatSli(byStart.get(at) ?? { sli: v })
  // The axis starts a little under the target, or the lowest point, rounded down to a step
  const lowest = Math.min(slo.objective - (1 - slo.objective) * 0.6, ...slis)
  const axisStep = 10 ** Math.floor(Math.log10(Math.max(1 - lowest, 1e-6)))
  const yMin = Math.max(0, Math.floor(lowest / axisStep) * axisStep)
  // The axis holds the burn with a little room, and the lines that fit under that
  const burnMax = Math.max(1.5, ...measured.flatMap(b => (b.burn_rate == null ? [] : [b.burn_rate * 1.15])))
  const burnLines = BURN_LINES.filter(l => l <= burnMax)

  // The drill-down: the buckets a reader can pick, the panel on the picked ones, and their band on every
  // chart that shares the time axis (the budget burn-down has its own)
  const badTitle = latency ? 'Slow requests' : 'Errors'
  // Each chart's name on the page's range: its card's placeholder carries it while it holds the chart's focus. The charts
  // nobody picks on take focus from a script (takesFocus), outside the Tab order, so their card's hand-off after Try
  // again ends on them, never on the page
  const labels = {
    sli: `SLI of ${sloTitle(slo)}, ${range.label}`,
    burn: `Burn rate of ${sloTitle(slo)}, ${range.label}`,
    bad: `${badTitle} of ${sloTitle(slo)}, ${range.label}`,
    p99: `p99 of ${sloTitle(slo)}, ${range.label}`,
  }
  // The description counts in short ("1.1k errors"); the live region in full, as the panel does ("1,146 errors", "1 error")
  const badShort = (n: number) => `${formatCount(n)} ${latency ? `over ${thresholdText(slo)}` : 'errors'}`
  const badInFull = badWords(latency, thresholdText(slo)).count
  const chartFrom = toMs(common.from)
  const chartTo = toMs(common.to)
  const pickable = useMemo(
    () => chartBuckets({ series: [], from: chartFrom, to: chartTo, bucketMs: common.bucketMs }),
    [chartFrom, chartTo, common.bucketMs],
  )
  // The panel is on whole buckets of the chart as it is now. A link from a chart read at another step, or a
  // range the top bar has moved, snaps to the buckets it falls in, and the URL follows; with none of them in
  // the chart, the panel stays closed and the drill leaves the URL. Its reads would be refused otherwise
  const snapped = drill && series ? snapSelection(pickable, drill.from, drill.to) : null
  const panel = drill && snapped ? { chart: drill.chart, from: snapped.from, to: snapped.to } : null
  const { show, drop, close } = drillState
  const loaded = series != null
  const snappedFrom = snapped?.from
  const snappedTo = snapped?.to
  useEffect(() => {
    if (!drill || !loaded) return
    if (snappedFrom == null || snappedTo == null) drop()
    else if (snappedFrom !== drill.from || snappedTo !== drill.to) show(drill.chart, snappedFrom, snappedTo)
  }, [drill, loaded, snappedFrom, snappedTo, show, drop])
  const docked = useDock(panel != null, DRILL_PANEL_WIDTH)
  const dockedWidth = useDockedWidth()
  const touch = useMediaQuery('(pointer: coarse)')
  const band = panel ? { from: panel.from, to: panel.to } : null
  // A range being picked on the chart that opens the panel (a drag, or Shift and the arrow keys) is banded on the other
  // charts that share the time axis too, over the picked one's, as on that chart (SharedBandChart)
  const picking = useRangeStore()

  const cardRef = useCallback(
    (chart: string) => (el: HTMLDivElement | null) => {
      if (el) panelCards.current.set(chart, el)
      else panelCards.current.delete(chart)
    },
    [],
  )
  const panelCardRef = useMemo(() => cardRef(panelChart), [cardRef, panelChart])
  const openChart = panel?.chart
  // The panel is drawn once its chart's figures are in, so after the top bar's range has moved the page holds it back,
  // drill= still in the URL, and draws it again once they're in: whether it had focus as it went decides whether it
  // takes focus again (see DrillPanel's heldBack), and whether Escape meanwhile sends focus back to the chart
  // (escapeHeld). Closed, it's an open next time
  const heldBack = useRef<boolean | null>(null)
  // Drawn again, the panel takes focus back if it had it, and the page keeps its card in view: moves that wait for the
  // figures, so the person moving on meanwhile (any input; onMovingOn) means neither is made. The record then says the
  // panel hadn't focus as it went, so it takes none, and Escape meanwhile sends none to the chart; and the page stays
  // where they left it as the panel comes back
  const movedOnWhileHeld = useRef(false)
  useEffect(() => {
    if (!drill) {
      heldBack.current = null
      movedOnWhileHeld.current = false
    }
  }, [drill])
  // Listening from the draw that holds it back, the one the panel goes in (it has set the record as it went, a moment
  // before), until the draw that brings it back or closes the drill. Only for a panel that went: one never drawn (a link
  // to it, loading) opens once it's in, and waits for nothing it had
  const holding = drill != null && panel == null
  useLayoutEffect(() => {
    if (!holding || heldBack.current == null) return
    movedOnWhileHeld.current = false
    return onMovingOn(() => {
      if (heldBack.current != null) heldBack.current = false
      movedOnWhileHeld.current = true
    })
  }, [holding])

  // The page narrows beside the docked panel and its charts go to one column: keep the picked chart's card in
  // view, its time axis too. In the frame after the page has made room, since that moves the card again. Not as the
  // panel is drawn again after the person moved on while it was held back: the page stays where they left it, as the
  // panel comes and as the page makes room for it (the dock's width set, a draw later); done with once it has
  useEffect(() => {
    if (openChart == null) return
    const movedOn = movedOnWhileHeld.current
    if (!docked || dockedWidth > 0) movedOnWhileHeld.current = false
    if (movedOn || !docked || typeof window.requestAnimationFrame !== 'function') return
    const frame = window.requestAnimationFrame(() => panelCards.current.get(openChart)?.scrollIntoView?.({ block: 'nearest' }))
    return () => window.cancelAnimationFrame(frame)
  }, [docked, dockedWidth, openChart])

  // Zoom page to this closes the panel as the page reads its new range, and so do Close and Esc with the top bar's range
  // on its way as they close it: the chart's card holds a placeholder until that's in. Focus a close owes goes to the
  // chart once it's back, unless the person has moved on meanwhile (any input): this pays what waits
  // with focus fallen to the page (after Zoom page to this, or the sheet, a dialog, gone). A close from the docked panel
  // owes nothing that waits once its focus is in the card: it puts focus on the chart at once, and the chart's
  // placeholder keeps it and hands it to the chart on the new range, in place, with no scroll (ChartCard), so an input
  // after that moves nothing. Where the placeholder comes in a later task than the close (the router draws the new
  // range in a transition), the move to it waits, and the same rule holds: the person moving on before then
  // (OwedFocus's movedOn) means the card hands none of that focus to its placeholder. The router moves to the new range
  // in a transition, so the page can draw again before that with the panel still open and focus still on its button (a
  // read coming in), or with the panel closed already (Esc, or the chat opening, as the zoom was on its way) and focus
  // on the chart about to give way to its placeholder: that waits for the router to draw the new range, a new location.
  // With the ring or without, as the close came (focusBack); after Zoom page to this, as the browser decides. Only while
  // the chart's figures are on their way: once its read has failed, the chart a later read brings in (Try again, or the
  // chart's own refresh) comes with no close of its own, maybe long after, so nothing owed puts focus there (focus the
  // card itself holds, on Try again, it hands on as its own). What's owed
  // is the SLO page's (SloDetail's), not this section's: a close made with the browser gone on to another SLO's entry
  // is paid to the chart of the page that settles, the one that opens a panel, whether the page keeps this section for
  // that SLO (its budget already read) or draws it anew once that's in
  const location = useLocation()
  const chartFailed = state.error != null
  useEffect(() => {
    // Drawn where a close was going: what the person did since that close is done with (OwedFocus's movedOn), after the
    // chart's card has read it in this very draw
    owedFocus.settle(location)
    const owed = owedFocus.owed()
    if (owed == null) return
    if (chartFailed) {
      owedFocus.drop()
      return
    }
    if (owed.on === location || panel) return
    const focused = document.activeElement
    if (focused && focused !== document.body) {
      owedFocus.drop()
      return
    }
    const el = chartElement(panelChart)
    if (!el) return
    owedFocus.drop()
    focusBack(el, owed.by)
  })
  // A close moves focus only when focus was in a panel that closed, with no exception.
  // Close, and Esc with focus in the docked panel, put focus on the chart before they close it (DockedPanel's
  // dismiss); Esc with focus anywhere else on the page, the chart included, closes it and leaves focus where it is, its
  // ring as it was, and owes nothing. With a range on its way, focus the close put on the chart stays with the chart's
  // card, on its placeholder, then on the chart once it's in; owed only by a close from the panel whose chart took focus,
  // so a docked close whose chart took none owes none. The sheet, a dialog, always has focus as it goes, and
  // gives it back to the chart once it has gone (onCloseAutoFocus): the chart that's there then, or, with none, the one
  // that comes in. The chat opening closes the panel with the drill's own close, and puts focus in its question box. Esc
  // or Close with the browser gone on to another page's entry the router has still to
  // draw (another SLO's drill-down, a link or Back or Forward to it): the panel goes with its page, and the drill-down
  // that entry names is closed too, as its X will close it once drawn, so none opens as that page comes in, as the
  // chat's ways close it. A close never ends with a drill-down opening
  const closeLinked = useLinkedDrillClose()
  const closePanel = useCallback(
    (by: ClosedBy, fromPanel: boolean) => {
      if (openChart != null && fromPanel && (!docked || document.activeElement === chartElement(openChart))) owedFocus.owe(location, by)
      return close() || closeLinked()
    },
    [openChart, docked, location, close, chartElement, closeLinked, owedFocus],
  )
  // Escape with the panel held back, the URL naming it (its chart's figures on their way after the top bar's range has
  // moved, or as a link to it loads; its chart's read failed): the URL's hold takes the key, no panel drawn to take it,
  // and closes it with this, as the X closes it. Had the panel focus as it went, nothing taking it since (focus fell to
  // the page), focus goes back to the chart once that's in, as the X sends it there, with the ring: a key's close.
  // Focus put somewhere else before the key stays there, as the panel drawn again would leave it, and so
  // does focus left on the page by a person who moved on before the key (a wheel, a pointer pressed, another key: the
  // record says false then, as the panel drawn again would read it); and as
  // for the X, the page waits for the chart only while its figures are on their way (see above): focus somewhere else
  // as the page next draws stays there, and a read that has failed is owed nothing. An Escape that closes nothing (the
  // browser gone on to another page's entry that names no drill-down) owes nothing either: no panel closed, so focus
  // stays where it is
  const escapeHeld = useCallback(() => {
    const focused = document.activeElement
    const had = heldBack.current === true && (focused == null || focused === document.body)
    const closed = closePanel('escape', false)
    if (closed && had) owedFocus.owe(location, 'escape')
    return closed
  }, [location, closePanel, owedFocus])
  useHeldDrillEscape(drill != null && panel == null ? escapeHeld : null)

  /** A pick on a chart opens that chart's panel on its whole buckets, or moves the open one there. */
  const pickOn = (chart: string) => (from: Date, to: Date) => {
    const picked = snapSelection(pickable, from.getTime(), to.getTime())
    if (picked) drillState.show(chart, picked.from, picked.to)
  }
  // What the chart's live region reads after the time: "897 errors", "1 error"
  const describeBad = (from: Date, to: Date) => {
    const inside = measured.filter(b => {
      const at = Date.parse(b.start)
      return at >= from.getTime() && at < to.getTime()
    })
    return inside.length ? badInFull(inside.reduce((sum, b) => sum + b.bad, 0)) : NO_DATA
  }
  // The panel reads the chart again once, when a closed bucket's figures moved or the SLO was edited
  const { refetch: refetchQuery } = query
  const refetchSeries = useCallback(() => void refetchQuery(), [refetchQuery])
  const earlier = panel && moveSelection(pickable, panel.from, panel.to, -1)
  const later = panel && moveSelection(pickable, panel.from, panel.to, 1)

  return (
    // Columns of minmax(0, 1fr), never a bare grid's auto column. A canvas stays as wide as it was last drawn
    // until its chart is narrower, and an auto column is no narrower than its items' content: as the page
    // narrows beside the panel, the column would hold the charts at their old width, under the panel
    <div className={cn('grid grid-cols-1 gap-3.5', !docked && 'lg:grid-cols-2')}>
      <BurnDownCard slo={slo} budget={budget} warm={warm} />
      <ChartCard
        title={latency ? `Requests under ${thresholdText(slo)}` : 'Availability (SLI)'}
        description={`${step} · ${target.toLowerCase()}`}
        label={timeChartName(labels.sli, false)}
        {...state}
      >
        <SharedBandChart
          picking={picking}
          {...common}
          label={labels.sli}
          takesFocus
          series={[{ name: 'SLI', points: line(b => b.sli), tone: warm ? 'text-3' : 'accent', formatPoint: sliAt }]}
          target={{ value: slo.objective, label: target, labelBelow: latency }}
          formatValue={v => formatPercent(v)}
          yMin={yMin}
          yMax={1}
          selection={band}
        />
      </ChartCard>
      <ChartCard title="Burn rate" description={`${step} · ${burnLinesText(burnLines)}`} label={timeChartName(labels.burn, false)} {...state}>
        <SharedBandChart
          picking={picking}
          {...common}
          label={labels.burn}
          takesFocus
          series={[{ name: 'Burn rate', points: line(b => b.burn_rate), tone: warm ? 'text-3' : 'accent' }]}
          lines={burnLines.map(l => ({ value: l, label: `${l}×` }))}
          formatValue={formatBurn}
          yMin={0}
          yMax={burnMax}
          selection={band}
        />
      </ChartCard>
      <ChartCard
        ref={panelCardRef}
        title={badTitle}
        description={
          measured.length
            ? `${step} · ${badShort(badTotal)} in ${formatCount(requestTotal)} requests · ${touch ? TAP_FOR_DETAILS : CLICK_FOR_DETAILS}`
            : step
        }
        selected={openChart === panelChart}
        // Scrolled in under the top bar, and with room below for its outline
        className="scroll-mb-2 scroll-mt-14"
        label={timeChartName(labels.bad, true)}
        // Focus a close put on the chart, let go by the person before the chart gave way, isn't handed on
        focusLetGo={owedFocus.movedOn}
        {...state}
      >
        <TimeChart
          {...common}
          label={labels.bad}
          series={[{ name: badTitle, points: line(b => b.bad), tone: 'text-3' }]}
          formatValue={formatCount}
          yMin={0}
          yWhole
          onSelect={pickOn(panelChart)}
          selection={band}
          onPending={picking.set}
          describeSelection={describeBad}
        />
      </ChartCard>
      {latency && (
        // To read alongside: no target line, because it decides nothing. Beside the docked panel the grid has
        // one column, and a span of two would add a second. min-w-0, as every card has it, for the same reason
        // as the grid's columns: its canvas was drawn across both
        <div className={cn('min-w-0', !docked && 'lg:col-span-2')}>
          <ChartCard
            title="p99 latency"
            description={`${step} · to read alongside; the SLO counts slow requests, not this line`}
            label={timeChartName(labels.p99, false)}
            {...state}
          >
            <SharedBandChart
              picking={picking}
              {...common}
              label={labels.p99}
              takesFocus
              series={[{ name: 'p99', points: line(b => b.p99_ms), tone: warm ? 'text-3' : 'accent' }]}
              formatValue={formatMs}
              yMin={0}
              selection={band}
            />
          </ChartCard>
        </div>
      )}
      {panel && series && (
        <SloDrillPanel
          slo={slo}
          series={series}
          from={panel.from}
          to={panel.to}
          pageDeploys={{
            data: deploysQuery.data,
            pending: deploysQuery.isPending,
            from: range.start.getTime(),
            to: range.end.getTime(),
            readAt: deploysQuery.dataUpdatedAt,
          }}
          refetchChart={refetchSeries}
          panel={{
            chart: badTitle,
            subject: sloTitle(slo),
            when: selectionText(panel.from, panel.to, common.bucketMs),
            length: selectionLength(panel.from, panel.to, common.bucketMs),
            // Against the frozen chart's own now: its last bucket was filling up then
            inProgress: panel.to > Date.parse(series.as_of),
            docked,
            onEarlier: earlier ? () => drillState.show(panel.chart, earlier.from, earlier.to) : undefined,
            onLater: later ? () => drillState.show(panel.chart, later.from, later.to) : undefined,
            onClose: closePanel,
            // With nothing to zoom to (the selection starts at now) the panel stays open, and focus where it is
            onZoom: () => {
              if (drillState.zoom(panel.from, panel.to)) owedFocus.owe(location, null)
            },
            onCopyLink: () => void copyDrillLink(drillState.link({ from: range.from, to: range.to }, new Date(chartTo))),
            returnFocus: () => chartElement(panel.chart),
            handedOff: drillState.handedOff,
            heldBack,
          }}
        />
      )}
    </div>
  )
}

/** The budget as of each step: always the SLO's own window, whatever the top bar says. */
function BurnDownCard({ slo, budget, warm }: { slo: SloInfo; budget: Budget | null; warm: boolean }) {
  const query = useSloBudgetHistory(slo.id)
  // As for the charts on the page's range (useChartRead): its own minute refetch keeps a failed state on screen
  const read = useChartRead(query)
  const now = new Date()
  const points = query.data?.points ?? []
  const last = points[points.length - 1]
  const to = last ? Date.parse(last.at) : now.getTime()
  const note = query.data ? budgetHistoryNote(query.data, now) : null
  // Where the status turns At risk: the service's yellow line, the one the Error Budget agent's zones read
  const line = atRiskLine(budget)
  const label = `Error budget left of ${sloTitle(slo)}, ${slo.window_days}-day window`
  return (
    <ChartCard
      title="Error budget left"
      description={`always the ${slo.window_days}-day SLO window${note ? ` · ${note}` : ''}`}
      {...read}
      label={timeChartName(label, false)}
    >
      <TimeChart
        readings
        label={label}
        takesFocus
        from={to - slo.window_days * 86_400_000}
        to={to}
        bucketMs={(query.data?.step_seconds ?? 0) * 1000}
        height={190}
        series={[
          {
            name: 'Budget left',
            points: points.map(p => [p.at, p.budget_remaining == null ? null : Math.max(0, p.budget_remaining)]),
            tone: warm ? 'text-3' : 'accent',
            endLabel: last?.budget_remaining == null ? undefined : formatBudgetLeft(last.budget_remaining),
          },
        ]}
        // No zones while warming up, so no line for one
        target={budget?.warming_up ? undefined : { value: line, label: atRiskMarker(line) }}
        formatValue={formatBudgetLeft}
        formatAxis={v => `${Math.round(v * 100)}%`}
        yMin={0}
        yMax={1}
        yInterval={0.25}
      />
    </ChartCard>
  )
}

// ─── Burn-rate alerts ───

function BurnSection({ slo, budget, now }: { slo: SloInfo; budget: Budget | null; now: Date }) {
  const rows = budget?.burn_windows
  const asOf = budget?.stale_since && budget.computed_at ? ` · figures from ${formatWhen(budget.computed_at, now)}` : ''
  return (
    <Card>
      <SectionHeader
        as="h2"
        title="Burn-rate alerts"
        description={`firing when both windows are over the threshold on enough ${slo.bad_noun} · the rows the agent alerts on${asOf}`}
      />
      {rows?.length ? (
        <BurnTable rows={rows} slo={slo} />
      ) : (
        <p className="text-[13px] text-text-2">
          {budget ? "The burn rates appear after the SLO agent's next run." : 'Nothing measured, so there are no burn rates to show.'}
        </p>
      )}
    </Card>
  )
}

// ─── Corrections ───

/**
 * Corrections come out of the budget and burn rates, and stay in the status bar and charts,
 * which show what the service did. They can disagree over the same outage, so say why. Each
 * can be removed from here, after one question.
 */
function CorrectionsNote({ slo, range, fallbackFocus }: { slo: SloInfo; range: TimeRangeValue; fallbackFocus: RefObject<HTMLElement> }) {
  const { data } = useSloCorrectionWindows(slo.id)
  const [removing, setRemoving] = useState<CorrectionWindowInfo | null>(null)
  const opener = useRef<HTMLButtonElement | null>(null)
  const from = range.start.getTime()
  const to = range.end.getTime()
  const inView = (data ?? []).filter(c => Date.parse(c.end) > from && Date.parse(c.start) < to)
  const ask = (c: CorrectionWindowInfo, link: HTMLButtonElement) => {
    opener.current = link
    setRemoving(c)
  }
  const dialog = (
    <RemoveCorrectionDialog
      correction={removing}
      onClose={() => setRemoving(null)}
      slo={slo}
      // The link goes with its correction
      returnFocus={() => (opener.current?.isConnected ? opener.current : fallbackFocus.current)}
    />
  )
  if (!inView.length) return dialog
  const first = inView[0]
  const one = inView.length === 1 && first
  const what = one ? `The correction from ${formatAt(first.start)} to ${formatAt(first.end)} is` : `${inView.length} corrections in this range are`
  return (
    <div className="text-[13px] text-text-2">
      <p>
        {what} left out of the budget and burn{NBHY}rate alerts. The status bar and charts{sloKind(slo) === 'latency' ? ', p99 included,' : ''} still show
        what the service did.{one && <> <RemoveLink correction={first} onAsk={ask} /></>}
      </p>
      {!one && (
        <ul className="mt-1 grid list-none gap-0.5 p-0">
          {inView.map(c => (
            <li key={c.id} className="break-words">
              {formatAt(c.start)} to {formatAt(c.end)} · {c.reason} · <RemoveLink correction={c} onAsk={ask} />
            </li>
          ))}
        </ul>
      )}
      {dialog}
    </div>
  )
}

/** A viewer sees it too, and a click explains. */
function RemoveLink({ correction, onAsk }: { correction: CorrectionWindowInfo; onAsk: (c: CorrectionWindowInfo, link: HTMLButtonElement) => void }) {
  return (
    <Button write bare onClick={e => onAsk(correction, e.currentTarget)} className="font-medium text-accent-text hover:underline">
      Remove correction
    </Button>
  )
}
