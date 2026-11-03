/**
 * Settings has a URL per section, /settings/<id>, listed down the left in groups.
 * This file decides which sections a viewer gets and in what order;
 * Settings.tsx draws each one.
 */
import type { ExtensionNavItem, SettingsTab } from '@/extensions/types'
import { isHidden, type HiddenFeatureId } from '@/lib/hidden-features'

export type SettingsGroup = 'Data' | 'Agents' | 'Activity'

export interface SettingsSection {
  id: string
  label: string
  /** Its heading in the section list; the first sections sit above every heading. */
  group?: SettingsGroup
}

interface CoreSection extends SettingsSection {
  /** Someone signed in: an install without sign-in has no team, and a demo's anonymous visitor isn't on it. */
  signedInOnly?: boolean
  /** Built but hidden (lib/hidden-features.ts). */
  hidden?: HiddenFeatureId
}

const CORE_SECTIONS: CoreSection[] = [
  { id: 'general', label: 'General' },
  { id: 'team', label: 'Team', signedInOnly: true },
  { id: 'connect', label: 'Connect your app', group: 'Data' },
  { id: 'policies', label: 'Agent policies', group: 'Agents' },
  { id: 'llm', label: 'LLM', group: 'Agents' },
  { id: 'usage', label: 'LLM usage', group: 'Agents' },
  { id: 'business-value', label: 'Business value', group: 'Agents', hidden: 'businessValue' },
  { id: 'notifications', label: 'Notifications', group: 'Activity' },
  { id: 'audit', label: 'Audit log', group: 'Activity' },
  { id: 'digest', label: 'Digest', group: 'Activity', hidden: 'digest' },
]

/** The sections this viewer can open, in order. Extension tabs join the end of Agents. */
export function settingsSections({ signedIn, extensionTabs }: {
  signedIn: boolean
  extensionTabs: Pick<SettingsTab, 'id' | 'label'>[]
}): SettingsSection[] {
  const core: SettingsSection[] = CORE_SECTIONS
    .filter(s => (!s.signedInOnly || signedIn) && (!s.hidden || !isHidden(s.hidden)))
    .map(({ id, label, group }) => ({ id, label, group }))
  const extra = extensionTabs.map(({ id, label }) => ({ id, label, group: 'Agents' as const }))
  const afterAgents = core.findIndex(s => s.group === 'Activity')
  const at = afterAgents === -1 ? core.length : afterAgents
  return [...core.slice(0, at), ...extra, ...core.slice(at)]
}

/** One row of the section list: a section, or an extension's own page listed among them. */
export interface SettingsNavEntry {
  to: string
  label: string
  group?: SettingsGroup
  /** The section's id; absent for a link to another page. */
  section?: string
}

/**
 * The section list. Extension nav items in the settings group go after the entry
 * whose label matches their `after` ("LLM Usage" finds "LLM usage"), else at the end.
 */
export function settingsNav(sections: SettingsSection[], navItems: ExtensionNavItem[]): SettingsNavEntry[] {
  const entries: SettingsNavEntry[] = sections.map(s => ({ to: `/settings/${s.id}`, label: s.label, group: s.group, section: s.id }))
  for (const item of navItems) {
    if (item.group !== 'settings') continue
    const anchor = entries.findIndex(e => e.label.toLowerCase() === item.after.toLowerCase())
    let at = anchor === -1 ? entries.length : anchor + 1
    // Several items after one entry keep their own order.
    while (anchor !== -1 && entries[at] && !entries[at]!.section) at++
    entries.splice(at, 0, { to: item.to, label: item.label, group: entries[at - 1]?.group })
  }
  return entries
}

/** Consecutive entries under one heading. */
export function groupNav(entries: SettingsNavEntry[]): { group?: SettingsGroup; entries: SettingsNavEntry[] }[] {
  const out: { group?: SettingsGroup; entries: SettingsNavEntry[] }[] = []
  for (const entry of entries) {
    const last = out[out.length - 1]
    if (last && last.group === entry.group) last.entries.push(entry)
    else out.push({ group: entry.group, entries: [entry] })
  }
  return out
}
