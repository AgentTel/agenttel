import { useEffect, useState, useCallback, useMemo, useRef } from 'react'
import { Command } from 'cmdk'
import * as Dialog from '@radix-ui/react-dialog'
import { useNavigate } from 'react-router-dom'
import { useQuery } from '@tanstack/react-query'
import {
  Server, Target,
  CheckCircle, Activity, Database, Coins, Network, FileText,
  Settings, Search, Clock, Loader2, MessageSquare, Home,
} from 'lucide-react'
import { extensions } from '@extensions'
import { allAgentMeta, agentPath } from '../agents/meta'
import type { SearchGroup } from '../extensions/types'
import type { ReactNode } from 'react'
import { api } from '../api/client'
import type { ServiceInfo, SloInfo } from '../api/client'
import { useRecentPages } from '../hooks/useRecentPages'
import { useChatPanel } from '../contexts/ChatPanelContext'
import { useCommandPalette } from '../contexts/CommandPaletteContext'
import { takesFocus } from '../lib/focus'
import { useLastInputWasKey } from '../hooks/useLastInputWasKey'

interface PageItem {
  label: string
  path: string
  icon: ReactNode
  group: string
}

const corePages: PageItem[] = [
  { label: 'Home', path: '/', icon: <Home className="w-4 h-4" />, group: 'Pages' },
  { label: 'Decisions', path: '/decisions', icon: <CheckCircle className="w-4 h-4" />, group: 'Pages' },
  { label: 'Report', path: '/report', icon: <FileText className="w-4 h-4" />, group: 'Pages' },
  { label: 'Services', path: '/services', icon: <Server className="w-4 h-4" />, group: 'Services' },
  { label: 'Service map', path: '/services?view=map', icon: <Network className="w-4 h-4" />, group: 'Services' },
  { label: 'SLOs', path: '/slos', icon: <Target className="w-4 h-4" />, group: 'Services' },
  { label: 'Traces', path: '/traces', icon: <Activity className="w-4 h-4" />, group: 'Services' },
  { label: 'General', path: '/settings/general', icon: <Settings className="w-4 h-4" />, group: 'Settings' },
  { label: 'Connect your app', path: '/settings/connect', icon: <Database className="w-4 h-4" />, group: 'Settings' },
  { label: 'Agent policies', path: '/settings/policies', icon: <Settings className="w-4 h-4" />, group: 'Settings' },
  { label: 'LLM', path: '/settings/llm', icon: <Settings className="w-4 h-4" />, group: 'Settings' },
  { label: 'LLM usage', path: '/settings/usage', icon: <Coins className="w-4 h-4" />, group: 'Settings' },
  { label: 'Notifications', path: '/settings/notifications', icon: <Settings className="w-4 h-4" />, group: 'Settings' },
]

/** Core pages plus registry pages; a registry page joins the group of the page it follows. */
function allPages(): PageItem[] {
  return [
    ...corePages,
    ...extensions.navItems.map(item => ({
      label: item.label,
      path: item.to,
      icon: item.icon,
      group: corePages.find(p => p.label === item.after)?.group ?? (item.group === 'settings' ? 'Settings' : 'Pages'),
    })),
  ]
}

function agentPageItems(): PageItem[] {
  return allAgentMeta().map(meta => {
    const Icon = meta.icon
    return { label: meta.label, path: agentPath(meta.id), icon: <Icon className="w-4 h-4" />, group: 'Agents' }
  })
}

const MAX_RESULTS_PER_GROUP = 3

/** Debounce a string value by `delay` ms. */
function useDebouncedValue(value: string, delay: number): string {
  const [debounced, setDebounced] = useState(value)
  useEffect(() => {
    const timer = setTimeout(() => setDebounced(value), delay)
    return () => clearTimeout(timer)
  }, [value, delay])
  return debounced
}

/** Small badge showing the entity type next to a search result. */
function TypeBadge({ label }: { label: string }) {
  return (
    <span className="ml-auto shrink-0 text-[10px] font-medium px-1.5 py-0.5 rounded bg-surface-100 text-surface-500">
      {label}
    </span>
  )
}

/** Inline spinning loader. */
function SearchSpinner() {
  return <Loader2 className="w-3.5 h-3.5 text-surface-400 animate-spin" />
}

