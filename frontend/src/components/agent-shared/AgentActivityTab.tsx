import { AgentLogPanel } from './AgentLogPanel'

interface AgentActivityTabProps {
  agentId: string
  children?: React.ReactNode
}

export function AgentActivityTab({ agentId, children }: AgentActivityTabProps) {
  return (
    <div className="space-y-6">
      {/* Agent-specific activity content (audit table, action history) */}
      {children}

      {/* Real-time log stream — always present */}
      <AgentLogPanel
        agentId={agentId}
        defaultCollapsed={false}
        maxHeight="calc(100vh - 400px)"
      />
    </div>
  )
}
