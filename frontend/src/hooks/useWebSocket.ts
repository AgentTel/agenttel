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
 */
export function useWebSocket() {
  const qc = useQueryClient()
  const wsRef = useRef<WebSocket | null>(null)
  const [connected, setConnected] = useState(false)
  const [lastEvent, setLastEvent] = useState<WsEvent | null>(null)
  const [events, setEvents] = useState<WsEvent[]>([])
  const reconnectTimer = useRef<ReturnType<typeof setTimeout>>()

  const connect = useCallback(() => {
    const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    const wsUrl = `${protocol}//${window.location.host}/ws/events`

    try {
      const ws = new WebSocket(wsUrl)
      wsRef.current = ws

      ws.onopen = () => {
        setConnected(true)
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
          if (eventType.startsWith('service') || eventType === 'operation_discovered') {
            qc.invalidateQueries({ queryKey: ['services'] })
          }
          if (eventType.startsWith('approval')) {
            qc.invalidateQueries({ queryKey: ['approvals'] })
          }
          if (eventType.startsWith('audit') || eventType === 'action_executed') {
            qc.invalidateQueries({ queryKey: ['audit'] })
          }
        } catch {
          // ignore malformed messages
        }
      }

      ws.onclose = () => {
        setConnected(false)
        console.log('[ws] disconnected, reconnecting in 3s...')
        reconnectTimer.current = setTimeout(connect, 3000)
      }

      ws.onerror = () => {
        ws.close()
      }
    } catch {
      // WebSocket not available (e.g. during tests or backend not running)
      reconnectTimer.current = setTimeout(connect, 5000)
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
