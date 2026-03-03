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
  agent: 'text-blue-400',
  system: 'text-gray-400',
  human: 'text-green-400',
}

export default function Timeline({ items, maxItems = 20 }: Props) {
  const display = items.slice(0, maxItems)

  return (
    <div className="relative">
      {/* Vertical line */}
      <div className="absolute left-[7px] top-2 bottom-2 w-px bg-white/[0.06]" />

      <div className="space-y-3">
        {display.map(item => (
          <div key={item.id} className="relative flex gap-3 pl-6">
            {/* Dot */}
            <div className={`absolute left-0 top-1.5 w-[15px] h-[15px] rounded-full border-2 border-surface-800 ${dotColors[item.variant ?? 'info']}`} />

            <div className="flex-1 min-w-0">
              <div className="flex items-center gap-2 text-xs">
                <span className="text-gray-500">
                  {formatTime(item.timestamp)}
                </span>
                <span className={sourceColors[item.source] ?? 'text-gray-400'}>
                  {item.source}
                </span>
              </div>
              <p className="text-sm text-gray-200 mt-0.5">{item.title}</p>
              {item.description && (
                <p className="text-xs text-gray-500 mt-0.5">{item.description}</p>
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
