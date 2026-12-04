import { useMemo, useCallback, useEffect, useRef } from 'react'
import { Menu, Search, Sun, Moon, Monitor, PanelLeft, PanelLeftClose } from 'lucide-react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { NavLink, useLocation, useNavigate } from 'react-router-dom'
import { SIDEBAR_ID, useSidebar } from './SidebarContext'
import { usePageLabel } from './PageTitleContext'
import { useTheme } from '../../contexts/ThemeContext'
import { useCommandPalette } from '../../contexts/CommandPaletteContext'
import { useWebSocket } from '../../hooks/useWebSocket'
import { TimeControl } from '@/ui/TimeControl'
import { Kbd, ModeChip } from '@/ui/Chip'
import { extensions } from '@extensions'
import { useLLMStatus } from '../../contexts/LLMStatusContext'
import { NotificationCenter, type NotificationItem } from '../NotificationCenter'
import { api } from '../../api/client'
import { agentLabel } from '../../agents/meta'
import { Tooltip } from '../Tooltip'

const PATH_TITLES: Record<string, string> = {
  '/': 'Home',
  '/decisions': 'Decisions',
  '/services': 'Services',
  '/slos': 'SLOs',
  '/traces': 'Traces',
  '/report': 'Report',
  '/settings': 'Settings',
  '/notifications': 'Notifications',
}

/**
 * The pages the top bar's time range drives. A page without time drops the control
 * (design system, time control): one that doesn't follow it would only mislead. A
 * screen joins this list when it reads useTimeRange().
 */
const TIME_PAGES = [/^\/services$/, /^\/services\/[^/]+$/, /^\/report$/, /^\/slos\/[^/]+$/, /^\/traces$/]

/** A page's title: core's own, else the sidebar label of the registry page at that path. */
function titleOf(path: string): string | undefined {
  return PATH_TITLES[path] ?? extensions.navItems.find(item => item.to === path)?.label
}

interface Crumb {
  text: string
  /** Set when the crumb leads back to a list page. */
  to?: string
}

function usePageTitle(): { segments: Crumb[] } {
  const { pathname } = useLocation()
  const pageLabel = usePageLabel()
  const parts = pathname.split('/').filter(Boolean)

  if (parts.length === 0) return { segments: [{ text: 'Home' }] }
  const title = titleOf(pathname)
  if (title) return { segments: [{ text: title }] }

  // Dynamic routes: /services/:name, /agents/:id, etc. A page can name itself
  // (an SLO shows its name, not its id).
  const first = parts[0]!
  const base = `/${first}`
  const known = titleOf(base)
  const baseTitle = known ?? first.charAt(0).toUpperCase() + first.slice(1)
  if (parts.length >= 2) {
    const linkBack = known ? base : undefined
    const part = decodeURIComponent(parts[1]!)
    // An agent is named, never its id, even while its page's code is still loading
    const fallback = first === 'agents' ? agentLabel(part, 'Agent') : part
    return { segments: [{ text: baseTitle, to: linkBack }, { text: pageLabel ?? fallback }] }
  }
  return { segments: [{ text: baseTitle }] }
}

