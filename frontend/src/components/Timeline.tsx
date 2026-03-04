interface TimelineItem {
  id: string
  timestamp: string
  source: string
  title: string
  description?: string
  variant?: 'info' | 'success' | 'warning' | 'error'
}

interface Props {
  items: TimelineItem[]
  maxItems?: number
}

const dotColors = {
  info: 'bg-blue-400',
  success: 'bg-green-400',
  warning: 'bg-yellow-400',
  error: 'bg-red-400',
}

const sourceColors: Record<string, string> = {
  agent: 'text-blue-700',
  system: 'text-surface-600',
  human: 'text-green-700',
}

function timeAgo(isoString: string): string {
  const seconds = Math.floor((Date.now() - new Date(isoString).getTime()) / 1000)
  if (seconds < 60) return 'just now'
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`
  return `${Math.floor(seconds / 86400)}d ago`
}

export default function Timeline({ items, maxItems = 20 }: Props) {
  const display = items.slice(0, maxItems)

  return (
    <div className="relative">
      {/* Vertical line */}
      <div className="absolute left-[7px] top-2 bottom-2 w-px bg-surface-200" />

      <div className="space-y-3">
        {display.map(item => (
          <div key={item.id} className="relative flex gap-3 pl-6">
            {/* Dot */}
            <div className={`absolute left-0 top-1.5 w-[15px] h-[15px] rounded-full border-2 border-white ${dotColors[item.variant ?? 'info']}`} />

            <div className="flex-1 min-w-0">
              <div className="flex items-center gap-2 text-xs">
                <span className="text-surface-500" title={new Date(item.timestamp).toLocaleString()}>
                  {(Date.now() - new Date(item.timestamp).getTime()) < 86400000
                    ? timeAgo(item.timestamp)
                    : formatTime(item.timestamp)}
                </span>
                <span className={sourceColors[item.source] ?? 'text-surface-600'}>
                  {item.source}
                </span>
              </div>
              <p className="text-sm text-surface-800 mt-0.5">{item.title}</p>
              {item.description && (
                <p className="text-xs text-surface-500 mt-0.5">{item.description}</p>
              )}
            </div>
          </div>
        ))}
      </div>
    </div>
  )
}

function formatTime(iso: string): string {
  const d = new Date(iso)
  return d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}