/**
 * One extension's search group (`extensions.searchGroups`): the first few matches and
 * "Show all". A component per group, so each calls its own hook.
 */
function ExtensionSearchResults({
  group,
  query,
  enabled,
  onLoading,
  go,
}: {
  group: SearchGroup
  query: string
  enabled: boolean
  onLoading: (id: string, loading: boolean) => void
  go: (path: string) => void
}) {
  const { matches, total = matches.length, isLoading } = group.useMatches(query, enabled)
  const loading = enabled && isLoading
  useEffect(() => {
    onLoading(group.id, loading)
    return () => onLoading(group.id, false)
  }, [group.id, loading, onLoading])
  if (!enabled || (!matches.length && !loading)) return null
  return (
    <Command.Group
      heading={
        <span className="flex items-center gap-2">
          {group.label}
          {loading && <SearchSpinner />}
        </span>
      }
      className="mb-1"
    >
      {matches.slice(0, MAX_RESULTS_PER_GROUP).map(match => (
        <Command.Item
          key={`${group.id}-${match.id}`}
          value={`${group.badge.toLowerCase()} ${match.title} ${(match.keywords ?? []).join(' ')}`}
          onSelect={() => go(match.to)}
          className="flex items-center gap-3 px-3 py-2 rounded-lg text-sm text-surface-700 cursor-pointer data-[selected=true]:bg-primary-50 dark:data-[selected=true]:bg-primary-900/30 data-[selected=true]:text-primary-700 dark:data-[selected=true]:text-primary-300"
        >
          <span className="text-surface-400">{group.icon}</span>
          <span className="truncate flex-1 min-w-0">{match.title}</span>
          {match.detail}
          <TypeBadge label={group.badge} />
        </Command.Item>
      ))}
      {total > MAX_RESULTS_PER_GROUP && (
        <Command.Item
          value={`show all ${group.label.toLowerCase()} ${query}`}
          onSelect={() => go(group.showAllPath)}
          className="flex items-center gap-3 px-3 py-1.5 rounded-lg text-xs text-primary-600 cursor-pointer data-[selected=true]:bg-primary-50 dark:data-[selected=true]:bg-primary-900/30"
        >
          Show all {total} {group.label.toLowerCase()}
        </Command.Item>
      )}
    </Command.Group>
  )
}

