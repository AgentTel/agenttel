import { useState, useMemo } from 'react'
import { useNotifications } from '../hooks'
import { PageHeader, StatusBadge, EmptyState, Spinner } from '../components'

const channelColors: Record<string, string> = {
  slack: 'bg-purple-500/15 text-purple-400 border-purple-500/20',
  email: 'bg-blue-500/15 text-blue-400 border-blue-500/20',
  pagerduty: 'bg-red-500/15 text-red-400 border-red-500/20',
  webhook: 'bg-green-500/15 text-green-400 border-green-500/20',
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
            className="bg-surface-800 rounded-lg border border-white/[0.06] p-4"
          >
            <div className="flex items-center justify-between mb-2">
              <div className="flex items-center gap-2">
                <span
                  className={`inline-flex items-center border rounded-md font-medium px-2 py-0.5 text-xs ${
                    channelColors[n.channel_type] ?? 'bg-gray-500/15 text-gray-400 border-gray-500/20'
                  }`}
                >
                  {n.channel_type}
                </span>
                <h3 className="text-sm font-medium text-gray-100">{n.subject}</h3>
              </div>
              <StatusBadge variant={n.status === 'sent' ? 'success' : n.status === 'failed' ? 'error' : 'pending'} label={n.status} />
            </div>
            <p className="text-sm text-gray-400 mb-2">{n.body}</p>
            <div className="flex gap-4 text-xs text-gray-500">
              <span>To: {n.recipient}</span>
              <span>{new Date(n.created_at).toLocaleString()}</span>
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
          ? 'bg-primary-600/20 text-primary-400 border border-primary-500/30'
          : 'text-gray-400 hover:text-white hover:bg-white/[0.04] border border-transparent'
      }`}
    >
      {label}
    </button>
  )
}
