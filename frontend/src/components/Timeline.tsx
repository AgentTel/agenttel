import { formatRelativeTime, formatTimestamp } from '../lib/format'

interface TimelineItem {
  id: string
  timestamp: string
  source: string
  title: string
  description?: string
  variant?: 'info' | 'success' | 'warning' | 'error'
}

export interface TimelineProps {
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

export function Timeline({ items, maxItems = 20 }: TimelineProps) {
  const display = items.slice(0, maxItems)

  return (
    <div className="relative">
      {/* Vertical line */}
      <div className="absolute left-[7px] top-2 bottom-2 w-px bg-surface-200" />

      <div className="space-y-3">
        {display.map(item => {
          const isRecent = (Date.now() - new Date(item.timestamp).getTime()) < 86400000
          return (
            <div key={item.id} className="relative flex gap-3 pl-6">
              {/* Dot */}
              <div className={`absolute left-0 top-1.5 w-[15px] h-[15px] rounded-full border-2 border-white ${dotColors[item.variant ?? 'info']}`} />

              <div className="flex-1 min-w-0">
                <div className="flex items-center gap-2 text-xs">
                  <span className="text-surface-500" title={formatTimestamp(item.timestamp)}>
                    {isRecent ? formatRelativeTime(item.timestamp) : formatTimestamp(item.timestamp)}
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
          )
        })}
      </div>
    </div>
  )
}