export function TopBar() {
  const { collapsed, toggle, mobileOpen, setMobileOpen, menuButtonRef } = useSidebar()
  const { pathname } = useLocation()
  const navigate = useNavigate()
  const { mode } = useLLMStatus()
  const showTime = TIME_PAGES.some(page => page.test(pathname))
  const { theme, setTheme } = useTheme()
  const queryClient = useQueryClient()
  const { connected: wsConnected, lastEvent } = useWebSocket()
  const prevEventRef = useRef(lastEvent)
  const { segments } = usePageTitle()
  const { open: openCommandPalette } = useCommandPalette()

  // When WebSocket is connected, reduce polling to 120s; otherwise keep 30s
  const inboxQuery = useQuery({
    queryKey: ['notifications', 'inbox'],
    queryFn: () => api.getNotificationInbox(),
    refetchInterval: wsConnected ? 120_000 : 30_000,
  })

  // Invalidate notification cache on relevant WebSocket events
  useEffect(() => {
    if (!lastEvent || lastEvent === prevEventRef.current) return
    prevEventRef.current = lastEvent
    const t = lastEvent.type
    if (
      t === 'approval_requested' ||
      t === 'approval_resolved' ||
      t === 'slo_budget_alert' ||
      t === 'budget_alert' ||
      t === 'agent_error' ||
      t.startsWith('notification')
    ) {
      queryClient.invalidateQueries({ queryKey: ['notifications', 'inbox'] })
    }
    // A request closed by itself leaves an open queue now, not at its next poll
    if (t === 'approval_requested' || t === 'approval_resolved') {
      queryClient.invalidateQueries({ queryKey: ['approvals'] })
    }
  }, [lastEvent, queryClient])

  const markReadMutation = useMutation({
    mutationFn: (id: string) => api.markNotificationRead(id),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['notifications', 'inbox'] }),
  })

  const markAllReadMutation = useMutation({
    mutationFn: () => api.markAllNotificationsRead(),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ['notifications', 'inbox'] }),
  })

  const notifications = useMemo<NotificationItem[]>(() => {
    return (inboxQuery.data || []) as NotificationItem[]
  }, [inboxQuery.data])

  const handleMarkRead = useCallback((id: string) => markReadMutation.mutate(id), [markReadMutation])
  const handleMarkAllRead = useCallback(() => markAllReadMutation.mutate(), [markAllReadMutation])

  const THEME_LABELS: Record<string, string> = {
    light: 'Light mode',
    dark: 'Dark mode',
    system: 'System theme',
  }

  const cycleTheme = () => {
    const cycle: Record<string, 'light' | 'dark' | 'system'> = {
      light: 'dark',
      dark: 'system',
      system: 'light',
    }
    setTheme(cycle[theme] ?? 'light')
  }

  return (
    <header data-print="hide" className="h-10 fixed top-0 left-0 right-0 z-50 border-b border-[var(--color-border-primary)] bg-[var(--color-card-bg)] flex items-center">
      {/* Left section: logo — matches sidebar width exactly */}
      <div
        className="hidden md:flex items-center justify-between h-full border-r border-[var(--color-border-primary)] shrink-0 transition-all duration-200"
        style={{ width: collapsed ? 56 : 240 }}
      >
        <NavLink to="/" className={`flex items-center gap-2 ${collapsed ? 'mx-auto' : 'pl-4'}`}>
          <div className="w-7 h-7 rounded-lg bg-primary-600 flex items-center justify-center shrink-0">
            <span className="text-white text-xs font-bold">AT</span>
          </div>
          {!collapsed && (
            <span className="text-lg font-semibold text-[var(--color-text-primary)]">AgentTel</span>
          )}
        </NavLink>
        {!collapsed && (
          <button
            onClick={toggle}
            className="mr-2 p-1 rounded-md text-[var(--color-text-tertiary)] hover:text-[var(--color-text-primary)] hover:bg-[var(--color-bg-secondary)] transition-colors"
            aria-label="Collapse sidebar"
          >
            <PanelLeftClose className="w-4 h-4" />
          </button>
        )}
        {collapsed && (
          <button
            onClick={toggle}
            className="absolute left-[42px] p-0.5 rounded-md text-[var(--color-text-tertiary)] hover:text-[var(--color-text-primary)] hover:bg-[var(--color-bg-secondary)] transition-colors"
            aria-label="Expand sidebar"
          >
            <PanelLeft className="w-3.5 h-3.5" />
          </button>
        )}
      </div>

      {/* Mobile hamburger: a disclosure that opens and closes the drawer, named as the drawer is and saying whether
          it's open. Focus comes back to it when the drawer closes with focus in it. */}
      <button
        ref={menuButtonRef}
        onClick={() => setMobileOpen(!mobileOpen)}
        className="md:hidden p-1.5 ml-2 rounded-md text-[var(--color-text-tertiary)] hover:text-[var(--color-text-primary)] hover:bg-[var(--color-bg-secondary)] transition-colors"
        aria-label="Main navigation"
        aria-expanded={mobileOpen}
        aria-controls={SIDEBAR_ID}
      >
        <Menu className="w-5 h-5" />
      </button>

      {/* Right section: breadcrumb + actions */}
      <div className="flex-1 flex items-center px-4 gap-3 min-w-0">
        {/* Page title / breadcrumb */}
        <div className="hidden md:flex items-center text-sm font-medium text-[var(--color-text-primary)]">
          {segments.map((segment, i) => (
            <span key={i} className="flex items-center">
              {i > 0 && <span className="text-[var(--color-text-tertiary)] mx-1.5">/</span>}
              {segment.to ? (
                <NavLink to={segment.to} className="hover:text-primary-600 transition-colors">{segment.text}</NavLink>
              ) : (
                <span className={i > 0 ? 'text-[var(--color-text-secondary)]' : ''}>{segment.text}</span>
              )}
            </span>
          ))}
        </div>

        <div className="flex-1" />

        {/* What the agents run on, only when it isn't the LLM: a chip, not a toast */}
        <ModeChip mode={mode} onClick={() => navigate('/settings/llm')} />

        {/* One time range for the page, in the URL */}
        {showTime && <TimeControl />}

        {/* Search. It names itself the command palette's opener, for focus to come back to as the palette closes, as
            the sidebar's Ask Agent does for the chat: a click doesn't focus a button in Safari, or in Firefox on
            macOS */}
        <button
          onClick={e => openCommandPalette({ opener: e.currentTarget })}
          className="hidden sm:flex items-center gap-1.5 h-[26px] px-2.5 rounded-md border border-line-strong bg-surface text-xs text-text-3 hover:text-text transition-colors"
          aria-label="Search (⌘K)"
        >
          <Search className="w-3.5 h-3.5" />
          <span>Search</span>
          <Kbd>⌘K</Kbd>
        </button>

        {/* Notifications */}
        <NotificationCenter
          notifications={notifications}
          onMarkRead={handleMarkRead}
          onMarkAllRead={handleMarkAllRead}
        />

        {/* Theme toggle, cycling Light → Dark → System; on a phone it's in Settings → General */}
        <Tooltip content={THEME_LABELS[theme] ?? 'Toggle theme'} side="bottom">
          <button
            onClick={cycleTheme}
            className="hidden sm:inline-flex p-1.5 rounded-md text-[var(--color-text-tertiary)] hover:text-[var(--color-text-primary)] hover:bg-[var(--color-bg-secondary)] transition-colors"
            aria-label={`Theme: ${THEME_LABELS[theme] ?? theme}. Click to cycle.`}
          >
            {theme === 'light' && <Sun className="w-4 h-4" />}
            {theme === 'dark' && <Moon className="w-4 h-4" />}
            {theme === 'system' && <Monitor className="w-4 h-4" />}
          </button>
        </Tooltip>
      </div>
    </header>
  )
}
