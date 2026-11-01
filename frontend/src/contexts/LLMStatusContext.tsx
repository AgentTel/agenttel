import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from 'react'
import { api, type LlmMode } from '../api/client'
import type { AgentMode } from '@/ui/Chip'

export interface LLMStatus {
  llmDisabled: boolean
  reason: string
  disabledAt: string | null
  /** False until the config is read; a key isn't needed for an OpenAI-compatible server. */
  configured: boolean | null
  /** The server's own answer, from the status it keeps. */
  serverMode: LlmMode | null
}

export interface LLMStatusContextValue extends LLMStatus {
  /**
   * What the top bar's mode chip shows: "rules" without an LLM, "paused" while it's
   * paused after errors, nothing while it's on. System state is this chip, never a
   * toast (#206).
   */
  mode: AgentMode | null
  refresh: () => void
}

const LLMStatusContext = createContext<LLMStatusContextValue | null>(null)

export function LLMStatusProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<LLMStatus>({
    llmDisabled: false,
    reason: '',
    disabledAt: null,
    configured: null,
    serverMode: null,
  })

  const refresh = useCallback(() => {
    api.getLLMConfig()
      .then(data => {
        setStatus({
          llmDisabled: data.llm_disabled ?? false,
          reason: data.llm_disabled_reason ?? '',
          disabledAt: data.llm_disabled_at ?? null,
          configured: data.api_key_set || data.base_url_set,
          serverMode: data.status?.mode ?? null,
        })
      })
      .catch(() => {
        // Status unknown: show no chip rather than a wrong one
      })
  }, [])

  // Fetch initial state
  useEffect(() => {
    refresh()
  }, [refresh])

  // Listen for WebSocket killswitch events
  useEffect(() => {
    const handleWsMessage = (event: Event) => {
      const detail = (event as CustomEvent).detail
      if (!detail) return

      if (detail.type === 'llm_disabled') {
        setStatus(prev => ({
          ...prev,
          llmDisabled: true,
          reason: detail.data?.reason ?? 'Unknown error',
          disabledAt: detail.data?.disabled_at ?? new Date().toISOString(),
        }))
      } else if (detail.type === 'llm_enabled') {
        setStatus(prev => ({ ...prev, llmDisabled: false, reason: '', disabledAt: null, serverMode: prev.serverMode === 'paused' ? 'on' : prev.serverMode }))
      } else if (detail.type === 'ws_reconnected') {
        // Either event may have gone out while the socket was away
        refresh()
      }
    }

    window.addEventListener('agenttel:ws', handleWsMessage)
    return () => window.removeEventListener('agenttel:ws', handleWsMessage)
  }, [refresh])

  const value = useMemo<LLMStatusContextValue>(() => {
    // Without a key the agents run on rules, whatever the server says about errors: "paused"
    // is for an LLM that was working and stopped. The websocket says at once when it stops.
    const rules = status.serverMode ? status.serverMode === 'rules' : status.configured === false
    const paused = status.serverMode === 'paused' || status.llmDisabled
    const mode: AgentMode | null = rules ? 'rules' : paused ? 'paused' : null
    return { ...status, mode, refresh }
  }, [status, refresh])

  return (
    <LLMStatusContext.Provider value={value}>
      {children}
    </LLMStatusContext.Provider>
  )
}

export function useLLMStatus(): LLMStatusContextValue {
  const ctx = useContext(LLMStatusContext)
  if (!ctx) throw new Error('useLLMStatus must be used within LLMStatusProvider')
  return ctx
}
