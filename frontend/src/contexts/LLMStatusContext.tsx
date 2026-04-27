import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from 'react'
import { toast } from 'sonner'
import { api } from '../api/client'

export interface LLMStatus {
  llmDisabled: boolean
  reason: string
  disabledAt: string | null
}

export interface LLMStatusContextValue extends LLMStatus {
  refresh: () => void
}

const LLMStatusContext = createContext<LLMStatusContextValue | null>(null)

export function LLMStatusProvider({ children }: { children: ReactNode }) {
  const [status, setStatus] = useState<LLMStatus>({
    llmDisabled: false,
    reason: '',
    disabledAt: null,
  })

  // Track previous state so we only toast on transitions, not initial load
  const prevDisabled = useRef<boolean | null>(null)

  const refresh = useCallback(() => {
    api.getLLMConfig()
      .then(data => {
        setStatus({
          llmDisabled: data.llm_disabled ?? false,
          reason: data.llm_disabled_reason ?? '',
          disabledAt: data.llm_disabled_at ?? null,
        })
      })
      .catch(() => {
        // Silently ignore — killswitch status unknown
      })
  }, [])

  // Fetch initial state
  useEffect(() => {
    refresh()
  }, [refresh])

  // Toast on state transitions (not initial load)
  useEffect(() => {
    if (prevDisabled.current === null) {
      // First render — just record state, don't toast
      prevDisabled.current = status.llmDisabled
      return
    }

    if (status.llmDisabled && !prevDisabled.current) {
      // Transitioned to disabled
      toast.warning('LLM disabled — agents using heuristic fallback', {
        description: 'Configure a valid API key in Settings to re-enable.',
        duration: 8000,
        action: {
          label: 'Settings',
          onClick: () => { window.location.href = '/settings' },
        },
      })
    } else if (!status.llmDisabled && prevDisabled.current) {
      // Transitioned to enabled
      toast.success('LLM re-enabled', {
        description: 'Agents will now use AI-powered analysis.',
        duration: 4000,
      })
    }

    prevDisabled.current = status.llmDisabled
  }, [status.llmDisabled])

  // Listen for WebSocket killswitch events
  useEffect(() => {
    const handleWsMessage = (event: Event) => {
      const detail = (event as CustomEvent).detail
      if (!detail) return

      if (detail.type === 'llm_disabled') {
        setStatus({
          llmDisabled: true,
          reason: detail.data?.reason ?? 'Unknown error',
          disabledAt: detail.data?.disabled_at ?? new Date().toISOString(),
        })
      } else if (detail.type === 'llm_enabled') {
        setStatus({
          llmDisabled: false,
          reason: '',
          disabledAt: null,
        })
      }
    }

    window.addEventListener('agenttel:ws', handleWsMessage)
    return () => window.removeEventListener('agenttel:ws', handleWsMessage)
  }, [])

  const value = useMemo<LLMStatusContextValue>(
    () => ({ ...status, refresh }),
    [status, refresh],
  )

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
