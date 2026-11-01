import { useRef, useState, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import type { AgentInfo } from '../../api/client'
import { useStartAgent, useStopAgent } from '../../hooks/useAgents'
import { formatWhen } from '../../lib/format'
import { Button } from '@/ui/Button'
import { Card, SectionHeader } from '@/ui/Card'
import { toastDone, toastFailed } from '@/ui/toast'

export interface HowItDecides {
  term: string
  detail: ReactNode
}

/** The policy words from Settings → Agent policies (M6b). */
const POLICY: Record<string, string> = {
  'require-approval': 'Asks you first',
  'auto-approve': 'Acts on its own',
  'record-only': 'Off: record only',
  disabled: 'Off: not running',
}

function every(seconds: number) {
  return seconds % 60 === 0 && seconds >= 120 ? `Every ${seconds / 60} min` : `Every ${seconds} s`
}

/**
 * How the agent decides, and Stop, which says what it does and asks first. Its policy
 * is set in Settings, Agent policies; the old config editor (an ungated Enabled
 * switch that stopped the agent without asking) is gone from this page.
 */
export function AgentSettings({ agent, howItDecides = [], stopNote }: { agent: AgentInfo; howItDecides?: HowItDecides[]; stopNote?: string }) {
  const rows: HowItDecides[] = [
    { term: 'Checks', detail: every(agent.config.loop_interval_seconds) },
    {
      term: 'Before acting',
      detail: (
        <>
          {POLICY[agent.config.policy] ?? agent.config.policy} ·{' '}
          <Link to="/settings/policies" className="text-accent-text hover:underline">
            Change in Agent policies
          </Link>
        </>
      ),
    },
    ...howItDecides,
  ]

  return (
    <div className="grid gap-4">
      <Card>
        <SectionHeader as="h2" title="How it decides" />
        <dl className="m-0 grid grid-cols-1 gap-x-4 gap-y-1 text-[13px] sm:grid-cols-[160px_minmax(0,1fr)]">
          {rows.map(r => (
            <div key={r.term} className="contents">
              <dt className="text-text-3 sm:pt-0">{r.term}</dt>
              <dd className="m-0 mb-2 text-text sm:mb-1">{r.detail}</dd>
            </div>
          ))}
        </dl>
      </Card>

      <StopAgent agent={agent} note={stopNote} />
    </div>
  )
}

function StopAgent({ agent, note }: { agent: AgentInfo; note?: string }) {
  const stop = useStopAgent()
  const start = useStartAgent()
  const [confirming, setConfirming] = useState(false)
  const stopButton = useRef<HTMLButtonElement>(null)
  const cancel = () => {
    setConfirming(false)
    requestAnimationFrame(() => stopButton.current?.focus())
  }
  const what = note ?? "It stops checking until you start it again. What it already set up stays."

  if (agent.status === 'stopped') {
    return (
      <Card>
        <SectionHeader as="h2" title="Stopped" description={agent.last_run ? `Its last check was ${formatWhen(agent.last_run)}.` : undefined} />
        <Button
          write
          onClick={() =>
            start.mutate(agent.id, {
              onSuccess: () => toastDone(`${agent.name} started`),
              onError: err => toastFailed(`Couldn't start the ${agent.name}`, err.message),
            })
          }
          disabled={start.isPending}
        >
          Start agent
        </Button>
      </Card>
    )
  }

  return (
    <Card>
      <SectionHeader as="h2" title="Stop the agent" description={what} />
      {confirming ? (
        <div role="group" aria-label={`Stop the ${agent.name}?`} className="grid gap-2 rounded-lg border border-line-strong bg-surface-2 p-3 text-[13px]">
          <p className="m-0 text-text">
            <b className="font-semibold">Stop the {agent.name}?</b> {what}
          </p>
          <div className="flex flex-wrap gap-2">
            <Button
              variant="danger"
              write
              disabled={stop.isPending}
              onClick={() =>
                stop.mutate(agent.id, {
                  onSuccess: () => {
                    setConfirming(false)
                    toastDone(`${agent.name} stopped`)
                  },
                  onError: err => toastFailed(`Couldn't stop the ${agent.name}`, err.message),
                })
              }
            >
              Stop agent
            </Button>
            {/* The safe choice takes focus, not the destructive one */}
            <Button variant="ghost" autoFocus onClick={cancel}>
              Cancel
            </Button>
          </div>
        </div>
      ) : (
        <Button ref={stopButton} variant="danger" write onClick={() => setConfirming(true)}>
          Stop agent…
        </Button>
      )}
    </Card>
  )
}
