import type { Extensions } from './types'

/** Merge extension pieces: lists concatenate, maps and hooks merge; a key defined twice is a bug. */
export function mergeExtensions(...parts: Partial<Extensions>[]): Extensions {
  const out: Extensions = {
    routes: [],
    navItems: [],
    agentMeta: [],
    agentPages: {},
    agentDetailTabs: [],
    homeAgentCards: {},
    settingsTabs: [],
    searchGroups: [],
    liveQueries: [],
    chatSuggestions: [],
    chat: {},
    entityActions: {},
  }
  for (const part of parts) {
    out.routes.push(...(part.routes ?? []))
    out.navItems.push(...(part.navItems ?? []))
    out.agentMeta.push(...(part.agentMeta ?? []))
    out.agentDetailTabs.push(...(part.agentDetailTabs ?? []))
    out.settingsTabs.push(...(part.settingsTabs ?? []))
    out.searchGroups.push(...(part.searchGroups ?? []))
    out.liveQueries.push(...(part.liveQueries ?? []))
    out.chatSuggestions.push(...(part.chatSuggestions ?? []))
    mergeRecord(out.agentPages, part.agentPages, 'agentPages')
    mergeRecord(out.homeAgentCards, part.homeAgentCards, 'homeAgentCards')
    mergeRecord(out.chat as Record<string, unknown>, part.chat as Record<string, unknown> | undefined, 'chat')
    mergeRecord(out.entityActions, part.entityActions, 'entityActions')
    if (part.landing) {
      if (out.landing) throw new Error('Extension slot "landing" is defined twice')
      out.landing = part.landing
    }
  }
  assertUnique(out.agentMeta.map(m => m.id), 'agentMeta')
  assertUnique(out.agentDetailTabs.map(t => t.id), 'agentDetailTabs')
  assertUnique(out.settingsTabs.map(t => t.id), 'settingsTabs')
  assertUnique(out.routes.map(r => r.path), 'routes')
  assertUnique(out.searchGroups.map(g => g.id), 'searchGroups')
  out.agentMeta.sort((a, b) => a.order - b.order)
  return out
}

function assertUnique(keys: string[], slot: string) {
  const seen = new Set<string>()
  for (const key of keys) {
    if (seen.has(key)) throw new Error(`Extension slot "${slot}" defines "${key}" twice`)
    seen.add(key)
  }
}

function mergeRecord<T>(target: Record<string, T>, source: Record<string, T> | undefined, slot: string) {
  for (const [key, value] of Object.entries(source ?? {})) {
    if (key in target) throw new Error(`Extension slot "${slot}" defines "${key}" twice`)
    target[key] = value
  }
}
