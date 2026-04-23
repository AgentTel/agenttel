import { useEffect, useRef, useState, useCallback } from 'react'
import { useQueryClient } from '@tanstack/react-query'

export interface WsEvent {
  type: string
  agent_id?: string
  data: Record<string, unknown>
  timestamp: string
}

/**
 * Connects to /ws/events and invalidates relevant TanStack Query caches
 * when real-time events arrive.
 *
 * Appends JWT token as query parameter when available for tenant-scoped
 * WebSocket connections.
 */
export function useWebSocket() {
  const qc = useQueryClient()
  const wsRef = useRef<WebSocket | null>(null)
  const [connected, setConnected] = useState(false)
  const [lastEvent, setLastEvent] = useState<WsEvent | null>(null)
  const [events, setEvents] = useState<WsEvent[]>([])
  const reconnectTimer = useRef<ReturnType<typeof setTimeout>>()
  const reconnectAttempt = useRef(0)
  const maxReconnectDelay = 30000 // 30s max

  const connect = useCallback(() => {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    let wsUrl = `${protocol}//${window.location.host}/ws/events`

    // Append JWT token for authenticated WebSocket connections
    const token = localStorage.getItem('agenttel_token')
    if (token) {
      wsUrl += `?token=${encodeURIComponent(token)}`
    }

    try {
      const ws = new WebSocket(wsUrl)
      wsRef.current = ws

      ws.onopen = () => {
        setConnected(true)
        reconnectAttempt.current = 0
        console.log('[ws] connected')
      }

      ws.onmessage = (event) => {
        try {
          const parsed = JSON.parse(event.data) as WsEvent
          setLastEvent(parsed)
          setEvents(prev => [...prev.slice(-99), parsed])

          // Invalidate relevant query caches based on event type
          const eventType = parsed.type
          if (eventType.startsWith('agent')) {
            qc.invalidateQueries({ queryKey: ['agents'] })
          }
          if (eventType.startsWith('incident') || eventType === 'anomaly_detected') {
            qc.invalidateQueries({ queryKey: ['incidents'] })
          }
          if (eventType.startsWith('slo') || eventType === 'budget_alert') {
            qc.invalidateQueries({ queryKey: ['slos'] })
            qc.invalidateQueries({ queryKey: ['proposals'] })
          }
          if (eventType === 'budget_impact_detected' || eventType === 'target_recommendation' || eventType === 'slo_risk_warning' || eventType === 'slo_report_generated') {
            qc.invalidateQueries({ queryKey: ['agent-insights'] })
          }
          if (eventType.startsWith('service') || eventType === 'operation_discovered') {
            qc.invalidateQueries({ queryKey: ['services'] })
          }
          if (eventType.startsWith('approval')) {
            qc.invalidateQueries({ queryKey: ['approvals'] })
          }
          if (eventType.startsWith('audit') || eventType === 'action_executed') {
            qc.invalidateQueries({ queryKey: ['audit'] })
          }

          // LLM killswitch events — dispatch custom DOM event so
          // LLMStatusContext can react without a direct import cycle.
          if (eventType === 'llm_disabled' || eventType === 'llm_enabled') {
            window.dispatchEvent(new CustomEvent('agenttel:ws', { detail: parsed }))
            qc.invalidateQueries({ queryKey: ['settings', 'llm'] })
          }
        } catch {
          // ignore malformed messages
        }
      }

      ws.onclose = (event) => {
        setConnected(false)
        // Don't auto-reconnect on auth failure (code 4001)
        if (event.code === 4001) {
          console.warn('[ws] authentication failed, not reconnecting')
          return
        }
        const delay = Math.min(1000 * Math.pow(2, reconnectAttempt.current), maxReconnectDelay)
        reconnectAttempt.current += 1
        console.log(`[ws] disconnected, reconnecting in ${delay}ms...`)
        reconnectTimer.current = setTimeout(connect, delay)
      }

      ws.onerror = () => {
        ws.close()
      }
    } catch {
      // WebSocket not available (e.g. during tests or backend not running)
      const delay = Math.min(1000 * Math.pow(2, reconnectAttempt.current), maxReconnectDelay)
      reconnectAttempt.current += 1
      reconnectTimer.current = setTimeout(connect, delay)
    }
  }, [qc])

  useEffect(() => {
    connect()
    return () => {
      if (reconnectTimer.current) clearTimeout(reconnectTimer.current)
      wsRef.current?.close()
    }
  }, [connect])

  return { connected, lastEvent, events }
}
