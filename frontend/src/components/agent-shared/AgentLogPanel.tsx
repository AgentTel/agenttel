import { useState, useRef, useEffect, useCallback } from 'react'
import { ChevronDown, Pause, Play } from 'lucide-react'
import { motion } from 'motion/react'
import { useAgentLogs } from '../../hooks/useAgentLogs'
import { usePrefersReducedMotion } from '../../hooks/usePrefersReducedMotion'
import type { LogEntry } from '../../api/client'

export interface AgentLogPanelProps {
  agentId: string
  className?: string
  defaultCollapsed?: boolean
  maxHeight?: string
}

const LEVEL_COLORS: Record<string, string> = {
  info: 'text-blue-400',
  warn: 'text-amber-400',
  error: 'text-red-400',
  debug: 'text-[var(--color-text-tertiary)]',
}

function getInitialCollapsed(): boolean {
  try {
    return localStorage.getItem('agenttel_log_collapsed') !== 'false'
  } catch {
    return true
  }
}

export function AgentLogPanel({ agentId, className = '', defaultCollapsed, maxHeight }: AgentLogPanelProps) {
  const prefersReduced = usePrefersReducedMotion()
  const [isCollapsed, setIsCollapsed] = useState(() => {
    if (defaultCollapsed !== undefined) return defaultCollapsed
    return getInitialCollapsed()
  })
  const [isPaused, setIsPaused] = useState(false)
  const [levelFilter, setLevelFilter] = useState<string>('all')
  const [logBuffer, setLogBuffer] = useState<LogEntry[]>([])
  const [isAtBottom, setIsAtBottom] = useState(true)
  const scrollRef = useRef<HTMLDivElement>(null)

  const since = logBuffer.length > 0 ? logBuffer[logBuffer.length - 1]!.timestamp : undefined
  const { data } = useAgentLogs(agentId, since, isPaused || isCollapsed)

  // Append new entries to buffer
  useEffect(() => {
    if (data?.entries && data.entries.length > 0) {
      setLogBuffer((prev) => {
        const combined = [...prev, ...data.entries]
        return combined.slice(-500)
      })
    }
  }, [data?.entries])

  // Auto-scroll to bottom on new entries
  useEffect(() => {
    if (isAtBottom && scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight
    }
  }, [logBuffer.length, isAtBottom])

  const handleScroll = useCallback(() => {
    if (!scrollRef.current) return
    const { scrollTop, scrollHeight, clientHeight } = scrollRef.current
    setIsAtBottom(scrollHeight - scrollTop - clientHeight < 20)
  }, [])

  function jumpToBottom() {
    if (scrollRef.current) {
      scrollRef.current.scrollTop = scrollRef.current.scrollHeight
      setIsAtBottom(true)
    }
  }

  function toggleCollapse() {
    const next = !isCollapsed
    setIsCollapsed(next)
    try {
      localStorage.setItem('agenttel_log_collapsed', String(next))
    } catch { /* ignore */ }
  }

  const filteredEntries = levelFilter === 'all'
    ? logBuffer
    : logBuffer.filter((e) => e.level === levelFilter)

  const lastMessage = logBuffer.length > 0 ? logBuffer[logBuffer.length - 1]!.message : 'No entries'

  return (
    <div className={`bg-[var(--color-card-bg)] rounded-xl border border-[var(--color-card-border)] ${className}`}>
      {/* Header */}
      <div className="flex items-center justify-between px-4 py-2 border-b border-[var(--color-card-border)]">
        <button
          onClick={toggleCollapse}
          aria-expanded={!isCollapsed}
          aria-controls="agent-log-content"
          className="flex items-center gap-2 hover:text-[var(--color-text-primary)] transition-colors"
        >
          <ChevronDown
            className={`w-4 h-4 text-[var(--color-text-tertiary)] transition-transform ${isCollapsed ? '-rotate-90' : ''}`}
          />
          <span className="text-sm font-medium text-[var(--color-text-primary)]">
            {isCollapsed ? `Agent Log - Last: ${lastMessage.slice(0, 60)}` : 'Agent Log'}
          </span>
        </button>

        {!isCollapsed && (
          <div className="flex items-center gap-2">
            <select
              value={levelFilter}
              onChange={(e) => setLevelFilter(e.target.value)}
              className="text-xs rounded border border-[var(--color-card-border)] bg-[var(--color-card-bg)] text-[var(--color-text-secondary)] px-2 py-1"
              aria-label="Filter log level"
            >
              <option value="all">All</option>
              <option value="info">Info</option>
              <option value="warn">Warn</option>
              <option value="error">Error</option>
            </select>
            <button
              onClick={() => setIsPaused(!isPaused)}
              aria-label={isPaused ? 'Resume log streaming' : 'Pause log streaming'}
              className="p-1 rounded hover:bg-[var(--color-bg-tertiary)] transition-colors"
            >
              {isPaused ? (
                <Play className="w-3.5 h-3.5 text-[var(--color-text-secondary)]" />
              ) : (
                <Pause className="w-3.5 h-3.5 text-[var(--color-text-secondary)]" />
              )}
            </button>
          </div>
        )}
      </div>

      {/* Content */}
      <motion.div
        id="agent-log-content"
        initial={false}
        animate={{
          height: isCollapsed ? 0 : (maxHeight ?? 256),
          opacity: isCollapsed ? 0 : 1,
        }}
        transition={prefersReduced ? { duration: 0 } : { duration: 0.2, ease: 'easeInOut' }}
        style={{ overflow: 'hidden' }}
      >
        <div
          ref={scrollRef}
          onScroll={handleScroll}
          role="log"
          aria-label="Agent activity log"
          aria-live={isPaused ? 'off' : 'polite'}
          className="bg-[var(--color-code-bg)] text-[var(--color-code-text)] font-mono text-xs leading-5 p-4 overflow-y-auto"
          style={{ height: maxHeight ?? '16rem' }}
        >
          {filteredEntries.length === 0 && (
            <p className="text-[var(--color-text-tertiary)]">No log entries yet.</p>
          )}
          {filteredEntries.map((entry, i) => (
            <div key={`${entry.timestamp}-${i}`} className="flex gap-2 py-0.5">
              <span className="text-[var(--color-text-tertiary)] shrink-0 tabular-nums">
                {entry.timestamp.split('T')[1]?.split('.')[0] ?? entry.timestamp}
              </span>
              <span className={`shrink-0 font-semibold ${LEVEL_COLORS[entry.level] ?? 'text-[var(--color-text-tertiary)]'}`}>
                [{entry.level}]
              </span>
              {entry.action_type && (
                <span className="shrink-0 text-cyan-400">[{entry.action_type}]</span>
              )}
              <span className="text-[var(--color-code-text)] break-words min-w-0">
                {entry.message}
              </span>
              {entry.duration_ms != null && (
                <span className="shrink-0 text-[var(--color-text-tertiary)]">
                  {entry.duration_ms.toFixed(0)}ms
                </span>
              )}
            </div>
          ))}
        </div>

        {!isAtBottom && (
          <button
            onClick={jumpToBottom}
            className="absolute bottom-2 right-4 px-2 py-1 text-xs rounded bg-primary-600 text-white hover:bg-primary-700 transition-colors"
          >
            Jump to bottom
          </button>
        )}
      </motion.div>
    </div>
  )
}
