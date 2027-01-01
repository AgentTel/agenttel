/**
 * Extension registry: what agents and add-ons contribute to the UI.
 *
 * Every agent is a plugin: each one exports its own `Partial<Extensions>`
 * (e.g. src/agents/slo/extension.ts), and the registry merges them: the built-in
 * agents, and those of an installed extension (the `@extensions` alias, see vite.config.ts).
 *
 *     agents/*\/extension.ts ─┐
 *                             ├─ mergeExtensions() ─► extensions ─► App routes, Sidebar,
 *     an installed extension ─┘                                    AgentDetailRouter, Home, ...
 */
import type { ComponentType, ReactNode } from 'react'
import type { QueryClient } from '@tanstack/react-query'
import type { LucideIcon } from 'lucide-react'
import type { AgentInfo, HealthScore, ServiceInfo, SloInfo } from '../api/client'
import type { ChatMessage } from '../hooks/useChat'

/** A top-level page. `element` is rendered inside the app's Suspense boundary. */
export interface ExtensionRoute {
  path: string
  element: ReactNode
}

/** A sidebar entry, placed right after the core entry whose label is `after`. */
export interface ExtensionNavItem {
  to: string
  label: string
  icon: ReactNode
  group: 'main' | 'settings'
  after: string
  /** Optional hook for a count badge (e.g. how many wait for someone). */
  useBadge?: () => number
  badgeColor?: string
}

/** How an agent is shown across the UI. Each agent declares its own. */
export interface AgentMeta {
  /** Registry id, e.g. "slo-agent". */
  id: string
  /** Short type key, e.g. "slo" or "error-budget". */
  type: string
  /** Display name, e.g. "SLO Agent". */
  label: string
  /** Abbreviation for compact badges, e.g. "SLO". */
  abbr: string
  /** Brand colour (hex). */
  color: string
  /** Series colour in usage charts (hex). Defaults to `color`. */
  chartColor?: string
  /** Tailwind classes for coverage badges. */
  badgeClass: string
  icon: LucideIcon
  /** Where the agent's page lives. Defaults to /agents/{id}. */
  path?: string
  /** Position in agent lists; lower first. */
  order: number
  /** One line on what the agent does (onboarding). */
  description?: string
  /** Shown on its home card while the agent is still learning. */
  learningText?: string
  /** Its row on Settings ▸ Agent Policies; agents without one have no row. */
  policy?: { label: string; description: string }
  /** Its key in the topology API's `agent_coverage`; agents without one aren't listed. */
  coverageKey?: string
}

/** Shared data the home page already has; cards fetch anything else themselves. */
export interface HomeAgentCardProps {
  agent: AgentInfo
  agents: AgentInfo[]
  services: ServiceInfo[]
  slos: SloInfo[]
  healthScores: HealthScore[]
}

/** An extra tab on every agent's page. For a tab on one agent's page only, see `agentSections`. */
export interface AgentDetailTab {
  id: string
  label: string
  icon: LucideIcon
  Component: ComponentType<{ agentId: string }>
}

/** What an agent-page section is handed: the agent, and whether its answer is the last one before it stopped. */
export interface AgentSectionProps {
  agent: AgentInfo
  /** Set while the agent is stopped: what the page shows is from its last check. */
  staleSince: string | null
}

/** A section of one agent's page: a tab, kept in the URL (?tab=<id>), shown only on that agent's page. */
export interface AgentPageSection {
  /** The agent whose page shows it: its registry id (`AgentMeta.id`), e.g. "slo-agent". */
  agentId: string
  /** Unique on that page. Never one of the shell's own (overview, decisions, activity, settings) or an `agentDetailTabs` id. */
  id: string
  label: string
  /** The shell's section it follows; "overview" (the default) puts it first when the page has no Overview. */
  after?: 'overview' | 'decisions' | 'activity'
  /** Optional hook for a count after the label (e.g. alerts firing); 0 or undefined shows none. */
  useCount?: () => number | undefined
  /** Rendered inside the page's Suspense boundary, so it may be lazy. */
  Component: ComponentType<AgentSectionProps>
}

