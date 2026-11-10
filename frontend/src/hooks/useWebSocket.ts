import { useEffect, useRef, useState, useCallback } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { extensions } from '@extensions'
import { sendToSignIn } from '../api/client'
import { readingFurtherBack } from './useAudit'

const TOKEN_KEY = 'agenttel_token'

/**
 * The keys events invalidate, core's and the registry's (`extensions.liveQueries`): what a
 * socket that was away may have missed. Only the ones on screen refetch.
 */
const CORE_LIVE_QUERIES = [
  ['agents'],
  ['slos'],
  ['proposals'],
  ['agent-insights'],
  ['services'],
  ['approvals'],
  ['audit'],
  ['notifications', 'inbox'],
]

function liveQueries(): readonly (readonly unknown[])[] {
  const keys = [...CORE_LIVE_QUERIES, ...extensions.liveQueries.map(q => q.queryKey)]
  return keys.filter((key, i) => keys.findIndex(k => JSON.stringify(k) === JSON.stringify(key)) === i)
}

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
 *
 *   closed with 4001, a new token here ──▶ reconnect with it (signed in again in another tab)
 *   closed with 4001, no new token ──────▶ sign in, as a REST 401 does
 *   closed any other way ────────────────▶ reconnect with backoff, with the token as it is then
 *   a new token, whatever the socket's doing ▶ reconnect now (storage event, or focus if that was missed)
 *   open after any close ────────────────▶ refetch what's on screen: nothing replays what it missed
 *
 * A handshake refused for a dead token reaches the browser as 1006, not 4001: that
 * client retries with backoff until a REST call gets a 401.
 */
export function useWebSocket() {
  const qc = useQueryClient()
  const wsRef = useRef<WebSocket | null>(null)
  const socketToken = useRef<string | null>(null)
  const missedEvents = useRef(false)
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
    const token = localStorage.getItem(TOKEN_KEY)
    socketToken.current = token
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
        if (missedEvents.current) {
          missedEvents.current = false
          for (const queryKey of liveQueries()) qc.invalidateQueries({ queryKey })
          window.dispatchEvent(new CustomEvent('agenttel:ws', { detail: { type: 'ws_reconnected' } }))
        }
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
            // Not an audit list read past its first page, or loading its next one: see readingFurtherBack
            qc.invalidateQueries({ queryKey: ['audit'], predicate: query => !readingFurtherBack(query) })
          }

          for (const live of extensions.liveQueries) {
            if (live.refreshOn(eventType)) qc.invalidateQueries({ queryKey: live.queryKey })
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
        // Replaced, or the page has gone: nothing to do for this one
        if (wsRef.current !== ws) return
        setConnected(false)
        missedEvents.current = true
        if (event.code === 4001) {
          const current = localStorage.getItem(TOKEN_KEY)
          if (current && current !== token) {
            reconnectAttempt.current = 0
            connect()
          } else if (token) {
            console.warn('[ws] authentication failed, signing in again')
            sendToSignIn()
          }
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
      const ws = wsRef.current
      wsRef.current = null
      ws?.close()
    }
  }, [connect])

  useEffect(() => {
    const reconnectOnNewToken = () => {
      const current = localStorage.getItem(TOKEN_KEY)
      if (!current || current === socketToken.current) return
      if (reconnectTimer.current) clearTimeout(reconnectTimer.current)
      const ws = wsRef.current
      wsRef.current = null
      ws?.close()
      setConnected(false)
      missedEvents.current = true
      reconnectAttempt.current = 0
      connect()
    }
    window.addEventListener('storage', reconnectOnNewToken)
    window.addEventListener('focus', reconnectOnNewToken)
    return () => {
      window.removeEventListener('storage', reconnectOnNewToken)
      window.removeEventListener('focus', reconnectOnNewToken)
    }
  }, [connect])

  return { connected, lastEvent, events }
}
