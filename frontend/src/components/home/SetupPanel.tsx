import { useState, type ReactNode } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { ArrowRight, Info } from 'lucide-react'
import type { SloInfo, SloProposalInfo, TelemetryVerification } from '../../api/client'
import { useAuth } from '../../auth/useAuth'
import { useLLMStatus } from '../../contexts/LLMStatusContext'
import { useFirstAppKey } from '../../hooks/useOnboarding'
import { useAgents } from '../../hooks/useAgents'
import { useAvailabilityWaits } from '../../hooks/useAudit'
import { usePendingProposals } from '../decisions'
import { proposalsUnknown, waitingProposals, type SetupStage } from '../../hooks/useFirstRun'
import { copyWithToast } from '../../lib/clipboard'
import { formatCount, formatCountOf, formatNames, formatRate, formatWhen } from '../../lib/format'
import { snippetParts, snippetText, KEY_PLACEHOLDER } from '../../lib/otlp-snippets'
import { cn } from '../../lib/utils'
import { Button, SetupChecklist, type SetupStep } from '../../ui'
import { CheckedAgo, LiveLine } from '../connect/LiveLine'
import { Snippet } from '../connect/Snippet'
import { warmingHours } from './ErrorBudgetAgentCard'
import { WaitingOperations } from './WaitingOperations'

/** "at_7c1e5a••••••••b52d": enough to recognise, not enough to use. */
export function maskKey(key: string): string {
  return key.length > 14 ? `${key.slice(0, 7)}••••••••${key.slice(-4)}` : '••••••••'
}

export interface SetupPanelProps {
  stage: Exclude<SetupStage, 'done'>
  v: TelemetryVerification
  slos: SloInfo[]
  checkedAt: number
  warmingUntil: string | null
}

/**
 * "Set up AgentTel": asks for data, then ticks itself off as it
 * arrives, with the time of each tick. Step 1 is everything needed to connect:
 * this server's address, the first-app key and the variables, each with Copy.
 */