/** An extra tab on the Settings page. */
export interface SettingsTab {
  id: string
  label: string
  Component: ComponentType
}

/** One result in a command-palette search group. */
export interface SearchMatch {
  id: string
  title: string
  /** Shown small after the title; a node can carry its own colour. */
  detail?: ReactNode
  /** Other words it matched on, e.g. its service, so the palette's own filter keeps it. */
  keywords?: string[]
  /** Where choosing it goes. */
  to: string
}

/**
 * A group of results an extension adds to the command palette's search, after
 * services and SLOs. The palette calls `useMatches` while someone searches, shows the
 * first few, and offers "Show all" at `showAllPath`.
 */
export interface SearchGroup {
  id: string
  /** The group's heading, plural: "Runbooks". */
  label: string
  /** The badge on each result, singular: "Runbook". */
  badge: string
  icon: ReactNode
  /**
   * Every match for the query (lower-cased, 3 characters or more), with `total` when the
   * matches are only the first of more. Fetches only while `enabled`.
   */
  useMatches: (query: string, enabled: boolean) => { matches: SearchMatch[]; total?: number; isLoading: boolean }
  showAllPath: string
}

/**
 * A query an extension's screens read that live events change. The socket refreshes it
 * when one of its events arrives, and again after reconnecting, since nothing replays
 * what it missed.
 */
export interface LiveQuery {
  /** A TanStack Query key; every query under it refreshes. */
  queryKey: readonly unknown[]
  /** The event types (`WsEvent.type`) that change it. */
  refreshOn: (eventType: string) => boolean
}

/** Suggested questions for the chat panel, opened from an extension's own pages. */
export interface ChatSuggestions {
  /** Whether the chat was opened from one of its pages (the context's `page`, lower-cased). */
  matches: (page: string) => boolean
  questions: string[]
}

/**
 * Runs a feed-card action (e.g. "acknowledge") on one entity of the slot's type. It gets the caller's query client, so
 * it can refresh its own queries once the action settles.
 */
export type EntityActionHandler = (action: string, entityId: string, queryClient: QueryClient) => Promise<void>

export interface Extensions {
  routes: ExtensionRoute[]
  navItems: ExtensionNavItem[]
  agentMeta: AgentMeta[]
  agentPages: Record<string, ComponentType>
  agentDetailTabs: AgentDetailTab[]
  /** Sections of one agent's page, in registry order; `agentDetailTabs` adds a tab to every agent's page. */
  agentSections: AgentPageSection[]
  homeAgentCards: Record<string, ComponentType<HomeAgentCardProps>>
  settingsTabs: SettingsTab[]
  /** Command-palette search groups, after services and SLOs, in registry order. */
  searchGroups: SearchGroup[]
  /** Queries live events refresh, on top of core's own. */
  liveQueries: LiveQuery[]
  /** Chat suggestions for an extension's pages; the first that matches wins over core's. */
  chatSuggestions: ChatSuggestions[]
  chat: ChatExtension
  /** Feed-card actions by entity type (the part of the card id before the first "-"). */
  entityActions: Record<string, EntityActionHandler>
  /** What a signed-out visitor sees at "/"; absent sends them to the login page. */
  landing?: ComponentType
}

/** What the chat panel lends an extension: post messages and show it working. */
export interface ChatHost {
  addMessage: (msg: ChatMessage) => void
  setBusy: (busy: boolean) => void
}

/**
 * Extra behaviour for the chat panel. An extension's own messages carry its
 * `source` and are drawn by its `MessageBubble`.
 */
export interface ChatExtension {
  /** Messages with this `source` are drawn by `MessageBubble`. */
  source?: string
  /** Mounted at the top of the panel for its whole life (alerts, live events). */
  Banner?: ComponentType<{ host: ChatHost }>
  /** Runs before a send; returns true when the extension handled the text. */
  interceptSend?: (text: string, host: ChatHost, navigate: (to: string) => void) => boolean
  MessageBubble?: ComponentType<{ message: ChatMessage }>
  /** Shown while the extension is busy (see `ChatHost.setBusy`). */
  TypingIndicator?: ComponentType
}
