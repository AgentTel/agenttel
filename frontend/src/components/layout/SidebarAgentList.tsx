import { Activity } from 'lucide-react'
import { useMemo } from 'react'
import { agentIcon, agentPath } from '../../agents/meta'
import { useAgents } from '../../hooks/useAgents'
import { SidebarSparkline } from '../SidebarSparkline'
import { SidebarItem } from './SidebarItem'
import { SidebarGroup } from './SidebarGroup'
import type { AgentInfo } from '../../api/client'


const STATUS_DOT: Record<string, string> = {
  running: 'bg-green-500',
  idle: 'bg-amber-400',
  error: 'bg-red-500',
  stopped: 'bg-surface-400',
}

/** Sparkline fill color per agent status */
const SPARKLINE_COLOR: Record<string, string> = {
  running: '#669df6',  // primary-400
  idle: '#dadce0',     // surface-300
}

/** Number of 5-minute buckets (last 1 hour) */
const BUCKET_COUNT = 12
const BUCKET_MS = 5 * 60 * 1000

function shortName(name: string): string {
  return name.replace(/ Agent$/, '')
}

/**
 * Derive sparkline data from an agent's recent_actions.
 * Returns an array of 12 numbers representing action counts
 * per 5-minute bucket over the last hour.
 */
function buildSparklineData(agent: AgentInfo): number[] {
  const now = Date.now()
  const buckets = new Array<number>(BUCKET_COUNT).fill(0)

  for (const action of agent.recent_actions) {
    const ts = new Date(action.created_at).getTime()
    const age = now - ts
    if (age < 0 || age >= BUCKET_COUNT * BUCKET_MS) continue
    const idx = BUCKET_COUNT - 1 - Math.floor(age / BUCKET_MS)
    if (idx >= 0 && idx < BUCKET_COUNT) {
      buckets[idx] = (buckets[idx] ?? 0) + 1
    }
  }

  return buckets
}

/**
 * Determine whether an agent is "actively investigating":
 * running status + at least one action within the last 60 seconds.
 */
function isActivelyInvestigating(agent: AgentInfo): boolean {
  if (agent.status !== 'running') return false
  const now = Date.now()
  const cutoff = 60_000 // 60 seconds
  return agent.recent_actions.some(a => {
    const ts = new Date(a.created_at).getTime()
    return now - ts < cutoff
  })
}

export function SidebarAgentList() {
  const { data: agents } = useAgents()

  const agentSparklines = useMemo(() => {
    if (!agents) return new Map<string, number[]>()
    const map = new Map<string, number[]>()
    for (const agent of agents) {
      map.set(agent.id, buildSparklineData(agent))
    }
    return map
  }, [agents])

  if (!agents || agents.length === 0) return null

  return (
    <SidebarGroup label="Agents" defaultOpen role="list" ariaLabel="Agent fleet">
      {agents.map(agent => {
        const sparkData = agentSparklines.get(agent.id) ?? []
        const showSparkline = agent.status !== 'stopped'
        const pulse = isActivelyInvestigating(agent)

        return (
          <SidebarItem
            key={agent.id}
            to={agentPath(agent.id)}
            icon={<AgentIcon id={agent.id} />}
            label={shortName(agent.name)}
            statusDot={STATUS_DOT[agent.status] ?? 'bg-surface-400'}
            statusPulse={pulse}
            trailing={
              showSparkline ? (
                <SidebarSparkline
                  data={sparkData}
                  color={SPARKLINE_COLOR[agent.status] ?? SPARKLINE_COLOR.idle}
                />
              ) : undefined
            }
          />
        )
      })}
    </SidebarGroup>
  )
}

function AgentIcon({ id }: { id: string }) {
  const Icon = agentIcon(id, Activity)
  return <Icon className="w-4 h-4" />
}