export function SetupPanel({ stage, v, slos, checkedAt, warmingUntil }: SetupPanelProps) {
  const navigate = useNavigate()
  const { mode } = useLLMStatus()
  // The decision queue's list: pending only, up to 200. Its counts show once it's in,
  // and only when it holds every proposal the server counts
  const proposals = usePendingProposals()
  const availabilityWaits = useAvailabilityWaits()
  const agents = useAgents()
  const pending = proposals.data ?? []
  const waiting = waitingProposals(v, proposals.data)
  const complete = !!proposals.data && waiting != null && pending.length >= waiting
  const services = v.services_found ?? v.services_count
  const measured = slos.some(s => !!s.budget_computed_at)
  const notMeasured = stage === 'warming' && !measured && (!warmingUntil || Date.parse(warmingUntil) <= Date.now())
  const sloAgent = (agents.data ?? []).find(a => a.id === 'slo-agent')
  const done = { waiting: 0, arriving: 2, proposed: 2, warming: 3 }[stage]

  const steps: SetupStep[] = []
  steps.push(
    stage === 'waiting'
      ? {
          id: 'send',
          title: 'Send telemetry',
          state: 'now',
          detail: 'Point any OpenTelemetry SDK or Collector at AgentTel. Plain OpenTelemetry works; no AgentTel SDK needed.',
          body: <Connect v={v} checkedAt={checkedAt} />,
        }
      : {
          id: 'send',
          title: 'Send telemetry',
          state: 'done',
          detail: `First span ${formatWhen(v.first_span_at)}${v.first_span_service ? ` from ${v.first_span_service}` : ''}`,
        },
  )
  steps.push(
    stage === 'waiting'
      ? { id: 'services', title: 'Services found', state: 'todo', detail: 'Your services appear here within seconds of the first span.' }
      : { id: 'services', title: `Services found: ${formatCount(services)}`, state: 'done', detail: formatNames(v.service_names, { max: 4, total: services }) },
  )

  if (stage === 'waiting') {
    steps.push({
      id: 'slos',
      title: 'SLOs proposed',
      state: 'todo',
      detail: "The SLO Agent proposes an availability SLO once an operation's requests show what target they support, and a latency SLO once it has 5 hours with requests.",
    })
  } else if (stage === 'arriving') {
    steps.push({
      id: 'slos',
      title: 'SLOs proposed',
      state: 'now',
      detail: proposalsUnknown(v)
        ? "Couldn't load whether any are proposed. This list tries again by itself."
        : availabilityWaits ? (
            <>
              The SLO Agent is studying the traffic. <WaitingOperations count={availabilityWaits} />
            </>
          ) : (
            'The SLO Agent is studying the traffic. First proposals come once the requests show what targets they support.'
          ),
      body:
        v.spans_per_second != null ? (
          <LiveLine tone="ok">
            <span>Receiving spans at {formatRate(v.spans_per_second)}, over the last 5 minutes</span>
            <CheckedAgo at={checkedAt} />
          </LiveLine>
        ) : undefined,
    })
  } else if (stage === 'proposed') {
    steps.push({
      id: 'slos',
      title:
        waiting == null
          ? 'SLOs proposed'
          : complete
            ? `${formatCountOf(waiting, 'SLO')} proposed for ${formatCountOf(new Set(pending.map(p => p.service_name)).size, 'service')}`
            : `${formatCountOf(waiting, 'SLO')} proposed`,
      state: 'now',
      detail:
        waiting == null ? (
          "Couldn't load how many."
        ) : availabilityWaits ? (
          <>
            {complete && (
              <>
                {proposedLine(pending)}
                <br />
              </>
            )}
            <WaitingOperations count={availabilityWaits} more />
          </>
        ) : complete ? (
          proposedLine(pending)
        ) : undefined,
      aside: (
        <Button variant="primary" size="sm" onClick={() => navigate('/decisions')}>
          Review
        </Button>
      ),
      body: complete && pending.length ? <Split proposals={pending} /> : undefined,
    })
  } else {
    steps.push({
      id: 'slos',
      title: 'SLOs proposed',
      state: 'done',
      detail: (
        <>
          {formatCount(slos.length)} accepted
          {waiting == null && <> · couldn&apos;t load how many still wait</>}
          {waiting != null && waiting > 0 && (
            <>
              {' '}· {formatCount(waiting)} still waiting ·{' '}
              <Link to="/decisions" className="text-accent-text hover:underline">
                Review
              </Link>
            </>
          )}
        </>
      ),
    })
  }

  if (notMeasured) {
    // From the API's state: SLOs exist and none has a budget yet, past when one was due
    steps.push({
      id: 'budgets',
      title: 'Budgets not measured yet',
      state: 'now',
      detail: (
        <>
          None of the SLOs has a measured budget yet. The SLO Agent measures them
          {sloAgent ? <>; it&apos;s {sloAgent.status === 'running' ? 'running' : sloAgent.status === 'error' ? 'stopped on an error' : sloAgent.status}</> : ''}.{' '}
          <Link to="/agents/slo-agent" className="text-accent-text hover:underline">
            Open the SLO Agent
          </Link>
        </>
      ),
    })
  } else if (stage === 'warming') {
    const hours = warmingHours(warmingUntil)
    steps.push({
      id: 'budgets',
      title: 'Budgets warming up',
      state: 'now',
      detail: warmingUntil ? `Zones and budget warnings start ${formatWhen(warmingUntil)}.` : 'Zones and budget warnings start once there are 24 h of data.',
      body: (
        <>
          {hours != null && (
            <>
              <div
                role="progressbar"
                aria-label="Hours of history"
                aria-valuemin={0}
                aria-valuemax={24}
                aria-valuenow={Math.floor(hours)}
                className="h-1.5 overflow-hidden rounded-full bg-surface-2"
              >
                <div className="h-full rounded-full bg-accent" style={{ width: `${(hours / 24) * 100}%` }} />
              </div>
              <div className="mt-1.5 flex justify-between gap-2 text-[12.5px] text-text-2">
                <span>{Math.floor(hours)} of 24 h of history</span>
                {warmingUntil && <span>{formatWhen(warmingUntil)}</span>}
              </div>
            </>
          )}
          <p className="mt-2 text-[13px] text-text-2">Until then each budget is shown, but drives no zone, budget warning or deploy freeze.</p>
        </>
      ),
    })
  } else {
    steps.push({
      id: 'budgets',
      title: 'Budgets warming up',
      state: 'todo',
      detail:
        stage === 'proposed'
          ? 'Starts with your first SLO. Zones and budget warnings start once its budget has 24 h of data.'
          : 'Budgets need 24 h of data before they drive zones and budget warnings.',
    })
  }

  return (
    <section aria-labelledby="setup-title" className="rounded-token border border-line bg-surface px-4 pb-1 pt-4 sm:px-[18px]">
      <div className="flex items-baseline justify-between gap-3">
        <h2 id="setup-title" className="text-base font-semibold text-text">
          Set up AgentTel
        </h2>
        <span className="text-xs tabular-nums text-text-3">{done} of 4 done</span>
      </div>
      <div aria-hidden="true" className="mb-1.5 mt-2.5 grid grid-cols-4 gap-1">
        {[0, 1, 2, 3].map(i => (
          <i key={i} className={cn('h-1 rounded-full', i < done ? 'bg-ok' : i === done ? 'bg-accent' : 'bg-surface-2')} />
        ))}
      </div>
      <p className="mb-2 text-[13px] text-text-2">This list updates by itself.</p>
      <SetupChecklist label="Setup steps" steps={steps} />
      {mode === 'rules' && (
        <p className="flex items-start gap-2 border-t border-line pb-3 pt-2.5 text-[12.5px] text-text-2">
          <Info className="mt-px h-3.5 w-3.5 flex-none" aria-hidden="true" />
          <span className="flex-1">Optional: add an LLM key for written reasoning and answers to any question in chat. The agents and chat work without one.</span>
          <Link to="/settings/llm" className="whitespace-nowrap text-accent-text hover:underline">
            Settings
          </Link>
        </p>
      )}
    </section>
  )
}

