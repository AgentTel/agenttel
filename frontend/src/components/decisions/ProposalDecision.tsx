import { useId, useRef, useState, type FormEvent, type KeyboardEvent, type ReactNode } from 'react'
import { Info } from 'lucide-react'
import type { SloProposalInfo, SloProposalRisk, SloRules, WordedBy as WordedByValue } from '../../api/client'
import { formatBudgetLeft, formatDataSpan, formatHours, formatMs, formatObjective, formatPercent, formatRelativeTime, formatTarget, formatThreshold, formatWhen } from '../../lib/format'
import { cn } from '@/lib/utils'
import { Button } from '@/ui/Button'
import { DecisionCard } from '@/ui/DecisionCard'
import { Pill, type PillDot, type PillTone } from '@/ui/Pill'
import { StatusPill } from '@/ui/Pill'
import { useWriteAccess } from '@/ui/WriteAccess'
import { WordedBy } from '@/ui/WordedBy'
import {
  burnText,
  criticalCanFire,
  lowestFiringObjective,
  parseObjective,
  shareSpan,
  useCriticalBurnRate,
  useSloPreview,
  useSloRules,
} from '../slo/sloForm'
import { alertName } from '../slo/sloText'
import { opLabel, sloCount, useDecisionActions, type TargetChanges } from './useDecisionActions'
import { useAgentNames, type ProposalItem } from './useDecisionQueue'

// Provisional wears Warming up's tone and dot: under a day of data is a state to wait out, not a worry
const RISK: Record<SloProposalRisk, { label: string; tone: PillTone; dot: PillDot }> = {
  roomy: { label: 'Roomy', tone: 'ok', dot: 'solid' },
  tight: { label: 'Tight', tone: 'warn', dot: 'solid' },
  risky: { label: 'Risky', tone: 'bad', dot: 'solid' },
  provisional: { label: 'Provisional', tone: 'wu', dot: 'hollow' },
}

/**
 * The rule behind a proposal's risk word, as the backend's `risk_of` applies it: a proposal with
 * a share read from recent traffic goes by that, of either kind; one without, by its hourly backtest.
 */
export function riskRule(p: Pick<SloProposalInfo, 'observed_share'>): string {
  return p.observed_share != null
    ? 'Roomy: at least half the error budget left on recent traffic, with enough requests to judge. Tight: less than that. Risky: 10% or less. Provisional: under 24 h of data, with more than 10% of the budget left.'
    : 'Roomy: within target in 99% of past hours or more, with at least half the error budget left. Tight: within target in 95% of past hours or more. Risky: less, or 10% of the budget or less. Provisional: under 24 h of data, with more than 10% of the budget left or none to read.'
}

/** The rule behind a card's overall word: that of the proposal which set it. */
export function itemRiskRule(item: Pick<ProposalItem, 'proposals' | 'risk'>): string {
  return riskRule(item.proposals.find(p => p.risk === item.risk) ?? item.proposals[0]!)
}

export function RiskPill({ risk, rule }: { risk: SloProposalRisk; rule: string }) {
  const { label, tone, dot } = RISK[risk]
  return (
    <span title={rule}>
      <Pill tone={tone} dot={dot}>
        {label}
      </Pill>
    </span>
  )
}

const isAvailability = (p: SloProposalInfo) => p.slo_type === 'availability'

/** A target as it was set, in its unit: "99.9%", "725 ms". */
function targetText(p: SloProposalInfo, value: number) {
  return isAvailability(p) ? formatTarget('availability', value) : formatThreshold(value)
}

/** When its share was read: a person's edit reads it again, as does each re-check. */
function shareReadAt(p: SloProposalInfo): string {
  const times = [p.created_at, p.rechecked_at, p.target_edited ? p.updated_at : null].filter((t): t is string => !!t)
  return times.reduce((a, b) => (Date.parse(b) > Date.parse(a) ? b : a))
}

/** "the last 14 days", as the reason says it: what the share counted. */
function shareSpanText(p: SloProposalInfo) {
  return shareSpan(p.observed_share_from, shareReadAt(p), p.observed_share_days ?? 14)
}

/** " (99.40% over the last 14 days)": what it measures, over the span it names, never "now". */
function shareText(p: SloProposalInfo): ReactNode {
  if (p.observed_share == null) return null
  return (
    <span className="text-text-3">
      {' '}
      ({formatPercent(p.observed_share)} over {shareSpanText(p)})
    </span>
  )
}

