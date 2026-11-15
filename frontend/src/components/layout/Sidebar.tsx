import { useLayoutEffect, useRef, useState } from 'react'
import {
  Home, CheckCircle, MessageSquare,
  Settings, LogOut, KeyRound, FileText,
  Server, Target, GitBranch,
} from 'lucide-react'
import { extensions } from '@extensions'
import type { ExtensionNavItem } from '../../extensions/types'
import { useDecisionCount } from '../decisions/useDecisionQueue'
import { useAuth } from '../../auth/useAuth'
import { useChatPanel } from '../../contexts/ChatPanelContext'
import { useMediaQuery } from '../../hooks/useMediaQuery'
import { useSidebar } from './SidebarContext'
import { SidebarItem } from './SidebarItem'
import { SidebarAgentList } from './SidebarAgentList'
import { Tooltip } from '../Tooltip'
import { ChangePasswordDialog } from '../ChangePasswordDialog'

export interface SidebarProps {
  showLogout?: boolean
  username?: string
}

/** Tailwind's md: from there up the sidebar is always shown (md:translate-x-0); below it, it's the phone's drawer. */
const MD_UP = '(min-width: 768px)'

export function Sidebar({ showLogout = true, username }: SidebarProps) {
  const { collapsed, mobileOpen, setMobileOpen, focusMenuButton } = useSidebar()
  const auth = useAuth()
  const [changingPassword, setChangingPassword] = useState(false)
  const { open: openChat, registerChatButton } = useChatPanel()
  const asideRef = useRef<HTMLElement>(null)
  const shown = useMediaQuery(MD_UP) || mobileOpen

  // The same list as the Decisions page and Home's Decide tab: proposals count one each
  const pendingCount = useDecisionCount()

  const sidebarWidth = collapsed ? 'w-14' : 'w-60'

  // Not shown, the sidebar is inert, so focus can't stay in it: when the drawer closes (a link in it closes it
  // as it goes) or the window narrows below md with focus in the sidebar, focus goes to the menu button that
  // opens the drawer (SidebarContext's one rule for focus that belongs in the closed drawer).
  useLayoutEffect(() => {
    if (!shown && asideRef.current?.contains(document.activeElement)) focusMenuButton()
  }, [shown, focusMenuButton])

  return (
    <>
      {/* Mobile overlay */}
      {mobileOpen && (
        <div
          className="fixed inset-0 bg-black/40 z-40 md:hidden"
          onClick={() => setMobileOpen(false)}
        />
      )}

      {/* Below md, the closed drawer slides off the screen and is inert: out of the tab order and the screen
          reader's reading. From md up it's always shown. As in the chat panel, '' sets inert and undefined
          removes it (React 18). */}
      <aside
        ref={asideRef}
        inert={shown ? undefined : ''}
        data-print="hide"
        aria-label="Main navigation"
        className={`fixed top-10 left-0 bottom-0 z-40 bg-[var(--color-sidebar-bg,#ffffff)] border-r border-[var(--color-border-primary,theme(colors.surface.200))] flex flex-col transition-all duration-200 ${
          mobileOpen
            ? 'w-60 translate-x-0'
            : `${sidebarWidth} -translate-x-full md:translate-x-0`
        }`}
      >
        {/* Navigation: seven places, each with one job (design system, app shell) */}
        <nav className="flex-1 overflow-y-auto py-2 px-2 space-y-0.5">
          <SidebarItem to="/" icon={<Home className="w-4 h-4" />} label="Home" end />
          <SidebarItem to="/decisions" icon={<CheckCircle className="w-4 h-4" />} label="Decisions" badge={pendingCount} />
          <SidebarItem to="/slos" icon={<Target className="w-4 h-4" />} label="SLOs" />
          <ExtensionItemsAfter group="main" label="SLOs" />
          <SidebarItem to="/services" icon={<Server className="w-4 h-4" />} label="Services" />
          <SidebarItem to="/traces" icon={<GitBranch className="w-4 h-4" />} label="Traces" />
          <SidebarItem to="/report" icon={<FileText className="w-4 h-4" />} label="Report" />

          <SidebarAgentList />
        </nav>

        {/* One Settings item: its sections have their own URLs */}
        <div className="border-t border-[var(--color-border-primary,theme(colors.surface.200))] p-2 shrink-0">
          <SidebarItem to="/settings" icon={<Settings className="w-4 h-4" />} label="Settings" />
        </div>

        {/* Chat button: the app's own, registered with the chat panel for focus to go to when it closes */}
        <div className={`border-t border-[var(--color-border-primary,theme(colors.surface.200))] p-2 shrink-0`}>
          {collapsed ? (
            <Tooltip content="Ask Agent" side="right">
              <button
                ref={registerChatButton}
                onClick={() => openChat()}
                className="w-full p-2 rounded-lg text-surface-500 hover:text-primary-600 hover:bg-primary-50 transition-colors flex items-center justify-center"
                aria-label="Ask Agent"
              >
                <MessageSquare className="w-4 h-4" />
              </button>
            </Tooltip>
          ) : (
            <button
              ref={registerChatButton}
              onClick={() => openChat()}
              className="w-full flex items-center gap-2 px-3 py-2 rounded-lg text-sm text-surface-600 hover:text-primary-700 hover:bg-primary-50 transition-colors"
            >
              <MessageSquare className="w-4 h-4" />
              <span>Ask Agent</span>
            </button>
          )}
        </div>

        {/* User footer */}
        <div className={`border-t border-[var(--color-border-primary,theme(colors.surface.200))] p-2 shrink-0 ${collapsed ? 'flex flex-col items-center gap-1' : 'flex items-center justify-between'}`}>
          {showLogout && username && !collapsed && (
            <span className="text-xs text-surface-500 truncate px-1">{username}</span>
          )}
          {showLogout && (
            <div className={collapsed ? 'flex flex-col items-center gap-1' : 'flex items-center'}>
              <Tooltip content="Change password" side={collapsed ? 'right' : 'top'}>
                <button
                  onClick={() => setChangingPassword(true)}
                  className="p-2 rounded-md text-surface-400 hover:text-surface-700 hover:bg-surface-100 transition-colors"
                  aria-label="Change password"
                >
                  <KeyRound className="w-4 h-4" />
                </button>
              </Tooltip>
              <Tooltip content="Sign out" side={collapsed ? 'right' : 'top'}>
                <button
                  onClick={auth.logout}
                  className="p-2 rounded-md text-surface-400 hover:text-surface-700 hover:bg-surface-100 transition-colors"
                  aria-label="Sign out"
                >
                  <LogOut className="w-4 h-4" />
                </button>
              </Tooltip>
            </div>
          )}
        </div>
        <ChangePasswordDialog open={changingPassword} onClose={() => setChangingPassword(false)} />
      </aside>
    </>
  )
}

/** Sidebar entries contributed through the extension registry, placed after a core entry. */
function ExtensionItemsAfter({ group, label }: { group: ExtensionNavItem['group']; label: string }) {
  const items = extensions.navItems.filter(item => item.group === group && item.after === label)
  return (
    <>
      {items.map(item => <ExtensionSidebarItem key={item.to} item={item} />)}
    </>
  )
}

const useNoBadge = () => 0

function ExtensionSidebarItem({ item }: { item: ExtensionNavItem }) {
  const useBadge = item.useBadge ?? useNoBadge
  const badge = useBadge()
  return <SidebarItem to={item.to} icon={item.icon} label={item.label} badge={badge} badgeColor={item.badgeColor} />
}
