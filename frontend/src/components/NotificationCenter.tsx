import { useCallback, useMemo } from 'react'
import { useNavigate } from 'react-router-dom'
import { Bell, Check } from 'lucide-react'
import * as DropdownMenu from '@radix-ui/react-dropdown-menu'
import { formatRelativeTime } from '../lib/format'
import { servesPath } from '../lib/served-paths'

// --- Types ---

export interface NotificationItem {
  id: string
  type: 'incident' | 'approval' | 'slo_alert' | 'agent_action' | 'agent_error' | 'system'
  title: string
  body: string
  severity: 'critical' | 'high' | 'medium' | 'low' | 'info'
  link: string
  read: boolean
  created_at: string
}

export interface NotificationCenterProps {
  notifications: NotificationItem[]
  onMarkRead: (id: string) => void
  onMarkAllRead: () => void
  className?: string
}

const severityDotColors: Record<string, string> = {
  critical: 'bg-red-500',
  high: 'bg-orange-500',
  medium: 'bg-amber-500',
  low: 'bg-blue-500',
  info: 'bg-surface-400',
}

// --- Main component ---

export function NotificationCenter({
  notifications,
  onMarkRead,
  onMarkAllRead,
  className = '',
}: NotificationCenterProps) {
  const navigate = useNavigate()

  const unreadCount = useMemo(
    () => notifications.filter((n) => !n.read).length,
    [notifications],
  )

  const handleClick = useCallback(
    (notification: NotificationItem) => {
      if (!notification.read) onMarkRead(notification.id)
      // A link to a page this build doesn't have stays put: the item still shows and reads.
      if (servesPath(notification.link)) navigate(notification.link)
    },
    [navigate, onMarkRead],
  )

  return (
    <DropdownMenu.Root>
      <DropdownMenu.Trigger asChild>
        <button
          className={`relative p-2 text-surface-500 hover:text-surface-700 transition-colors rounded-lg hover:bg-surface-100 ${className}`}
          aria-label={`Notifications${unreadCount > 0 ? ` (${unreadCount} unread)` : ''}`}
        >
          <Bell className="w-5 h-5" />
          {unreadCount > 0 && (
            <span className="absolute -top-0.5 -right-0.5 min-w-[18px] h-[18px] flex items-center justify-center text-[10px] font-bold text-white bg-red-500 rounded-full px-1">
              {unreadCount > 9 ? '9+' : unreadCount}
            </span>
          )}
        </button>
      </DropdownMenu.Trigger>

      <DropdownMenu.Portal>
        {/* Under reduced motion no animation once closed, so it's gone as it closes (ui/motion.ts says why) */}
        <DropdownMenu.Content
          align="end"
          sideOffset={8}
          className="w-96 bg-[var(--color-card-bg,#ffffff)] border border-[var(--color-border-primary,#e5e7eb)] rounded-xl shadow-lg z-50 overflow-hidden animate-scale-in motion-reduce:data-[state=closed]:animate-none"
        >
          {/* Header */}
          <div className="flex items-center justify-between px-4 py-3 border-b border-surface-100">
            <h3 className="text-sm font-semibold text-surface-900">Notifications</h3>
            {unreadCount > 0 && (
              <DropdownMenu.Item asChild>
                <button
                  onClick={onMarkAllRead}
                  className="inline-flex items-center gap-1 text-xs text-primary-600 hover:text-primary-800 transition-colors outline-none"
                >
                  <Check className="w-3 h-3" />
                  Mark all read
                </button>
              </DropdownMenu.Item>
            )}
          </div>

          {/* List */}
          <div className="max-h-[480px] overflow-y-auto divide-y divide-surface-50">
            {notifications.length === 0 && (
              <div className="py-8 text-center">
                <Bell className="w-8 h-8 text-surface-300 mx-auto mb-2" />
                <p className="text-sm text-surface-500">No notifications</p>
              </div>
            )}
            {notifications.slice(0, 20).map((notification) => (
              <DropdownMenu.Item
                key={notification.id}
                asChild
              >
                <button
                  onClick={() => handleClick(notification)}
                  className={`w-full text-left px-4 py-3 hover:bg-surface-50 transition-colors outline-none data-[highlighted]:bg-surface-50 ${
                    !notification.read ? 'border-l-2 border-l-primary-500 bg-primary-50/30 dark:bg-primary-900/20' : ''
                  }`}
                >
                  <div className="flex gap-2.5">
                    <span className={`w-2 h-2 rounded-full mt-1.5 shrink-0 ${severityDotColors[notification.severity] ?? 'bg-surface-400'}`} />
                    <div className="min-w-0 flex-1">
                      <p className={`text-sm truncate ${!notification.read ? 'font-medium text-surface-900' : 'text-surface-700'}`}>
                        {notification.title}
                      </p>
                      <p className="text-xs text-[var(--color-text-secondary,#6b7280)] line-clamp-2 mt-0.5">
                        {notification.body}
                      </p>
                      <p className="text-xs text-[var(--color-text-tertiary,#9ca3af)] mt-1">
                        {formatRelativeTime(notification.created_at)}
                      </p>
                    </div>
                  </div>
                </button>
              </DropdownMenu.Item>
            ))}
          </div>

          {/* Footer */}
          {notifications.length > 0 && (
            <div className="border-t border-surface-100 px-4 py-2.5">
              <DropdownMenu.Item asChild>
                <button
                  onClick={() => navigate('/notifications')}
                  className="text-xs text-primary-600 hover:text-primary-800 transition-colors w-full text-center outline-none"
                >
                  View all notifications &rarr;
                </button>
              </DropdownMenu.Item>
            </div>
          )}
        </DropdownMenu.Content>
      </DropdownMenu.Portal>
    </DropdownMenu.Root>
  )
}