function proposedLine(pending: SloProposalInfo[]): string {
  if (!pending.length) return 'Set from the traffic so far.'
  const operations = new Set(pending.map(p => `${p.service_name} ${p.operation_name}`)).size
  const newest = pending.map(p => p.created_at).sort().pop()
  return `Targets for ${formatCountOf(operations, 'operation')}, set from the traffic so far. Proposed ${formatWhen(newest)}.`
}

/** "6 checkout · 6 storefront · 4 accounts" */
function Split({ proposals }: { proposals: SloProposalInfo[] }) {
  const counts = new Map<string, number>()
  for (const p of proposals) counts.set(p.service_name, (counts.get(p.service_name) ?? 0) + 1)
  return (
    <ul aria-label="Proposals by service" className="flex flex-wrap gap-1.5">
      {[...counts].sort((a, b) => b[1] - a[1]).map(([service, n]) => (
        <li key={service} className="rounded-full border border-line px-2.5 py-0.5 text-[12.5px] text-text-2">
          <b className="mr-1 font-semibold tabular-nums text-text">{n}</b>
          {service}
        </li>
      ))}
    </ul>
  )
}

/**
 * Step 1's panel: the address, the key (an admin's first-app key, masked until Show),
 * the variables for any SDK, and a live line that turns into the first span.
 */