export function CommandPalette() {
  const pages = useMemo(allPages, [])
  const agentPages = useMemo(agentPageItems, [])
  const { isOpen: open, opener, close, toggle } = useCommandPalette()
  const [query, setQuery] = useState('')
  const navigate = useNavigate()
  const chatPanel = useChatPanel()
  const { recentPages } = useRecentPages()

  const debouncedQuery = useDebouncedValue(query, 300)
  const searchEnabled = debouncedQuery.length >= 3

  // ── Server-side data queries (shared TanStack Query cache keys) ──

  const servicesQuery = useQuery({
    queryKey: ['services'],
    queryFn: () => api.listServices(),
    enabled: searchEnabled,
    staleTime: 30_000,
  })

  const slosQuery = useQuery({
    queryKey: ['slos'],
    queryFn: api.listSlos,
    enabled: searchEnabled,
    staleTime: 30_000,
  })

  // Extension groups load on their own; the empty state still says "Searching..." for them
  const [loadingGroups, setLoadingGroups] = useState<ReadonlySet<string>>(new Set())
  const onGroupLoading = useCallback((id: string, loading: boolean) => {
    setLoadingGroups(prev => {
      if (prev.has(id) === loading) return prev
      const next = new Set(prev)
      if (loading) next.add(id)
      else next.delete(id)
      return next
    })
  }, [])

  // ── Client-side filtering of fetched data ──

  const lowerQuery = debouncedQuery.toLowerCase()

  const matchingServices = useMemo<ServiceInfo[]>(() => {
    if (!searchEnabled || !servicesQuery.data) return []
    return servicesQuery.data
      .filter(s => s.name.toLowerCase().includes(lowerQuery))
      .slice(0, MAX_RESULTS_PER_GROUP)
  }, [searchEnabled, servicesQuery.data, lowerQuery])

  const matchingSlos = useMemo<SloInfo[]>(() => {
    if (!searchEnabled || !slosQuery.data) return []
    return slosQuery.data
      .filter(s =>
        s.name.toLowerCase().includes(lowerQuery) ||
        s.service_name.toLowerCase().includes(lowerQuery),
      )
      .slice(0, MAX_RESULTS_PER_GROUP)
  }, [searchEnabled, slosQuery.data, lowerQuery])

  // Total match counts (before slicing) for "Show all N" affordance
  const totalServiceMatches = useMemo(() => {
    if (!searchEnabled || !servicesQuery.data) return 0
    return servicesQuery.data.filter(s => s.name.toLowerCase().includes(lowerQuery)).length
  }, [searchEnabled, servicesQuery.data, lowerQuery])

  const totalSloMatches = useMemo(() => {
    if (!searchEnabled || !slosQuery.data) return 0
    return slosQuery.data.filter(s =>
      s.name.toLowerCase().includes(lowerQuery) ||
      s.service_name.toLowerCase().includes(lowerQuery),
    ).length
  }, [searchEnabled, slosQuery.data, lowerQuery])

  const isSearching =
    searchEnabled &&
    (servicesQuery.isLoading || slosQuery.isLoading || loadingGroups.size > 0)

  const hasDataResults = matchingServices.length > 0 || matchingSlos.length > 0

  // ── Keyboard shortcut ──

  const handleKeyDown = useCallback((e: KeyboardEvent) => {
    if ((e.metaKey || e.ctrlKey) && e.key === 'k') {
      e.preventDefault()
      toggle()
    }
  }, [toggle])

  useEffect(() => {
    document.addEventListener('keydown', handleKeyDown)
    return () => document.removeEventListener('keydown', handleKeyDown)
  }, [handleKeyDown])

  // Reset query when the dialog closes
  useEffect(() => {
    if (!open) setQuery('')
  }, [open])

  // Closed without running an action (Escape, a click outside it, Ctrl+K again), it gives focus back to what opened it,
  // as a dialog does (WAI-ARIA APG, the dialog pattern): the control that opened it when that says so (the top bar's
  // Search, as the sidebar's Ask Agent does for the chat: a click focuses no button in Safari, or in Firefox on macOS,
  // so as it opens focus can be on the page's body, or still where it was), and otherwise what had focus as it opened
  // (the chat's question box, a control on the page, where Ctrl+K was pressed); when that's still on the page and
  // takes focus, not inert. Otherwise focus stays on the page's body, where it falls. Given back, it shows its ring
  // when the close came from a key (Escape, Ctrl+K again) and none when it came from a pointer (a click or a tap
  // outside it), as the chat's closes do, both through takesFocus; a field a person types into (the chat's question
  // box) shows its own either way, as browsers always draw it there. Left to the browser, the ring was missing after
  // some key closes (in Firefox, back to the top bar's Search clicked or to the drill's heading) and shown after some
  // clicks outside it (in every engine). And it scrolls nothing to bring it into view (preventScroll), as a dialog
  // element gives focus back (HTML's dialog close steps): no one can scroll the page under the palette, a modal one, so
  // its way back is where it was, the chat's question box in view. An action run places focus itself (the chat its
  // question box, a page its own), so then the palette leaves it be.
  const returnTo = useRef<Element | null>(null)
  const acted = useRef(false)
  const lastInputKey = useLastInputWasKey()
  const runAction = (run: () => void) => {
    acted.current = true
    run()
    close()
  }

  const go = (path: string) => runAction(() => navigate(path))

  return (
    <Dialog.Root
      open={open}
      // With no trigger, Radix only ever closes it (Escape, a click outside it)
      onOpenChange={next => {
        if (!next) close()
      }}
    >
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 bg-black/40 z-[400] data-[state=open]:animate-fade-in" />
        <Dialog.Content
          // Just before focus moves into it: its way back is the control that opened it when that said so, and
          // otherwise what has focus, which is what had it as it opened
          onOpenAutoFocus={() => {
            returnTo.current = opener ?? document.activeElement
            acted.current = false
          }}
          onCloseAutoFocus={e => {
            // Radix's own gives focus to a trigger, and the palette has none
            e.preventDefault()
            const back = returnTo.current
            returnTo.current = null
            if (!acted.current && back instanceof HTMLElement && back !== document.body) takesFocus(back, lastInputKey.current, { preventScroll: true })
          }}
          className="fixed left-1/2 top-[20%] -translate-x-1/2 z-[401] w-[calc(100%-2rem)] max-w-lg bg-[var(--color-card-bg,#ffffff)] rounded-xl shadow-2xl overflow-hidden focus:outline-none data-[state=open]:animate-scale-in"
        >
          <Command className="flex flex-col" loop>
            <div className="flex items-center gap-2 px-4 border-b border-surface-200">
              <Search className="w-4 h-4 text-surface-400 shrink-0" />
              <Command.Input
                placeholder="Search pages, agents, services and SLOs…"
                className="w-full py-3 text-sm text-surface-900 placeholder:text-surface-400 outline-none bg-transparent"
                value={query}
                onValueChange={setQuery}
              />
              {isSearching && <SearchSpinner />}
              <kbd className="hidden sm:inline-flex text-[10px] font-medium text-surface-400 bg-surface-100 px-1.5 py-0.5 rounded border border-surface-200">
                ESC
              </kbd>
            </div>
            <Command.List className="max-h-80 overflow-y-auto p-2">
              <Command.Empty className="py-8 text-center text-sm text-surface-500">
                {isSearching ? 'Searching...' : 'No results found.'}
              </Command.Empty>

              {/* ── Recent pages ── */}
              {recentPages.length > 0 && (
                <Command.Group heading="Recent" className="mb-1">
                  {recentPages.map(rp => (
                    <Command.Item
                      key={`recent-${rp.path}`}
                      value={`${rp.title} Recent`}
                      onSelect={() => go(rp.path)}
                      className="flex items-center gap-3 px-3 py-2 rounded-lg text-sm text-surface-700 cursor-pointer data-[selected=true]:bg-primary-50 dark:data-[selected=true]:bg-primary-900/30 data-[selected=true]:text-primary-700 dark:data-[selected=true]:text-primary-300"
                    >
                      <span className="text-surface-400"><Clock className="w-4 h-4" /></span>
                      {rp.title}
                    </Command.Item>
                  ))}
                </Command.Group>
              )}

              {/* ── Static page groups ── */}
              {(['Pages', 'Services', 'Settings'] as const).map(group => (
                <Command.Group key={group} heading={group} className="mb-1">
                  {pages.filter(p => p.group === group).map(p => (
                    <Command.Item
                      key={p.path}
                      value={`${p.label} ${p.group}`}
                      onSelect={() => go(p.path)}
                      className="flex items-center gap-3 px-3 py-2 rounded-lg text-sm text-surface-700 cursor-pointer data-[selected=true]:bg-primary-50 dark:data-[selected=true]:bg-primary-900/30 data-[selected=true]:text-primary-700 dark:data-[selected=true]:text-primary-300"
                    >
                      <span className="text-surface-400">{p.icon}</span>
                      {p.label}
                    </Command.Item>
                  ))}
                </Command.Group>
              ))}
              {/* ── Actions ── */}
              <Command.Group heading="Actions" className="mb-1">
                <Command.Item
                  value="Open Chat"
                  onSelect={() => runAction(() => chatPanel.open({ page: 'command-palette' }))}
                  className="flex items-center gap-3 px-3 py-2 rounded-lg text-sm text-surface-700 cursor-pointer data-[selected=true]:bg-primary-50 dark:data-[selected=true]:bg-primary-900/30 data-[selected=true]:text-primary-700 dark:data-[selected=true]:text-primary-300"
                >
                  <span className="text-surface-400"><MessageSquare className="w-4 h-4" /></span>
                  Open Chat
                </Command.Item>
              </Command.Group>

              <Command.Separator className="h-px bg-surface-100 my-1" />

              {/* ── Static agent group ── */}
              <Command.Group heading="Agents" className="mb-1">
                {agentPages.map(p => (
                  <Command.Item
                    key={p.path}
                    value={p.label}
                    onSelect={() => go(p.path)}
                    className="flex items-center gap-3 px-3 py-2 rounded-lg text-sm text-surface-700 cursor-pointer data-[selected=true]:bg-primary-50 dark:data-[selected=true]:bg-primary-900/30 data-[selected=true]:text-primary-700 dark:data-[selected=true]:text-primary-300"
                  >
                    <span className="text-surface-400">{p.icon}</span>
                    {p.label}
                  </Command.Item>
                ))}
              </Command.Group>

              {/* ── Dynamic data search results (query >= 3 chars) ── */}
              {searchEnabled && (hasDataResults || isSearching) && (
                <>
                  <Command.Separator className="h-px bg-surface-100 my-1" />

                  {/* Services */}
                  {(matchingServices.length > 0 || servicesQuery.isLoading) && (
                    <Command.Group
                      heading={
                        <span className="flex items-center gap-2">
                          Services
                          {servicesQuery.isLoading && <SearchSpinner />}
                        </span>
                      }
                      className="mb-1"
                    >
                      {matchingServices.map(svc => (
                        <Command.Item
                          key={`svc-${svc.name}`}
                          value={`service ${svc.name}`}
                          onSelect={() => go(`/services/${encodeURIComponent(svc.name)}`)}
                          className="flex items-center gap-3 px-3 py-2 rounded-lg text-sm text-surface-700 cursor-pointer data-[selected=true]:bg-primary-50 dark:data-[selected=true]:bg-primary-900/30 data-[selected=true]:text-primary-700 dark:data-[selected=true]:text-primary-300"
                        >
                          <span className="text-surface-400">
                            <Server className="w-4 h-4" />
                          </span>
                          <span className="truncate">{svc.name}</span>
                          <span className="text-[11px] text-surface-400 capitalize">{svc.tier}</span>
                          <TypeBadge label="Service" />
                        </Command.Item>
                      ))}
                      {totalServiceMatches > MAX_RESULTS_PER_GROUP && (
                        <Command.Item
                          value={`show all services ${debouncedQuery}`}
                          onSelect={() => go('/services')}
                          className="flex items-center gap-3 px-3 py-1.5 rounded-lg text-xs text-primary-600 cursor-pointer data-[selected=true]:bg-primary-50 dark:data-[selected=true]:bg-primary-900/30"
                        >
                          Show all {totalServiceMatches} services
                        </Command.Item>
                      )}
                    </Command.Group>
                  )}

                  {/* SLOs */}
                  {(matchingSlos.length > 0 || slosQuery.isLoading) && (
                    <Command.Group
                      heading={
                        <span className="flex items-center gap-2">
                          SLOs
                          {slosQuery.isLoading && <SearchSpinner />}
                        </span>
                      }
                      className="mb-1"
                    >
                      {matchingSlos.map(slo => (
                        <Command.Item
                          key={`slo-${slo.id}`}
                          value={`slo ${slo.name} ${slo.service_name}`}
                          onSelect={() => go(`/slos/${encodeURIComponent(slo.id)}`)}
                          className="flex items-center gap-3 px-3 py-2 rounded-lg text-sm text-surface-700 cursor-pointer data-[selected=true]:bg-primary-50 dark:data-[selected=true]:bg-primary-900/30 data-[selected=true]:text-primary-700 dark:data-[selected=true]:text-primary-300"
                        >
                          <span className="text-surface-400">
                            <Target className="w-4 h-4" />
                          </span>
                          <span className="truncate">{slo.name}</span>
                          <span className="text-[11px] text-surface-400">{slo.service_name}</span>
                          <TypeBadge label="SLO" />
                        </Command.Item>
                      ))}
                      {totalSloMatches > MAX_RESULTS_PER_GROUP && (
                        <Command.Item
                          value={`show all slos ${debouncedQuery}`}
                          onSelect={() => go('/slos')}
                          className="flex items-center gap-3 px-3 py-1.5 rounded-lg text-xs text-primary-600 cursor-pointer data-[selected=true]:bg-primary-50 dark:data-[selected=true]:bg-primary-900/30"
                        >
                          Show all {totalSloMatches} SLOs
                        </Command.Item>
                      )}
                    </Command.Group>
                  )}

                </>
              )}

              {/* Groups the registry adds, e.g. records from an extension's own pages */}
              {extensions.searchGroups.map(group => (
                <ExtensionSearchResults
                  key={group.id}
                  group={group}
                  query={lowerQuery}
                  enabled={searchEnabled}
                  onLoading={onGroupLoading}
                  go={go}
                />
              ))}
            </Command.List>
            <div className="border-t border-surface-100 px-4 py-2 flex items-center gap-4 text-[10px] text-surface-400">
              <span><kbd className="font-medium">↑↓</kbd> Navigate</span>
              <span><kbd className="font-medium">↵</kbd> Open</span>
              <span><kbd className="font-medium">ESC</kbd> Close</span>
            </div>
          </Command>
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  )
}
