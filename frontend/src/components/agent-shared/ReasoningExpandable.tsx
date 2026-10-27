import { useState } from 'react'
import { motion } from 'motion/react'
import { useAgentReasoning } from '../../hooks/useAgentReasoning'
import { usePrefersReducedMotion } from '../../hooks/usePrefersReducedMotion'

interface ReasoningExpandableProps {
  agentId: string
  actionId: string
}

export function ReasoningExpandable({ agentId, actionId }: ReasoningExpandableProps) {
  const [isOpen, setIsOpen] = useState(false)
  const prefersReduced = usePrefersReducedMotion()
  const { data, isLoading } = useAgentReasoning(agentId, actionId, isOpen)

  return (
    <div>
      <button
        onClick={() => setIsOpen(!isOpen)}
        className="text-xs text-primary-600 hover:text-primary-800 transition-colors"
      >
        {isOpen ? "Hide agent's reasoning" : "See agent's reasoning"}
      </button>

      {isOpen && (
        <motion.div
          initial={prefersReduced ? false : { height: 0, opacity: 0 }}
          animate={{ height: 'auto', opacity: 1 }}
          exit={{ height: 0, opacity: 0 }}
          transition={prefersReduced ? { duration: 0 } : { duration: 0.2 }}
        >
          {isLoading ? (
            <div className="py-2" aria-busy="true">Loading reasoning...</div>
          ) : data ? (
            <div className="mt-2 p-3 bg-[var(--color-bg-tertiary)] rounded-lg text-xs space-y-2">
              <div>
                <span className="font-medium text-[var(--color-text-secondary)]">Observed: </span>
                <span className="text-[var(--color-text-primary)]">{data.observations_summary}</span>
              </div>
              <div>
                <span className="font-medium text-[var(--color-text-secondary)]">Analyzed: </span>
                <span className="text-[var(--color-text-primary)]">{data.analysis_summary}</span>
              </div>
              <div>
                <span className="font-medium text-[var(--color-text-secondary)]">Rationale: </span>
                <span className="text-[var(--color-text-primary)]">{data.decision_rationale}</span>
              </div>
              <div className="text-[var(--color-text-tertiary)] pt-1 border-t border-[var(--color-card-border)]">
                {data.llm_model} | {data.prompt_tokens + data.response_tokens} tokens | {data.latency_ms.toFixed(0)}ms
              </div>
            </div>
          ) : (
            <div className="mt-2 text-xs text-[var(--color-text-tertiary)]">
              No reasoning recorded for this action.
            </div>
          )}
        </motion.div>
      )}
    </div>
  )
}
