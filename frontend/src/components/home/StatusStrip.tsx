import { Fragment, useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { ArrowRight, Check, X } from 'lucide-react'
import type { AgentInfo, SloInfo, TelemetryVerification } from '../../api/client'
import { useAuth } from '../../auth/useAuth'
import type { SetupStage } from '../../hooks/useFirstRun'
import { formatCountOf, formatWhen } from '../../lib/format'
import { cn } from '../../lib/utils'
import { Coverage } from '../../ui'
import { warmingHours } from './ErrorBudgetAgentCard'

/** The "Setup complete" line stays this long after the first span: a day's warm-up, then a week. */
const SETUP_LINE_MS = 8 * 86_400_000

/** Hidden per person: someone else signing in on this browser still sees it. */
function hideKey(userId: string | undefined): string {
  return `agenttel.home.setupLineHidden.${userId ?? 'local'}`
}

function readHidden(key: string): boolean {
  try {
    return localStorage.getItem(key) === '1'
  } catch {
    return false
  }
}

export interface StatusStripProps {
  stage: SetupStage
  v: TelemetryVerification
  slos: SloInfo[]
  agents: AgentInfo[]
  /** Proposals and approvals waiting for someone: the sidebar's count. Null while it loads. */
  decisions: number | null
  /** All or part of the decision queue couldn't load: say so, rather than leave it out or undercount. */
  decisionsFailed: boolean
  warmingUntil: string | null
}

/**
 * One line that tells the truth about this install: waiting for
 * data, receiving it, then services, SLOs, what waits for you and the warm-up;
 * once set up, a "Setup complete" line for a week.
 */
export function StatusStrip({ stage, v, slos, agents, decisions, decisionsFailed, warmingUntil }: StatusStripProps) {
  const { user } = useAuth()
  const key = hideKey(user?.id)
  const [hidden, setHidden] = useState(() => readHidden(key))
  const running = agents.filter(a => a.status === 'running').length
  const failing = agents.filter(a => a.status === 'error').length
  const services = v.services_found ?? v.services_count

  const items: ReactNode[] = []
  // The one part that changes on its own: a live region of its own, not the whole line
  if (stage === 'waiting' || stage === 'arriving') {
    items.push(
      <span key="state" role="status" className="inline-flex items-center gap-1.5 whitespace-nowrap font-semibold text-text">
        <Dot className={stage === 'waiting' ? 'bg-text-3 motion-safe:animate-pulse-dot' : 'bg-ok'} />
        {stage === 'waiting' ? 'Waiting for data' : 'Receiving data'}
      </span>,
    )
  }

  const recent = v.first_span_at && Date.now() - Date.parse(v.first_span_at) < SETUP_LINE_MS
  if (stage === 'done' && recent && !hidden) {
    items.push(
      <span key="done" className="inline-flex h-[22px] items-center gap-1.5 rounded-full bg-ok-soft pl-2.5 pr-1 text-xs font-medium text-ok-text">
        <Check className="h-3.5 w-3.5" strokeWidth={2.6} aria-hidden="true" />
        <Coverage explanation={`First span ${formatWhen(v.first_span_at)}. This line hides itself a week after setup.`}>
          Setup complete · {formatCountOf(services, 'service')} · {formatCountOf(slos.length, 'SLO')}
        </Coverage>
        <button
          type="button"
          aria-label="Hide the setup line"
          onClick={() => {
            setHidden(true)
            try {
              localStorage.setItem(key, '1')
            } catch {
              // storage blocked: hidden until the next visit
            }
          }}
          className="grid h-5 w-5 place-items-center rounded-full hover:bg-surface focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent"
        >
          <X className="h-3 w-3" aria-hidden="true" />
        </button>
      </span>,
    )
  } else if (stage !== 'waiting') {
    items.push(<Item key="services">{formatCountOf(services, 'service')}</Item>)
    if (slos.length) items.push(<Item key="slos">{formatCountOf(slos.length, 'SLO')}</Item>)
  }

  if (decisionsFailed) {
    items.push(
      <Link key="decisions" to="/decisions" className="whitespace-nowrap text-text-2 underline decoration-dotted hover:text-text">
        decisions couldn&apos;t load
      </Link>,
    )
  } else if (decisions) {
    items.push(
      <Link key="decisions" to="/decisions" className="whitespace-nowrap text-accent-text hover:underline">
        {formatCountOf(decisions, 'decision')} waiting
      </Link>,
    )
  }

  if (stage === 'warming' && warmingUntil) {
    const hours = warmingHours(warmingUntil)
    items.push(
      <Item key="warming">
        <Coverage
          explanation={`Under 24 h of history a budget is shown, but drives no zone, budget warning or freeze. Zones start ${formatWhen(warmingUntil)}.`}
        >
          budgets warming up{hours != null ? ` (${Math.floor(hours)} of 24 h)` : ''}
        </Coverage>
      </Item>,
    )
  }

  items.push(
    <Item key="agents">
      <Dot className={running ? 'bg-ok' : 'bg-text-3'} />
      {running ? `${formatCountOf(running, 'agent')} running` : 'No agent running'}
      {failing > 0 && <>, {formatCountOf(failing, 'agent')} stopped on an error</>}
    </Item>,
  )

  return (
    <section
      aria-label="Status"
      className="flex flex-wrap items-center justify-between gap-x-4 gap-y-1.5 rounded-token border border-line bg-surface px-3.5 py-2.5 text-[13px] text-text-2"
    >
      <div className="flex flex-wrap items-center gap-y-1">
        {items.map((item, i) => (
          <Fragment key={i}>
            {i > 0 && (
              <span aria-hidden="true" className="mx-2 text-text-3">
                ·
              </span>
            )}
            {item}
          </Fragment>
        ))}
      </div>
      <Link to="/report" className="inline-flex items-center gap-1 text-text-2 hover:text-text hover:underline">
        Report
        <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
      </Link>
    </section>
  )
}

function Item({ children }: { children: ReactNode }) {
  return <span className={cn('inline-flex items-center gap-1.5 whitespace-nowrap')}>{children}</span>
}

function Dot({ className }: { className: string }) {
  return <span aria-hidden="true" className={cn('h-2 w-2 flex-none rounded-full', className)} />
}
