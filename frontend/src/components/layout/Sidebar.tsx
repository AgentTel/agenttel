import { useState } from 'react'
import {
  Home, CheckCircle, MessageSquare,
  Settings, Database, Coins,
  LogOut, KeyRound, FileText, Network,
  Server, Target, GitBranch,
} from 'lucide-react'
import { extensions } from '@extensions'
import type { ExtensionNavItem } from '../../extensions/types'
import { useApprovals } from '../../hooks/useApprovals'
import { useAuth } from '../../auth/useAuth'
import { useChatPanel } from '../../contexts/ChatPanelContext'
import { useSidebar } from './SidebarContext'
import { SidebarItem } from './SidebarItem'
import { SidebarGroup } from './SidebarGroup'
import { SidebarAgentList } from './SidebarAgentList'
import { Tooltip } from '../Tooltip'
import { ChangePasswordDialog } from '../ChangePasswordDialog'

export interface SidebarProps {
  showLogout?: boolean
  username?: string
}

export function Sidebar({ showLogout = true, username }: SidebarProps) {
  const { collapsed, mobileOpen, setMobileOpen } = useSidebar()
  const approvals = useApprovals()
  const auth = useAuth()
  const [changingPassword, setChangingPassword] = useState(false)
  const { open: openChat } = useChatPanel()

  const pendingCount = approvals.data?.length ?? 0

  const sidebarWidth = collapsed ? 'w-14' : 'w-60'

  return (
    <>
      {/* Mobile overlay */}
      {mobileOpen && (
        <div
          className="fixed inset-0 bg-black/40 z-40 md:hidden"
          onClick={() => setMobileOpen(false)}
        />
      )}

      <aside
        aria-label="Main navigation"
        className={`fixed top-10 left-0 bottom-0 z-40 bg-[var(--color-sidebar-bg,#ffffff)] border-r border-[var(--color-border-primary,theme(colors.surface.200))] flex flex-col transition-all duration-200 ${
          mobileOpen
            ? 'w-60 translate-x-0'
            : `${sidebarWidth} -translate-x-full md:translate-x-0`
        }`}
      >
        {/* Navigation */}
        <nav className="flex-1 overflow-y-auto py-2 px-2 space-y-0.5">
          <SidebarItem to="/" icon={<Home className="w-4 h-4" />} label="Home" end />
          <SidebarItem to="/services" icon={<Server className="w-4 h-4" />} label="Services" />
          <SidebarItem to="/slos" icon={<Target className="w-4 h-4" />} label="SLOs" />
          <ExtensionItemsAfter group="main" label="SLOs" />
          <SidebarItem to="/traces" icon={<GitBranch className="w-4 h-4" />} label="Traces" />
          <SidebarItem
            to="/approvals"
            icon={<CheckCircle className="w-4 h-4" />}
            label="Approvals"
            badge={pendingCount}
            badgeColor="bg-amber-500"
          />
          <SidebarItem to="/topology" icon={<Network className="w-4 h-4" />} label="Topology" />
          <SidebarItem to="/report" icon={<FileText className="w-4 h-4" />} label="Report" />

          <SidebarAgentList />

          <SidebarGroup label="Settings" defaultOpen={false}>
            <SidebarItem to="/settings" icon={<Settings className="w-4 h-4" />} label="General" />
            <SidebarItem to="/data-sources" icon={<Database className="w-4 h-4" />} label="Data Sources" />
            <SidebarItem to="/llm-usage" icon={<Coins className="w-4 h-4" />} label="LLM Usage" />
            <ExtensionItemsAfter group="settings" label="LLM Usage" />
          </SidebarGroup>
        </nav>

        {/* Chat button */}
        <div className={`border-t border-[var(--color-border-primary,theme(colors.surface.200))] p-2 shrink-0`}>
          {collapsed ? (
            <Tooltip content="Ask Agent" side="right">
              <button
                onClick={() => openChat()}
                className="w-full p-2 rounded-lg text-surface-500 hover:text-primary-600 hover:bg-primary-50 transition-colors flex items-center justify-center"
                aria-label="Open chat"
              >
                <MessageSquare className="w-4 h-4" />
              </button>
            </Tooltip>
          ) : (
            <button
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