function targetLine(p: SloProposalInfo): ReactNode {
  if (!isAvailability(p)) {
    return (
      <>
        <b>{p.statement}</b>
        {shareText(p)}
      </>
    )
  }
  return (
    <>
      <b>{formatTarget('availability', p.proposed_target)}</b> of requests succeed
      {p.observed_share != null ? shareText(p) : p.observed_baseline > 0 && (
        <span className="text-text-3" title={p.data_hours ? `Over the ${formatDataSpan(p.data_hours)} of data behind it` : undefined}>
          {' '}
          (measured {formatPercent(p.observed_baseline)})
        </span>
      )}
    </>
  )
}

/**
 * What a target too low for the critical alert can't do, said before Accept: "At 90% the critical alert can't fire:
 * even a full outage spends this budget at 10×, under the 14.4× it needs. At 93.1% or higher it can." A latency
 * proposal says it of its objective. Null when it can fire, or while the alert's burn rate loads.
 */
export function criticalAlertNote(p: SloProposalInfo, burnRate: number | undefined): string | null {
  const objective = isAvailability(p) ? p.proposed_target : p.objective
  if (burnRate == null || !(objective > 0 && objective < 1) || criticalCanFire(objective, burnRate)) return null
  const spent = burnText(1 / (1 - objective))
  const needs = `under the ${burnText(burnRate)} it needs. At ${formatObjective(lowestFiringObjective(burnRate))} or higher it can.`
  return isAvailability(p)
    ? `At ${formatTarget('availability', objective)} the critical alert can't fire: even a full outage spends this budget at ${spent}, ${needs}`
    : `At a ${formatObjective(objective)} objective the critical alert can't fire: even with every request slow, this budget burns at ${spent}, ${needs}`
}

function AlertNote({ text }: { text: string }) {
  return (
    <span className="mt-0.5 flex items-start gap-1 text-[12.5px] text-text-2">
      <Info aria-hidden="true" className="mt-[2px] h-3.5 w-3.5 shrink-0" />
      <span>{text}</span>
    </span>
  )
}

/** "99.92% · 99.30% under 8 ms · p99 6.2 ms": p99 stays on the card as evidence, and decides nothing. */
function baselineText(proposals: SloProposalInfo[]) {
  return proposals
    .flatMap(p => {
      if (isAvailability(p)) return p.observed_baseline > 0 ? [formatPercent(p.observed_baseline)] : []
      return [
        p.observed_share != null ? `${formatPercent(p.observed_share)} under ${formatThreshold(p.proposed_target)}` : '',
        p.observed_baseline > 0 ? `p99 ${formatMs(p.observed_baseline)}` : '',
      ].filter(Boolean)
    })
    .join(' · ')
}

function typeName(p: SloProposalInfo) {
  return isAvailability(p) ? 'Availability' : 'Latency'
}

/**
 * The API's own figure, as its reason says it, and what it's over: "20% over the last 14 days".
 * Availability without a share yet has it at its baseline.
 */
function budgetLeftText(p: SloProposalInfo, left: number) {
  // Already whole: the round only takes off the float's tail (0.29 * 100)
  const pct = `${Math.round(left * 100)}%`
  return p.observed_share == null && isAvailability(p)
    ? `${pct} at the measured ${formatPercent(p.observed_baseline)}`
    : `${pct} over ${shareSpanText(p)}`
}

/** The proposal's age and freshness: "proposed 4 days ago · re-checked 2 hours ago". */
function freshness(item: ProposalItem): string {
  const first = item.proposals.reduce((a, b) => (a.created_at < b.created_at ? a : b))
  const checks = item.proposals.map(p => p.rechecked_at).filter((t): t is string => !!t)
  const last = checks.length ? checks.reduce((a, b) => (a > b ? a : b)) : null
  return [`proposed ${formatRelativeTime(first.created_at)}`, last && `re-checked ${formatRelativeTime(last)}`].filter(Boolean).join(' · ')
}

type CardCadence = 'hourly' | 'daily' | 'mixed'

/**
 * How often the agent re-checks the card, as the API says it of each proposal (`recheck_every`): hourly or daily when
 * it says the same of all of them, else mixed. Nothing here works it out from a proposal's type or its data. A mixed
 * card is an availability proposal re-checked hourly beside a latency one re-checked daily: the API gives hourly to
 * availability proposals only, and the agent keeps one waiting proposal of each type for an operation.
 */
function cardCadence(item: ProposalItem): CardCadence {
  const hourly = item.proposals.filter(p => p.recheck_every === 'hourly').length
  return hourly === item.proposals.length ? 'hourly' : hourly === 0 ? 'daily' : 'mixed'
}