function Connect({ v, checkedAt }: { v: TelemetryVerification; checkedAt: number }) {
  const { authEnabled, user, readOnlyDemo } = useAuth()
  const seesKeys = authEnabled === true && user?.role === 'admin' && !readOnlyDemo
  const firstApp = useFirstAppKey(seesKeys)
  const [shown, setShown] = useState(false)
  const endpoint = v.otlp_endpoint ?? firstApp.data?.otlp_endpoint ?? null
  const raw = firstApp.data?.raw_key ?? null
  const authOff = authEnabled === false
  const key = authOff ? null : (raw ?? KEY_PLACEHOLDER)
  const rejected = v.rejected_recent

  let keyRow: ReactNode
  if (authOff) keyRow = <span className="text-[13px] text-text-2">None needed: auth is off on this server.</span>
  else if (readOnlyDemo) keyRow = <span className="text-[13px] text-text-2">Keys aren&apos;t shown in the live demo.</span>
  else if (!seesKeys) keyRow = <span className="text-[13px] text-text-2">Shown to admins only. Ask an admin for a key.</span>
  else if (firstApp.isPending) keyRow = <span className="text-[13px] text-text-2">Making your key…</span>
  else if (!raw)
    keyRow = (
      <span className="text-[13px] text-text-2">
        No longer shown.{' '}
        <Link to="/settings/connect" className="text-accent-text hover:underline">
          Create a key
        </Link>
      </span>
    )
  else
    keyRow = (
      <>
        <code aria-label="Ingest key" className="min-w-0 overflow-x-auto whitespace-nowrap rounded-lg border border-line bg-surface-2 px-2.5 py-1 font-mono text-[12.5px] text-text">
          {shown ? raw : maskKey(raw)}
        </code>
        <span className="flex gap-1.5">
          <Button size="sm" aria-pressed={shown} onClick={() => setShown(s => !s)}>
            {shown ? 'Hide' : 'Show'}
          </Button>
          <Button size="sm" aria-label="Copy the ingest key" onClick={() => void copyWithToast(raw, 'ingest key')}>
            Copy
          </Button>
        </span>
      </>
    )

  const parts = endpoint ? snippetParts('env', { endpoint, key, service: '' }) : null
  // Masked on screen until Show; Copy always copies the real key
  const shownParts =
    parts && raw && !shown
      ? parts.map(p => (typeof p !== 'string' && p.kind === 'fill' && p.text === raw ? { ...p, text: maskKey(raw) } : p))
      : parts

  return (
    <div className="grid grid-cols-[minmax(0,1fr)] gap-2.5">
      <Row label="OTLP endpoint">
        {endpoint ? (
          <>
            <code className="min-w-0 overflow-x-auto whitespace-nowrap rounded-lg border border-line bg-surface-2 px-2.5 py-1 font-mono text-[12.5px] text-text">
              {endpoint}
            </code>
            <Button size="sm" aria-label="Copy the OTLP endpoint" onClick={() => void copyWithToast(endpoint, 'OTLP endpoint')}>
              Copy
            </Button>
          </>
        ) : (
          <span className="text-[13px] text-text-2">Loading…</span>
        )}
      </Row>
      <Row label="Ingest key">{keyRow}</Row>
      {parts && shownParts && <Snippet label="environment snippet" parts={shownParts} copyText={snippetText(parts)} />}
      <Link to="/settings/connect" className="inline-flex items-center gap-1 text-[12.5px] text-accent-text hover:underline">
        Python, Node.js, Java, Go and Collector examples in Connect your app
        <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
      </Link>
      {rejected && rejected.count > 0 ? (
        <LiveLine tone="bad">
          <span>
            <b className="font-semibold text-text">{formatCountOf(rejected.count, 'request')} rejected</b> in the last {rejected.window_minutes}{' '}
            minutes: unknown or revoked key. Copy the key above again.
          </span>
        </LiveLine>
      ) : (
        <LiveLine tone="wait">
          <span>Waiting for the first span…</span>
          <CheckedAgo at={checkedAt} />
        </LiveLine>
      )}
    </div>
  )
}

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <div className="grid grid-cols-1 items-center gap-x-2 gap-y-1 sm:grid-cols-[96px_minmax(0,1fr)]">
      <span className="text-[12.5px] text-text-3">{label}</span>
      <div className="flex min-w-0 flex-wrap items-center gap-2">{children}</div>
    </div>
  )
}
