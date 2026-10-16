/**
 * Agent display metadata, from the extension registry: every agent declares its
 * own label, colours, icon and page (D19). Unknown ids get neutral defaults.
 */
import { Bot, type LucideIcon } from 'lucide-react'
import { extensions } from '@extensions'
import type { AgentMeta } from '../extensions/types'

const FALLBACK_COLOR = '#71717a'

// Built on first use, not at import: agent extensions import components that
// import this module, so the registry may still be initialising at load time.
let lookup: { byId: Map<string, AgentMeta>; byType: Map<string, AgentMeta> } | undefined
function maps() {
  lookup ??= {
    byId: new Map(extensions.agentMeta.map(m => [m.id, m])),
    byType: new Map(extensions.agentMeta.map(m => [m.type, m])),
  }
  return lookup
}

/** All registered agents, in display order. */
export function allAgentMeta(): AgentMeta[] {
  return extensions.agentMeta
}

/** Metadata for an agent id (e.g. "slo-agent") or type key (e.g. "slo"). */
export function getAgentMeta(idOrType: string): AgentMeta | undefined {
  const { byId, byType } = maps()
  return byId.get(idOrType) ?? byType.get(idOrType)
}

export function agentColor(idOrType: string): string {
  return getAgentMeta(idOrType)?.color ?? FALLBACK_COLOR
}

export function agentChartColor(idOrType: string): string {
  const meta = getAgentMeta(idOrType)
  return meta?.chartColor ?? meta?.color ?? FALLBACK_COLOR
}

export function agentLabel(idOrType: string, fallback?: string): string {
  return getAgentMeta(idOrType)?.label ?? fallback ?? idOrType
}

export function agentType(idOrType: string): string | undefined {
  return getAgentMeta(idOrType)?.type
}

export function agentIcon(idOrType: string, fallback: LucideIcon = Bot): LucideIcon {
  return getAgentMeta(idOrType)?.icon ?? fallback
}

export function agentPath(id: string): string {
  return getAgentMeta(id)?.path ?? `/agents/${id}`
}

/** Icon for a free-form agent name or id; `fallback` when nothing matches. */
export function agentIconForName(name: string, fallback: LucideIcon = Bot): LucideIcon {
  const lower = name.toLowerCase()
  for (const meta of extensions.agentMeta) {
    if (lower === meta.id || lower.includes(meta.type) || lower.includes(meta.type.replace('-', ' '))) return meta.icon
  }
  return fallback
}
