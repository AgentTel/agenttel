import { useState, type ReactNode } from 'react'
import type { AgentInfo } from '../../api/client'
import { useStartAgent, useStopAgent } from '../../hooks/useAgents'
import { useUpdateAgentConfig } from '../../hooks/useUpdateAgentConfig'
import { formatWhen } from '../../lib/format'
import { AgentSettingsTab } from '../agent-shared/AgentSettingsTab'
import type { AgentConfigValues } from '../agent-shared/AgentConfigCard'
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
  disabled: 'Off: record only',
}

function every(seconds: number) {
  return seconds % 60 === 0 && seconds >= 120 ? `Every ${seconds / 60} min` : `Every ${seconds} s`
}

/** How the agent decides, the settings as today, and Stop, which says what it does and asks first. */
export function AgentSettings({ agent, howItDecides = [], stopNote }: { agent: AgentInfo; howItDecides?: HowItDecides[]; stopNote?: string }) {
  const save = useUpdateAgentConfig(agent.id)
  const rows: HowItDecides[] = [
    { term: 'Checks', detail: every(agent.config.loop_interval_seconds) },
    { term: 'Before acting', detail: POLICY[agent.config.policy] ?? agent.config.policy },
    ...howItDecides,
  ]
  const config: AgentConfigValues = {
    policy: (agent.config.policy as AgentConfigValues['policy']) || 'require-approval',
    loopIntervalSeconds: agent.config.loop_interval_seconds,
    enabled: agent.config.enabled ?? true,
    sensitivity: 'medium',
  }

  return (
    <div className="grid gap-4">
      <Card>
        <SectionHeader as="h3" title="How it decides" />
        <dl className="m-0 grid grid-cols-1 gap-x-4 gap-y-1 text-[13px] sm:grid-cols-[160px_minmax(0,1fr)]">
          {rows.map(r => (
            <div key={r.term} className="contents">
              <dt className="text-text-3 sm:pt-0">{r.term}</dt>
              <dd className="m-0 mb-2 text-text sm:mb-1">{r.detail}</dd>
            </div>
          ))}
        </dl>
      </Card>

      <AgentSettingsTab
        agentId={agent.id}
        config={config}
        onSave={values =>
          save.mutate({ policy: values.policy, loop_interval_seconds: values.loopIntervalSeconds, enabled: values.enabled })
        }
        isSaving={save.isPending}
      />

      <StopAgent agent={agent} note={stopNote} />
    </div>
  )
}

function StopAgent({ agent, note }: { agent: AgentInfo; note?: string }) {
  const stop = useStopAgent()
  const start = useStartAgent()
  const [confirming, setConfirming] = useState(false)
  const what = note ?? "It stops checking until you start it again. What it already set up stays."

  if (agent.status === 'stopped') {
    return (
      <Card>
        <SectionHeader as="h3" title="Stopped" description={agent.last_run ? `Its last check was ${formatWhen(agent.last_run)}.` : undefined} />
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
      <SectionHeader as="h3" title="Stop the agent" description={what} />
      {confirming ? (
        <div role="group" aria-label={`Stop the ${agent.name}?`} className="grid gap-2 rounded-lg border border-line-strong bg-surface-2 p-3 text-[13px]">
          <p className="m-0 text-text">
            <b className="font-semibold">Stop the {agent.name}?</b> {what}
          </p>
          <div className="flex flex-wrap gap-2">
            <Button
              variant="danger"
              write
              autoFocus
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
            <Button variant="ghost" onClick={() => setConfirming(false)}>
              Cancel
            </Button>
          </div>
        </div>
      ) : (
        <Button variant="danger" write onClick={() => setConfirming(true)}>
          Stop agent…
        </Button>
      )}
    </Card>
  )
}
