import { useId, useState, type ReactNode } from 'react'
import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import { ChevronDown } from 'lucide-react'
import { cn } from '@/lib/utils'
import { Button } from './Button'
import { Tag } from './Pill'
import type { WriteLevel } from './WriteAccess'

export interface DecisionAction {
  label: string
  onClick: () => void
  disabled?: boolean
  /** Who can take it, where that's more than an operator. */
  write?: WriteLevel
}

export interface DecisionLine {
  /** What the agent proposes, in its own units: "99% of requests under 725 ms (99.68% over the last 14 days)". */
  content: ReactNode
  /** A zone or status on the right, such as a "Tight" pill. */
  aside?: ReactNode
}

export interface DecisionCardProps {
  /** The agent asking: "SLO agent". */
  agent: string
  /** When it asked and when it last checked: "proposed 4 days ago · re-checked today". */
  meta?: ReactNode
  title: ReactNode
  lines?: DecisionLine[]
  /** The numbers behind the proposal, one click away. */
  evidence?: { term: string; detail: ReactNode }[]
  /** The one primary action. */
  accept: DecisionAction
  /** One secondary action beside it: Change target, or Reject. */
  secondary?: DecisionAction
  /** "Not now" choices, such as "Ask again in 7 days" and "Don't propose this again". */
  notNow?: { label: string; onSelect: () => void }[]
  /**
   * Replaces the lines, the evidence and the actions while the person changes the
   * proposal in place (Change target). It brings its own buttons.
   */
  editor?: ReactNode
  /** The title's heading level: h3 by default, under a section's own h2; h2 when the cards are the page's sections. */
  as?: 'h2' | 'h3'
  className?: string
}

/**
 * What an agent wants decided: the proposal, the evidence and one primary action.
 * The same card on Home's Decide tab and the Decisions page. A decided card
 * leaves the queue with an Undo toast; that's the list's job, not the card's.
 * Its actions explain instead of acting where this person can't decide (the live
 * demo, a viewer, an operator on what takes an admin); the evidence stays open to everyone.
 */
export function DecisionCard({ agent, meta, title, lines, evidence, accept, secondary, notNow, editor, as: Heading = 'h3', className }: DecisionCardProps) {
  const [showEvidence, setShowEvidence] = useState(false)
  const evidenceId = useId()
  const titleId = useId()

  return (
    <article aria-labelledby={titleId} className={cn('rounded-token border border-line bg-surface', className)}>
      <div className="flex flex-wrap items-center gap-1.5 px-4 pt-3 text-xs text-text-3">
        <Tag>{agent}</Tag>
        {meta && <span>{meta}</span>}
      </div>
      <Heading id={titleId} className="break-words px-4 pt-1 text-[15px] font-semibold text-text">
        {title}
      </Heading>

      {editor ? (
        <div className="px-4 pb-3 pt-2">{editor}</div>
      ) : (
        <>
          {lines && lines.length > 0 && (
            <div className="px-4 pt-1.5 text-[13px] text-text-2 [&_b]:font-medium [&_b]:text-text">
              {lines.map((line, i) => (
                <div key={i} className="flex flex-wrap items-center justify-between gap-2 border-b border-line py-1.5 last:border-b-0">
                  <span>{line.content}</span>
                  {line.aside}
                </div>
              ))}
            </div>
          )}

          {evidence && showEvidence && (
            <div id={evidenceId} className="mx-4 mt-2.5 rounded-lg bg-surface-2 px-3 py-2.5 text-[12.5px] text-text-2">
              <dl className="m-0 grid grid-cols-[max-content_minmax(0,1fr)] gap-x-3 gap-y-1">
                {evidence.map((e, i) => (
                  <div key={`${i}-${e.term}`} className="contents">
                    <dt className="text-text-3">{e.term}</dt>
                    <dd className="m-0 tabular-nums">{e.detail}</dd>
                  </div>
                ))}
              </dl>
            </div>
          )}

          <div className="flex flex-wrap items-center gap-2 px-4 py-3">
            <Button variant="primary" write={accept.write ?? true} onClick={accept.onClick} disabled={accept.disabled}>
              {accept.label}
            </Button>
            {secondary && (
              // Marked so an editor it opens can hand focus back to it
              <Button write={secondary.write ?? true} data-decision-action="secondary" onClick={secondary.onClick} disabled={secondary.disabled}>
                {secondary.label}
              </Button>
            )}
            {notNow && notNow.length > 0 && (
              <DropdownMenu.Root>
                <DropdownMenu.Trigger asChild>
                  <Button variant="ghost" write>
                    Not now
                    <ChevronDown size={14} aria-hidden="true" />
                  </Button>
                </DropdownMenu.Trigger>
                <DropdownMenu.Portal>
                  <DropdownMenu.Content
                    align="start"
                    sideOffset={4}
                    className="z-50 min-w-[180px] rounded-lg border border-line bg-surface p-1 text-[13px] text-text shadow-pop"
                  >
                    {notNow.map(o => (
                      <DropdownMenu.Item
                        key={o.label}
                        onSelect={o.onSelect}
                        className="cursor-pointer rounded-md px-2.5 py-[7px] outline-none data-[highlighted]:bg-surface-2"
                      >
                        {o.label}
                      </DropdownMenu.Item>
                    ))}
                  </DropdownMenu.Content>
                </DropdownMenu.Portal>
              </DropdownMenu.Root>
            )}
            {evidence && evidence.length > 0 && (
              <Button
                variant="ghost"
                size="sm"
                className="ml-auto"
                aria-expanded={showEvidence}
                aria-controls={showEvidence ? evidenceId : undefined}
                onClick={() => setShowEvidence(v => !v)}
              >
                Evidence
              </Button>
            )}
          </div>
        </>
      )}
    </article>
  )
}