/** The Data row's words after its span, for a provisional card. */
const PROVISIONAL_NOTE: Record<CardCadence, string> = {
  hourly: ' · provisional: under 24 h, so the agent re-checks it hourly',
  daily: ' · provisional: under 24 h, so the agent re-checks it daily',
  mixed: ' · provisional: under 24 h, so the agent re-checks availability hourly and latency daily',
}

/** The Re-checked row before the first re-check. */
const NOT_RECHECKED: Record<CardCadence, string> = {
  hourly: 'Not yet. The agent re-checks it hourly until it has 24 h of data.',
  daily: 'Not yet. The agent re-checks waiting proposals daily.',
  mixed: 'Not yet. The agent re-checks availability hourly until it has 24 h of data, and latency daily.',
}

function evidence(item: ProposalItem) {
  const rows: { term: string; detail: ReactNode }[] = []
  const hours = Math.max(...item.proposals.map(p => p.data_hours ?? 0))
  const provisional = item.proposals.some(p => p.provisional)
  const cadence = cardCadence(item)
  if (hours > 0) {
    rows.push({ term: 'Data', detail: `${formatDataSpan(hours)} of traffic${provisional ? PROVISIONAL_NOTE[cadence] : ''}` })
  }
  const baseline = baselineText(item.proposals)
  if (baseline) rows.push({ term: 'Baseline', detail: baseline })
  for (const p of item.proposals) {
    if (p.observed_budget_left != null) rows.push({ term: `${typeName(p)} budget left`, detail: budgetLeftText(p, p.observed_budget_left) })
  }
  for (const p of item.proposals) {
    if (p.met_pct != null) {
      rows.push({ term: `${typeName(p)} backtest`, detail: `Within target in ${Math.floor(p.met_pct)}% of past hours` })
    }
  }
  for (const p of item.proposals) {
    if (p.previous_target != null) {
      rows.push({
        term: 'Changed',
        detail: `The ${isAvailability(p) ? 'availability target' : 'latency threshold'} was ${targetText(p, p.previous_target)} before the last re-check`,
      })
    }
  }
  const rechecked = item.proposals.map(p => p.rechecked_at).filter((t): t is string => !!t)
  rows.push({
    term: 'Re-checked',
    detail: rechecked.length ? formatWhen(rechecked.reduce((a, b) => (a > b ? a : b))) : NOT_RECHECKED[cadence],
  })
  for (const p of item.proposals) {
    if (p.reasoning) rows.push({ term: `Why ${typeName(p).toLowerCase()}`, detail: <span className="whitespace-pre-line">{p.reasoning}</span> })
  }
  // One row when both of the card's words go by one rule, else one for each
  const rated = item.proposals.filter(p => p.risk)
  const rules = new Set(rated.map(riskRule))
  if (rules.size === 1) rows.push({ term: 'Risk words', detail: riskRule(rated[0]!) })
  else for (const p of rated) rows.push({ term: `${typeName(p)} risk words`, detail: riskRule(p) })
  return rows
}

export interface DecisionItemProps {
  /** Called when a verb took the card out of the queue: the list moves focus on. */
  onDecided?: () => void
  /** Called after Undo has put the card back: the list puts focus on it. */
  onRestored?: () => void
  /** The card title's heading level: DecisionCard's, h3 by default. */
  as?: 'h2' | 'h3'
}

