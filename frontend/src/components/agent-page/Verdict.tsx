import type { ReactNode } from 'react'
import { CheckCircle2, Clock3, PauseCircle, PieChart } from 'lucide-react'
import { cn } from '@/lib/utils'

/**
 * ok and bad are budget states (safe to deploy, hold deploys); warming is the
 * warming-up word; info is a neutral answer, such as coverage, that is no state at all.
 */
export type VerdictTone = 'ok' | 'warn' | 'bad' | 'warming' | 'info'

const TONE: Record<VerdictTone, { box: string; head: string; Icon: typeof CheckCircle2 }> = {
  ok: { box: 'border-l-ok', head: 'text-ok-text', Icon: CheckCircle2 },
  warn: { box: 'border-l-warn', head: 'text-warn-text', Icon: CheckCircle2 },
  bad: { box: 'border-l-bad', head: 'text-bad-text', Icon: PauseCircle },
  warming: { box: 'border-l-wu', head: 'text-wu-text', Icon: Clock3 },
  info: { box: 'border-l-accent', head: 'text-text', Icon: PieChart },
}

export interface VerdictProps {
  /** The question the page answers: "Can I deploy?" */
  question: string
  tone: VerdictTone
  /** The answer, in a few words: "Safe to deploy checkout". */
  headline: ReactNode
  /** Two or three short facts, each naming its window. */
  facts?: ReactNode[]
  /** One or two sentences: why, and what it means. */
  detail?: ReactNode
  /** When the agent was stopped: the answer is its last one, greyed. */
  staleSince?: string | null
  /** Actions and next steps under the answer. */
  children?: ReactNode
}

/** An agent page leads with its answer (mock 4, B15): one question, one headline, its facts. */
export function Verdict({ question, tone, headline, facts, detail, staleSince, children }: VerdictProps) {
  const t = TONE[tone]
  return (
    <section
      aria-label="The agent's answer"
      // Stopped: a dashed edge and the note say it's the last answer; the text keeps its contrast
      className={cn('rounded-token border border-l-4 border-line bg-surface px-4 py-3.5', t.box, staleSince && 'border-dashed')}
    >
      {staleSince && <p className="m-0 mb-1.5 rounded-md bg-surface-2 px-2 py-1 text-xs font-medium text-text-2">{staleSince}</p>}
      <p className="m-0 text-xs font-medium uppercase tracking-wider text-text-3">{question}</p>
      <h2 className={cn('mt-1 flex items-center gap-2 text-xl font-semibold', t.head)}>
        <t.Icon size={22} aria-hidden="true" className="flex-none" />
        <span className="min-w-0 break-words">{headline}</span>
      </h2>
      {facts && facts.length > 0 && (
        <ul className="m-0 mt-1.5 flex list-none flex-wrap gap-x-3 gap-y-0.5 p-0 text-[13px] text-text [&>li+li]:before:mr-3 [&>li+li]:before:text-text-3 [&>li+li]:before:content-['·']">
          {facts.map((f, i) => (
            <li key={i} className="tabular-nums">
              {f}
            </li>
          ))}
        </ul>
      )}
      {detail && <p className="m-0 mt-2 max-w-[68ch] text-[13px] text-text-2">{detail}</p>}
      {children && <div className="mt-3 grid gap-2.5">{children}</div>}
    </section>
  )
}

/** "16 proposals waiting for you [Review]": the next step under an answer. */
export function NextStep({ children, action }: { children: ReactNode; action?: ReactNode }) {
  return (
    <div className="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 rounded-lg bg-surface-2 px-3 py-2 text-[13px] text-text-2">
      <span className="min-w-0">{children}</span>
      {action}
    </div>
  )
}
