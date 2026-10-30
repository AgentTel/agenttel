import { useId, useRef, useState, type FormEvent, type KeyboardEvent, type ReactNode } from 'react'
import type { SloProposalInfo, SloProposalRisk } from '../../api/client'
import { formatHours, formatMs, formatPercent, formatRelativeTime, formatTarget, formatWhen } from '../../lib/format'
import { cn } from '@/lib/utils'
import { Button } from '@/ui/Button'
import { DecisionCard } from '@/ui/DecisionCard'
import { Pill, type PillTone } from '@/ui/Pill'
import { useWriteAccess } from '@/ui/WriteAccess'
import { opLabel, sloCount, useDecisionActions, type TargetChanges } from './useDecisionActions'
import { useAgentNames, type ProposalItem } from './useDecisionQueue'

const RISK: Record<SloProposalRisk, { label: string; tone: PillTone }> = {
  roomy: { label: 'Roomy', tone: 'ok' },
  tight: { label: 'Tight', tone: 'warn' },
  risky: { label: 'Risky', tone: 'bad' },
}

/** The one rule behind every risk word (C8); the backend applies it to an hourly backtest. */
export const RISK_RULE =
  'Roomy: within target in 99% of past hours or more, with at least half the error budget left. ' +
  'Tight: within target in 95% of past hours or more. Risky: less, or under 24 h of data.'

export function RiskPill({ risk }: { risk: SloProposalRisk }) {
  const { label, tone } = RISK[risk]
  return (
    <span title={RISK_RULE}>
      <Pill tone={tone}>{label}</Pill>
    </span>
  )
}

const isAvailability = (p: SloProposalInfo) => p.slo_type === 'availability'

/** What the agent measured, in the target's unit: "99.98%", "659 ms". */
function measured(p: SloProposalInfo) {
  return isAvailability(p) ? formatPercent(p.observed_baseline) : formatMs(p.observed_baseline)
}

function targetLine(p: SloProposalInfo): ReactNode {
  const target = <b>{formatTarget(p.slo_type, p.proposed_target)}</b>
  const now = p.observed_baseline > 0 && (
    <span className="text-text-3" title={p.data_hours ? `Over the ${formatHours(p.data_hours)} of data behind it` : undefined}>
      {' '}
      (measured {measured(p)})
    </span>
  )
  return isAvailability(p) ? (
    <>
      {target} of requests succeed{now}
    </>
  ) : (
    <>
      p99 under {target}
      {now}
    </>
  )
}

function typeName(p: SloProposalInfo) {
  return isAvailability(p) ? 'Availability' : 'Latency'
}

/** The proposal's age and freshness: "proposed 4 days ago · re-checked 2 hours ago". */
function freshness(item: ProposalItem): string {
  const first = item.proposals.reduce((a, b) => (a.created_at < b.created_at ? a : b))
  const checks = item.proposals.map(p => p.rechecked_at).filter((t): t is string => !!t)
  const last = checks.length ? checks.reduce((a, b) => (a > b ? a : b)) : null
  return [`proposed ${formatRelativeTime(first.created_at)}`, last && `re-checked ${formatRelativeTime(last)}`].filter(Boolean).join(' · ')
}

function evidence(item: ProposalItem) {
  const rows: { term: string; detail: ReactNode }[] = []
  const hours = Math.max(...item.proposals.map(p => p.data_hours ?? 0))
  const provisional = item.proposals.some(p => p.provisional)
  if (hours > 0) {
    rows.push({
      term: 'Data',
      detail: `${formatHours(hours)} of traffic${provisional ? ' · provisional: under 24 h, so the agent re-checks it daily' : ''}`,
    })
  }
  for (const p of item.proposals) {
    if (p.met_pct != null) {
      rows.push({ term: `${typeName(p)} backtest`, detail: `Within ${formatTarget(p.slo_type, p.proposed_target)} in ${Math.floor(p.met_pct)}% of past hours` })
    }
  }
  for (const p of item.proposals) {
    if (p.previous_target != null) {
      rows.push({
        term: 'Changed',
        detail: `The ${typeName(p).toLowerCase()} target was ${formatTarget(p.slo_type, p.previous_target)} before the last re-check`,
      })
    }
  }
  const rechecked = item.proposals.map(p => p.rechecked_at).filter((t): t is string => !!t)
  rows.push({
    term: 'Re-checked',
    detail: rechecked.length ? formatWhen(rechecked.reduce((a, b) => (a > b ? a : b))) : 'Not yet. The agent re-checks waiting proposals daily.',
  })
  for (const p of item.proposals) {
    if (p.reasoning) rows.push({ term: `Why ${typeName(p).toLowerCase()}`, detail: <span className="whitespace-pre-line">{p.reasoning}</span> })
  }
  if (item.risk) rows.push({ term: 'Risk words', detail: RISK_RULE })
  return rows
}

export interface DecisionItemProps {
  /** Called when a verb took the card out of the queue: the list moves focus on. */
  onDecided?: () => void
  /** Called after Undo has put the card back: the list puts focus on it. */
  onRestored?: () => void
}