export function ProposalDecision({ item, onDecided, onRestored, as }: { item: ProposalItem } & DecisionItemProps) {
  const raw = useDecisionActions()
  const hooks = { onUndo: onRestored }
  // A repeat (a double click, a held key) is ignored, and doesn't move focus either
  const then = (taken: boolean) => {
    if (taken) onDecided?.()
  }
  const actions = {
    accept: (i: ProposalItem, changes?: TargetChanges) => then(raw.accept(i, changes, hooks)),
    snooze: (i: ProposalItem) => then(raw.snooze(i, hooks)),
    dismiss: (i: ProposalItem) => then(raw.dismiss(i, hooks)),
  }
  const card = useRef<HTMLDivElement>(null)
  const closeEditor = () => {
    setEditing(false)
    // Back to the button that opened it
    requestAnimationFrame(() => card.current?.querySelector<HTMLElement>('[data-decision-action="secondary"]')?.focus())
  }
  const agentName = useAgentNames()
  const burnRate = useCriticalBurnRate()
  const [editing, setEditing] = useState(false)
  const n = item.proposals.length

  // The accent's blue: a change is news, not a state (green, amber and red are SLO state only)
  const changed = item.proposals.filter(p => p.previous_target != null)
  const wordedBy = cardWordedBy(item.proposals)
  const meta = (
    <>
      creates {sloCount(n)} · {freshness(item)}
      {wordedBy && <> · <WordedBy by={wordedBy} /></>}
      {changed.length > 0 && (
        <span className="text-accent-text">
          {' · changed since proposed: '}
          {changed.map(p => `${isAvailability(p) ? 'availability' : 'threshold'} was ${targetText(p, p.previous_target!)}`).join(', ')}
        </span>
      )}
    </>
  )

  return (
    <div ref={card}>
    <DecisionCard
      as={as}
      agent={agentName(item.agentId)}
      meta={meta}
      title={opLabel(item)}
      lines={item.proposals.map(p => {
        const note = criticalAlertNote(p, burnRate)
        return {
          content: (
            <>
              {targetLine(p)}
              {note && <AlertNote text={note} />}
            </>
          ),
          aside: p.risk ? <RiskPill risk={p.risk} rule={riskRule(p)} /> : undefined,
        }
      })}
      evidence={evidence(item)}
      accept={{ label: 'Accept', onClick: () => actions.accept(item) }}
      secondary={{ label: 'Change target', onClick: () => setEditing(true) }}
      notNow={[
        { label: 'Ask again in 7 days', onSelect: () => actions.snooze(item) },
        { label: "Don't propose this again", onSelect: () => actions.dismiss(item) },
      ]}
      editor={
        editing ? (
          <ChangeTargets
            item={item}
            onCancel={closeEditor}
            onAccept={changes => {
              setEditing(false)
              actions.accept(item, changes)
            }}
          />
        ) : undefined
      }
    />
    </div>
  )
}

/* ---------- Change target ---------- */

/** What the person types, in the units they read: percent for availability, ms for a threshold. */
function editValue(p: SloProposalInfo) {
  return isAvailability(p) ? String(Number((p.proposed_target * 100).toFixed(3))) : String(Number(p.proposed_target.toFixed(3)))
}

/** A latency proposal's objective as it's typed: "99" for 0.99. */
function editObjective(p: SloProposalInfo) {
  return String(Number((p.objective * 100).toFixed(3)))
}

/** The fields' starting text: the target by proposal id, a latency objective by `${id}:objective`. */
function startingText(proposals: SloProposalInfo[]): Record<string, string> {
  return Object.fromEntries(
    proposals.flatMap(p => [[p.id, editValue(p)], ...(isAvailability(p) ? [] : [[`${p.id}:objective`, editObjective(p)]])]),
  )
}

/**
 * What was typed, as a number: "99.9", "99,9 %" (a decimal comma), "725ms", and
 * "1,500" or "60,000 ms" with grouping commas. Anything else is NaN.
 */
export function parseTarget(text: string) {
  let s = text.trim().replace(/\s*(%|ms)\s*$/i, '')
  // Grouping commas: 1-3 digits, then groups of exactly three ("1,500", "12,345.6"), not "0,995"
  if (/^[1-9]\d{0,2}(,\d{3})+(\.\d+)?$/.test(s)) s = s.replace(/,/g, '')
  else s = s.replace(',', '.')
  return /^(\d+(\.\d+)?|\.\d+)$/.test(s) ? Number(s) : NaN
}

/** The window an accepted SLO gets. */
const ACCEPTED_WINDOW_DAYS = 30
const WINDOW_MINUTES = ACCEPTED_WINDOW_DAYS * 24 * 60

interface Check {
  error?: string
  live?: ReactNode
  /** The value in the API's units, when it's valid. */
  value?: number
}

/** What the editor adds when a target or objective typed is too low for the critical alert. */
function noFastAlert(objective: number, burnRate: number | undefined, what: 'target' | 'objective'): string {
  return burnRate != null && !criticalCanFire(objective, burnRate) ? ` At this ${what} the critical alert can't fire.` : ''
}

/**
 * An availability target, or a latency threshold, against the API's rules (none yet while they load). `burnRate`: the
 * critical alert's, to say when a target typed is too low for it to fire.
 */
