import { useState, useMemo, useCallback } from 'react'
import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { CheckCheck, ChevronLeft, ChevronRight } from 'lucide-react'
import { toast } from 'sonner'
import { PageHeader } from '../components/PageHeader'
import { EmptyState } from '../components/EmptyState'
import { TablePageSkeleton } from '../components/Spinner'
import { formatRelativeTime, formatTimestamp } from '../lib/format'
import { servesPath } from '../lib/served-paths'
import { api } from '../api/client'
import type { NotificationInboxItem } from '../api/client'

const ITEMS_PER_PAGE = 30

const severityDotColors: Record<string, string> = {
  critical: 'bg-red-500',
  high: 'bg-amber-500',
  medium: 'bg-yellow-400',
  low: 'bg-blue-400',
  info: 'bg-blue-300',
}

const typeLabels: Record<string, string> = {
  incident: 'Incident',
  approval: 'Approval',
  slo_alert: 'SLO Alert',
  agent_action: 'Agent Action',
  agent_error: 'Agent Error',
  system: 'System',
}

export function Notifications() {
  const queryClient = useQueryClient()
  const navigate = useNavigate()
  const [channelFilter, setChannelFilter] = useState<string>('all')
  const [page, setPage] = useState(1)

  const inboxQuery = useQuery({
    queryKey: ['notifications', 'inbox'],
    queryFn: () => api.getNotificationInbox(),
    refetchInterval: 30_000,
  })

  const markReadMutation = useMutation({
    mutationFn: (id: string) => api.markNotificationRead(id),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['notifications', 'inbox'] })
    },
  })

  const markAllReadMutation = useMutation({
    mutationFn: () => api.markAllNotificationsRead(),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['notifications', 'inbox'] })
      toast.success('All notifications marked as read')
    },
  })

  const items = inboxQuery.data ?? []

  const typeOptions = useMemo(() => {
    const types = new Set(items.map((n: NotificationInboxItem) => n.type))
    return Array.from(types).sort()
  }, [items])

  const filtered = useMemo(() => {
    if (channelFilter === 'all') return items
    return items.filter((n: NotificationInboxItem) => n.type === channelFilter)
  }, [items, channelFilter])

  const totalPages = Math.max(1, Math.ceil(filtered.length / ITEMS_PER_PAGE))
  const paginated = useMemo(() => {
    const start = (page - 1) * ITEMS_PER_PAGE
    return filtered.slice(start, start + ITEMS_PER_PAGE)
  }, [filtered, page])

  const unreadCount = useMemo(
    () => items.filter((n: NotificationInboxItem) => !n.read).length,
    [items],
  )

  const handleNotificationClick = useCallback(
    (n: NotificationInboxItem) => {
      if (!n.read) {
        markReadMutation.mutate(n.id)
      }
      // A link to a page this build doesn't have stays put: the item still shows and reads.
      if (servesPath(n.link)) {
        navigate(n.link)
      }
    },
    [markReadMutation, navigate],
  )

  // Reset page when filter changes
  const handleFilterChange = useCallback((filter: string) => {
    setChannelFilter(filter)
    setPage(1)
  }, [])

  if (inboxQuery.isLoading) return <TablePageSkeleton rows={8} cols={4} />

  return (
    <div className="space-y-6">
      <PageHeader
        title="Notifications"
        subtitle={`${items.length} notifications${unreadCount > 0 ? ` (${unreadCount} unread)` : ''}`}
        actions={
          <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
            <div className="flex flex-wrap gap-1">
              <FilterButton
                label="All"
                active={channelFilter === 'all'}
                onClick={() => handleFilterChange('all')}
              />
              {typeOptions.map((ct: string) => (
                <FilterButton
                  key={ct}
                  label={typeLabels[ct] ?? ct}
                  active={channelFilter === ct}
                  onClick={() => handleFilterChange(ct)}
                />
              ))}
            </div>
            {unreadCount > 0 && (
              <button
                onClick={() => markAllReadMutation.mutate()}
                disabled={markAllReadMutation.isPending}
                className="inline-flex items-center gap-1.5 px-3 py-1.5 text-xs font-medium rounded-md bg-primary-50 text-primary-700 border border-primary-200 hover:bg-primary-100 dark:bg-primary-900/30 dark:text-primary-300 dark:border-primary-800 dark:hover:bg-primary-900/50 transition-colors disabled:opacity-50"
              >
                <CheckCheck className="w-3.5 h-3.5" />
                Mark All Read
              </button>
            )}
          </div>
        }
      />

      {filtered.length === 0 && (
        <EmptyState
          icon="agents"
          title="No notifications yet"
          description="Notifications will appear here when agents send alerts."
        />
      )}

      <div className="space-y-2">
        {paginated.map((n: NotificationInboxItem) => (
          <button
            key={n.id}
            type="button"
            onClick={() => handleNotificationClick(n)}
            className={`w-full text-left rounded-lg border shadow-card p-4 transition-colors cursor-pointer ${
              n.read
                ? 'bg-[var(--color-card-bg,#ffffff)] border-surface-200 hover:border-surface-300'
                : 'bg-[var(--color-bg-secondary,#f9fafb)] border-primary-200 dark:border-primary-800 hover:border-primary-300 dark:hover:border-primary-700'
            }`}
          >
            <div className="flex items-start gap-3">
              {/* Unread dot indicator */}
              <div className="flex-shrink-0 mt-1.5">
                {!n.read ? (
                  <span className="block w-2.5 h-2.5 rounded-full bg-primary-500 ring-2 ring-primary-100 dark:ring-primary-900" />
                ) : (
                  <span className="block w-2.5 h-2.5 rounded-full bg-transparent" />
                )}
              </div>

              {/* Severity dot */}
              <div className="flex-shrink-0 mt-1.5">
                <span
                  className={`block w-2.5 h-2.5 rounded-full ${severityDotColors[n.severity] ?? 'bg-surface-300'}`}
                  title={`Severity: ${n.severity}`}
                />
              </div>

              {/* Content */}
              <div className="flex-1 min-w-0">
                <div className="flex items-center justify-between gap-2 mb-1">
                  <h3
                    className={`text-sm truncate ${
                      n.read
                        ? 'font-normal text-[var(--color-text-secondary)]'
                        : 'font-semibold text-[var(--color-text-primary)]'
                    }`}
                  >
                    {n.title}
                  </h3>
                  <span className="flex-shrink-0 text-xs text-[var(--color-text-tertiary)]" title={formatTimestamp(n.created_at)}>
                    {formatRelativeTime(n.created_at)}
                  </span>
                </div>

                <p
                  className={`text-sm mb-2 line-clamp-2 ${
                    n.read ? 'text-[var(--color-text-tertiary)]' : 'text-[var(--color-text-secondary)]'
                  }`}
                >
                  {n.body}
                </p>

                <div className="flex items-center gap-2">
                  <span
                    className={`inline-flex items-center rounded-md font-medium px-2 py-0.5 text-xs border ${
                      n.type === 'incident'
                        ? 'bg-red-50 text-red-700 border-red-200 dark:bg-red-900/20 dark:text-red-400 dark:border-red-800'
                        : n.type === 'approval'
                          ? 'bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-900/20 dark:text-amber-400 dark:border-amber-800'
                          : n.type === 'slo_alert'
                            ? 'bg-orange-50 text-orange-700 border-orange-200 dark:bg-orange-900/20 dark:text-orange-400 dark:border-orange-800'
                            : 'bg-surface-100 text-surface-600 border-surface-200 dark:bg-surface-800 dark:text-surface-400 dark:border-surface-700'
                    }`}
                  >
                    {typeLabels[n.type] ?? n.type}
                  </span>
                  <span className="inline-flex items-center rounded-md font-medium px-2 py-0.5 text-xs border bg-surface-50 text-surface-600 border-surface-200 dark:bg-surface-800 dark:text-surface-400 dark:border-surface-700 capitalize">
                    {n.severity}
                  </span>
                  {/* Offered only where a click opens a page, the same check as handleNotificationClick. */}
                  {servesPath(n.link) && (
                    <span className="text-xs text-primary-600 dark:text-primary-400 hover:underline">
                      View details
                    </span>
                  )}
                </div>
              </div>
            </div>
          </button>
        ))}
      </div>

      {/* Pagination */}
      {filtered.length > ITEMS_PER_PAGE && (
        <div className="flex items-center justify-between pt-2">
          <span className="text-xs text-[var(--color-text-tertiary)]">
            Showing {(page - 1) * ITEMS_PER_PAGE + 1}-{Math.min(page * ITEMS_PER_PAGE, filtered.length)} of {filtered.length}
          </span>
          <div className="flex items-center gap-1">
            <button
              onClick={() => setPage(p => Math.max(1, p - 1))}
              disabled={page <= 1}
              className="p-1.5 rounded-md text-[var(--color-text-tertiary)] hover:text-[var(--color-text-primary)] hover:bg-[var(--color-bg-secondary)] transition-colors disabled:opacity-30 disabled:cursor-not-allowed"
              aria-label="Previous page"
            >
              <ChevronLeft className="w-4 h-4" />
            </button>
            <span className="px-2 text-xs text-[var(--color-text-secondary)]">
              {page} / {totalPages}
            </span>
            <button
              onClick={() => setPage(p => Math.min(totalPages, p + 1))}
              disabled={page >= totalPages}
              className="p-1.5 rounded-md text-[var(--color-text-tertiary)] hover:text-[var(--color-text-primary)] hover:bg-[var(--color-bg-secondary)] transition-colors disabled:opacity-30 disabled:cursor-not-allowed"
              aria-label="Next page"
            >
              <ChevronRight className="w-4 h-4" />
            </button>
          </div>
        </div>
      )}
    </div>
  )
}

function FilterButton({ label, active, onClick }: { label: string; active: boolean; onClick: () => void }) {
  return (
    <button
      onClick={onClick}
      className={`px-3 py-1.5 text-xs rounded-md transition-colors capitalize ${
        active
          ? 'bg-primary-50 text-primary-600 border border-primary-300 dark:bg-primary-900/30 dark:text-primary-400 dark:border-primary-700'
          : 'text-surface-600 hover:text-surface-900 hover:bg-surface-100 border border-transparent dark:text-surface-400 dark:hover:text-surface-200 dark:hover:bg-surface-800'
      }`}
    >
      {label}
    </button>
  )
}
