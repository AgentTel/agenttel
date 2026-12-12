import { useState } from 'react'
import { Button } from '@/ui/Button'
import { Dialog } from '@/ui/Dialog'
import { itemRiskRule, RiskPill } from './ProposalDecision'
import { opLabel, sloCount, targetsPhrase, useDecisionActions } from './useDecisionActions'
import type { ProposalItem } from './useDecisionQueue'

export interface AcceptDialogProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  /** The operations in view, after the filters. */
  items: ProposalItem[]
  /** "storefront, risky only": said when a filter leaves proposals out. */
  filtered?: string
  /** Proposals the filters leave out. */
  leftOut?: number
}

/**
 * Bulk accept asks first and lists what it creates. An operation with a risky or a
 * provisional proposal comes first and stays unticked unless the person ticks it,
 * whatever its card's word: Tight outranks Provisional, so Tight beside Provisional
 * reads Tight, and it still waits for a tick.
 */
export function AcceptDialog({ open, onOpenChange, items, filtered, leftOut = 0 }: AcceptDialogProps) {
  const actions = useDecisionActions()
  const risky = items.filter(i => i.risk == null || i.proposals.some(p => p.risk === 'risky' || p.risk === 'provisional'))
  const ready = items.filter(i => !risky.includes(i))
  const [ticked, setTicked] = useState<Set<string>>(() => new Set(ready.map(i => i.key)))
  const chosen = items.filter(i => ticked.has(i.key))
  const n = chosen.reduce((sum, i) => sum + i.proposals.length, 0)
  const total = items.reduce((sum, i) => sum + i.proposals.length, 0)

  const toggle = (key: string, on: boolean) =>
    setTicked(t => {
      const next = new Set(t)
      if (on) next.add(key)
      else next.delete(key)
      return next
    })

  const row = (item: ProposalItem) => {
    const id = `accept-${item.key}`
    return (
      <li key={item.key} className="flex items-start gap-2.5 border-b border-line py-2 last:border-b-0">
        <input
          id={id}
          type="checkbox"
          checked={ticked.has(item.key)}
          onChange={e => toggle(item.key, e.target.checked)}
          className="mt-[3px] h-4 w-4 flex-none accent-[var(--accent)]"
        />
        <div className="min-w-0 flex-1">
          <label htmlFor={id} className="block break-words text-[13px] font-medium text-text">
            {opLabel(item)}
          </label>
          <span className="text-[12.5px] text-text-2">{targetsPhrase(item.proposals)}</span>
        </div>
        {item.risk && <RiskPill risk={item.risk} rule={itemRiskRule(item)} />}
      </li>
    )
  }

  return (
    <Dialog
      open={open}
      onOpenChange={onOpenChange}
      title={`Accept ${total} proposal${total === 1 ? '' : 's'}?`}
      description="Each ticked operation gets the SLOs on its card. The Error Budget agent starts a budget for each one."
      footer={
        <>
          <Button
            variant="primary"
            write
            disabled={n === 0}
            onClick={() => {
              onOpenChange(false)
              actions.acceptMany(chosen)
            }}
          >
            {n ? `Create ${sloCount(n)}` : 'Tick at least one'}
          </Button>
          <Button variant="ghost" onClick={() => onOpenChange(false)}>
            Cancel
          </Button>
        </>
      }
    >
      {filtered && (
        <p className="mb-2 rounded-lg bg-accent-soft px-2.5 py-1.5 text-[12.5px] text-text">
          Filtered: {filtered}. {leftOut} other proposal{leftOut === 1 ? ' is' : 's are'} not included.
        </p>
      )}
      {risky.length > 0 && (
        <section aria-labelledby="accept-risky">
          <h3 id="accept-risky" className="mt-1 text-[13px] font-semibold text-text">
            Check these first <span className="font-normal text-text-3">· left out unless you tick them</span>
          </h3>
          <ul className="m-0 list-none p-0">{risky.map(row)}</ul>
        </section>
      )}
      {ready.length > 0 && (
        <section aria-labelledby="accept-ready">
          <h3 id="accept-ready" className="mt-3 text-[13px] font-semibold text-text">
            Ready to create
          </h3>
          <ul className="m-0 list-none p-0">{ready.map(row)}</ul>
        </section>
      )}
    </Dialog>
  )
}