export function checkTarget(p: SloProposalInfo, text: string, rules?: SloRules, burnRate?: number): Check {
  const v = parseTarget(text)
  if (isAvailability(p)) {
    const range = rules?.availability_target
    if (Number.isNaN(v)) return { error: 'Enter a percentage, such as 99.9.' }
    if (v > 0 && v < 1) return { error: `That looks like a fraction. Did you mean ${Number((v * 100).toFixed(3))}%?` }
    if (range && (v < range.min * 100 - 1e-9 || v > range.max * 100 + 1e-9)) {
      return { error: `Enter a target between ${formatObjective(range.min)} and ${formatObjective(range.max)}.` }
    }
    const target = v / 100
    return {
      value: target,
      live: `Allows ${Number((100 - v).toFixed(3))}% of requests to fail, about ${formatHours(((1 - target) * WINDOW_MINUTES) / 60)} of full outage in 30 days.${noFastAlert(target, burnRate, 'target')}`,
    }
  }
  if (Number.isNaN(v)) return { error: 'Enter a time in ms, such as 725.' }
  const min = rules?.latency_threshold_min_ms
  if (min != null ? v < min : v <= 0) return { error: min != null ? `Enter a time of at least ${min} ms.` : 'Enter a time above 0 ms.' }
  return { value: v, live: 'A request slower than this counts against the budget.' }
}

export function checkObjective(text: string, rules?: SloRules, burnRate?: number): Check {
  const { value, error } = parseObjective(text, rules)
  if (value == null) return { error }
  return { value, live: `Allows ${formatObjective(1 - value)} of requests to be slower.${noFastAlert(value, burnRate, 'objective')}` }
}

/**
 * What accepting at these figures would leave now, over the span it was measured on, in the words the card names
 * its share's span with: "99.9% under 8 ms would leave 0% of the budget over the last 9 days: Breached". That span
 * is the preview's own: the SLO window read to now, from its first request (`covered_from`) when that's inside it.
 * The card's share was read over 14 days to when it was made or re-checked, so the two can differ.
 */
function EditorPreview({ p, target, objective }: { p: SloProposalInfo; target?: number; objective?: number }) {
  const latency = !isAvailability(p)
  const preview = useSloPreview(
    target != null && (!latency || objective != null)
      ? {
          service_name: p.service_name,
          operation_name: p.operation_name,
          slo_type: p.slo_type,
          target,
          ...(latency ? { objective } : {}),
          window_days: ACCEPTED_WINDOW_DAYS,
        }
      : null,
  )
  if (!preview || target == null) return null
  // Named from what's typed, which this answer is for
  const name = preview.statement_short
  const firing = preview.firing_rows[0]
  return (
    <p className="col-span-full m-0 rounded-lg bg-surface-2 px-2.5 py-2 text-[12.5px] text-text-2">
      {preview.has_data ? (
        <>
          <b className="font-semibold text-text">{name}</b> would leave {formatBudgetLeft(preview.budget_remaining)} of the budget over{' '}
          {shareSpan(preview.covered_from, new Date().toISOString(), ACCEPTED_WINDOW_DAYS)}
          {preview.status && (
            <>
              : <StatusPill status={preview.status} className="align-middle" />
            </>
          )}
          {firing && ` The ${alertName(firing)} would fire.`}
        </>
      ) : (
        `No requests in ${ACCEPTED_WINDOW_DAYS} days, so there is nothing to compare.`
      )}
    </p>
  )
}