export function ProposalDecision({ item, onDecided, onRestored }: { item: ProposalItem } & DecisionItemProps) {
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
  const [editing, setEditing] = useState(false)
  const n = item.proposals.length

  // The mock's blue: a change is news, not a state (green, amber and red are SLO state only)
  const changed = item.proposals.filter(p => p.previous_target != null)
  const meta = (
    <>
      creates {sloCount(n)} · {freshness(item)}
      {changed.length > 0 && (
        <span className="text-accent-text">
          {' · changed since proposed: '}
          {changed.map(p => `${isAvailability(p) ? 'availability' : 'p99'} was ${formatTarget(p.slo_type, p.previous_target!)}`).join(', ')}
        </span>
      )}
    </>
  )

  return (
    <div ref={card}>
    <DecisionCard
      agent={agentName(item.agentId)}
      meta={meta}
      title={opLabel(item)}
      lines={item.proposals.map(p => ({ content: targetLine(p), aside: p.risk ? <RiskPill risk={p.risk} /> : undefined }))}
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

/** What the person types, in the units they read: percent for availability, ms for latency. */
function editValue(p: SloProposalInfo) {
  return isAvailability(p) ? String(Number((p.proposed_target * 100).toFixed(3))) : String(Number(p.proposed_target.toFixed(2)))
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

/** Minutes in the 30-day window an accepted SLO gets. */
const WINDOW_MINUTES = 30 * 24 * 60

interface Check {
  error?: string
  live?: ReactNode
  /** The value in the API's units, when it's valid. */
  value?: number
}

export function checkTarget(p: SloProposalInfo, text: string): Check {
  const v = parseTarget(text)
  if (isAvailability(p)) {
    if (Number.isNaN(v)) return { error: 'Enter a percentage, such as 99.9.' }
    if (v > 0 && v < 1) return { error: `That looks like a fraction. Did you mean ${Number((v * 100).toFixed(3))}%?` }
    if (v < 90 || v > 99.999) return { error: 'Enter a target between 90% and 99.999%.' }
    const target = v / 100
    const allowed = `Allows ${Number((100 - v).toFixed(3))}% of requests to fail, about ${formatHours(((1 - target) * WINDOW_MINUTES) / 60)} of full outage in 30 days.`
    const b = p.observed_baseline
    if (!(b > 0)) return { value: target, live: allowed }
    const left = 1 - (1 - b) / (1 - target)
    return {
      value: target,
      live: (
        <>
          {allowed}{' '}
          {left > 0 ? (
            `At the measured ${formatPercent(b)}, ${Math.round(left * 100)}% of the budget would be left.`
          ) : (
            <span className="text-warn-text">The measured {formatPercent(b)} is below this, so the budget would start used up.</span>
          )}
        </>
      ),
    }
  }
  if (Number.isNaN(v)) return { error: 'Enter a time in ms, such as 725.' }
  if (v < 0.1 || v > 60_000) return { error: 'Enter a time between 0.1 ms and 60 s (60000 ms).' }
  const b = p.observed_baseline
  return {
    value: v,
    live: (
      <>
        1 in 100 requests may take longer.
        {b > 0 && v < b && (
          <span className="text-warn-text"> That&apos;s below the measured p99 ({formatMs(b)}), so it would start out breached.</span>
        )}
      </>
    ),
  }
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
  const [text, setText] = useState<Record<string, string>>(() => Object.fromEntries(item.proposals.map(p => [p.id, editValue(p)])))
  const checks = item.proposals.map(p => ({ p, check: checkTarget(p, text[p.id] ?? '') }))
  const valid = checks.every(c => !c.check.error)
  const changes: TargetChanges = {}
  // 99.9 / 100 isn't exactly 0.999: compare what was typed with what was proposed
  for (const { p, check } of checks) if (check.value != null && parseTarget(text[p.id] ?? '') !== parseTarget(editValue(p))) changes[p.id] = check.value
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
      {checks.map(({ p, check }, i) => {
        const id = `${base}-${p.id}`
        return (
          <div key={p.id} className="grid grid-cols-[minmax(0,1fr)_118px] items-center gap-x-3 gap-y-1 sm:grid-cols-[150px_118px_minmax(0,1fr)]">
            <label htmlFor={id} className="text-[13px] text-text">
              {isAvailability(p) ? 'Availability' : 'Latency, p99 under'}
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
                // The first field takes focus when the editor opens
                autoFocus={i === 0}
                value={text[p.id] ?? ''}
                onChange={e => setText(t => ({ ...t, [p.id]: e.target.value }))}
                aria-invalid={!!check.error}
                aria-describedby={`${id}-live ${id}-err`}
                className="w-full min-w-0 bg-transparent py-1.5 pl-2.5 pr-1 text-[13px] tabular-nums text-text outline-none"
              />
              <span className="pr-2.5 text-[13px] text-text-3">{isAvailability(p) ? '%' : 'ms'}</span>
            </div>
            <p id={`${id}-live`} className="col-span-2 m-0 text-[12.5px] text-text-2 sm:col-span-1">
              {check.live}
            </p>
            <p id={`${id}-err`} aria-live="polite" className="col-span-2 m-0 text-[12.5px] text-bad-text empty:hidden sm:col-span-3">
              {check.error}
            </p>
          </div>
        )
      })}
      <p className="m-0 text-[12.5px] text-text-2">
        {valid ? (
          changed ? (
            'Changed from the proposal.'
          ) : (
            <>
              The proposed targets. {item.risk && <RiskPill risk={item.risk} />}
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
        <Button variant="ghost" size="sm" disabled={!changed} onClick={() => setText(Object.fromEntries(item.proposals.map(p => [p.id, editValue(p)])))}>
          Use the proposed targets
        </Button>
      </div>
    </form>
  )
}
