import { useState, useMemo } from 'react'
import { useNotifications } from '../hooks'
import { PageHeader, StatusBadge, EmptyState, Spinner } from '../components'
import { formatTimestamp } from '../lib/format'

const channelColors: Record<string, string> = {
  slack: 'bg-purple-50 text-purple-700 border-purple-200',
  email: 'bg-blue-50 text-blue-700 border-blue-200',
  pagerduty: 'bg-red-50 text-red-700 border-red-200',
  webhook: 'bg-green-50 text-green-700 border-green-200',
}

export default function Notifications() {
  const notifications = useNotifications()
  const [channelFilter, setChannelFilter] = useState<string>('all')

  // Collect unique channel types for filter
  const channelTypes = useMemo(() => {
    if (!notifications.data) return []
    const types = new Set(notifications.data.map(n => n.channel_type))
    return Array.from(types).sort()
  }, [notifications.data])

  const filtered = useMemo(() => {
    if (!notifications.data) return []
    if (channelFilter === 'all') return notifications.data
    return notifications.data.filter(n => n.channel_type === channelFilter)
  }, [notifications.data, channelFilter])

  if (notifications.isLoading) return <Spinner label="Loading notifications..." />

  return (
    <div className="space-y-6">
      <PageHeader
        title="Notifications"
        subtitle="Alert notifications sent by agents"
        actions={
          <div className="flex gap-1">
            <FilterButton
              label="All"
              active={channelFilter === 'all'}
              onClick={() => setChannelFilter('all')}
            />
            {channelTypes.map(ct => (
              <FilterButton
                key={ct}
                label={ct}
                active={channelFilter === ct}
                onClick={() => setChannelFilter(ct)}
              />
            ))}
          </div>
        }
      />

      {filtered.length === 0 && (
        <EmptyState
          icon="agents"
          title="No notifications yet"
          description="Notifications will appear here when agents send alerts through configured channels."
        />
      )}

      <div className="space-y-3">
        {filtered.map(n => (
          <div
            key={n.id}
            className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-4"
          >
            <div className="flex items-center justify-between mb-2">
              <div className="flex items-center gap-2">
                <span
                  className={`inline-flex items-center border rounded-md font-medium px-2 py-0.5 text-xs ${
                    channelColors[n.channel_type] ?? 'bg-surface-100 text-surface-600 border-surface-200'
                  }`}
                >
                  {n.channel_type}
                </span>
                <h3 className="text-sm font-medium text-surface-800">{n.subject}</h3>
              </div>
              <StatusBadge variant={n.status === 'sent' ? 'success' : n.status === 'failed' ? 'error' : 'pending'} label={n.status} />
            </div>
            <p className="text-sm text-surface-600 mb-2">{n.body}</p>
            <div className="flex gap-4 text-xs text-surface-500">
              <span>To: {n.recipient}</span>
              <span>{formatTimestamp(n.created_at)}</span>
            </div>
          </div>
        ))}
      </div>
    </div>
  )
}

function FilterButton({ label, active, onClick }: { label: string; active: boolean; onClick: () => void }) {
  return (
    <button
      onClick={onClick}
      className={`px-3 py-1.5 text-xs rounded-md transition-colors capitalize ${
        active
          ? 'bg-primary-50 text-primary-600 border border-primary-300'
          : 'text-surface-600 hover:text-surface-900 hover:bg-surface-100 border border-transparent'
      }`}
    >
      {label}
    </button>
  )
}