function ChangeTargets({
  item,
  onCancel,
  onAccept,
}: {
  item: ProposalItem
  onCancel: () => void
  onAccept: (changes: TargetChanges) => void
}) {
  const base = useId()
  const canDecide = useWriteAccess().check('operator').allowed
  const rules = useSloRules()
  const burnRate = useCriticalBurnRate()
  const [text, setText] = useState<Record<string, string>>(() => startingText(item.proposals))
  const checks = item.proposals.map(p => ({
    p,
    check: checkTarget(p, text[p.id] ?? '', rules, burnRate),
    objective: isAvailability(p) ? null : checkObjective(text[`${p.id}:objective`] ?? '', rules, burnRate),
  }))
  const valid = checks.every(c => !c.check.error && !c.objective?.error)
  const changes: TargetChanges = {}
  for (const { p, check, objective } of checks) {
    // 99.9 / 100 isn't exactly 0.999: compare what was typed with what was proposed
    const target = check.value != null && parseTarget(text[p.id] ?? '') !== parseTarget(editValue(p)) ? check.value : undefined
    const share =
      objective?.value != null && parseTarget(text[`${p.id}:objective`] ?? '') !== parseTarget(editObjective(p)) ? objective.value : undefined
    if (target != null || share != null) {
      changes[p.id] = { ...(target != null ? { target } : {}), ...(share != null ? { objective: share } : {}) }
    }
  }
  const changed = Object.keys(changes).length > 0

  const accept = () => {
    if (valid) onAccept(changes)
  }
  // Enter accepts and Escape cancels. A read-only person's Enter does nothing; the button explains.
  const onKeyDown = (e: KeyboardEvent) => {
    if (e.key === 'Escape') {
      e.stopPropagation()
      onCancel()
    } else if (e.key === 'Enter' && e.target instanceof HTMLInputElement) {
      e.preventDefault()
      if (canDecide) accept()
    }
  }

  return (
    <form onSubmit={(e: FormEvent) => e.preventDefault()} onKeyDown={onKeyDown} aria-label={`Change targets for ${opLabel(item)}`} className="grid gap-3 border-t border-line pt-3">
      {checks.map(({ p, check, objective }, i) => {
        const id = `${base}-${p.id}`
        return (
          <div key={p.id} className="grid grid-cols-[minmax(0,1fr)_118px] items-center gap-x-3 gap-y-1 sm:grid-cols-[150px_118px_minmax(0,1fr)]">
            <TargetField
              id={id}
              label={isAvailability(p) ? 'Availability' : 'Latency threshold'}
              unit={isAvailability(p) ? '%' : 'ms'}
              // The first field takes focus when the editor opens
              autoFocus={i === 0}
              value={text[p.id] ?? ''}
              onChange={value => setText(t => ({ ...t, [p.id]: value }))}
              check={check}
            />
            {objective && (
              <TargetField
                id={`${id}-objective`}
                label="Latency objective"
                unit="%"
                value={text[`${p.id}:objective`] ?? ''}
                onChange={value => setText(t => ({ ...t, [`${p.id}:objective`]: value }))}
                check={objective}
              />
            )}
            <EditorPreview p={p} target={check.value} objective={objective?.value} />
          </div>
        )
      })}
      <p className="m-0 text-[12.5px] text-text-2">
        {valid ? (
          changed ? (
            'Changed from the proposal.'
          ) : (
            <>
              The proposed targets. {item.risk && <RiskPill risk={item.risk} rule={itemRiskRule(item)} />}
            </>
          )
        ) : (
          'Fix the highlighted field to accept.'
        )}
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="primary" write disabled={!valid} onClick={accept}>
          Accept these targets
        </Button>
        <Button variant="ghost" onClick={onCancel}>
          Cancel
        </Button>
        <Button variant="ghost" size="sm" disabled={!changed} onClick={() => setText(startingText(item.proposals))}>
          Use the proposed targets
        </Button>
      </div>
    </form>
  )
}

function TargetField({
  id,
  label,
  unit,
  autoFocus,
  value,
  onChange,
  check,
}: {
  id: string
  label: string
  unit: string
  autoFocus?: boolean
  value: string
  onChange: (value: string) => void
  check: Check
}) {
  return (
    <>
      <label htmlFor={id} className="text-[13px] text-text">
        {label}
      </label>
      <div
        className={cn(
          'flex h-control items-center rounded-lg border bg-surface focus-within:border-accent',
          check.error ? 'border-bad shadow-[0_0_0_3px_var(--bad-soft)]' : 'border-line-strong',
        )}
      >
        <input
          id={id}
          inputMode="decimal"
          autoComplete="off"
          autoFocus={autoFocus}
          value={value}
          onChange={e => onChange(e.target.value)}
          aria-invalid={!!check.error}
          aria-describedby={`${id}-live ${id}-err`}
          className="w-full min-w-0 bg-transparent py-1.5 pl-2.5 pr-1 text-[13px] tabular-nums text-text outline-none"
        />
        <span className="pr-2.5 text-[13px] text-text-3">{unit}</span>
      </div>
      <p id={`${id}-live`} className="col-span-2 m-0 text-[12.5px] text-text-2 sm:col-span-1">
        {check.live}
      </p>
      <p id={`${id}-err`} aria-live="polite" className="col-span-2 m-0 text-[12.5px] text-bad-text empty:hidden sm:col-span-3">
        {check.error}
      </p>
    </>
  )
}

/** Who wrote a card's reasons: the LLM where it wrote any of them, else the rules where they said so. */
export function cardWordedBy(proposals: SloProposalInfo[]): WordedByValue | null {
  if (proposals.some(p => p.worded_by === 'model')) return 'model'
  return proposals.some(p => p.worded_by === 'rules') ? 'rules' : null
}
