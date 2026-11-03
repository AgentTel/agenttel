import { AgentConfigCard } from './AgentConfigCard'
import type { AgentConfigValues } from './AgentConfigCard'
import { isHidden } from '../../lib/hidden-features'

interface AgentSettingsTabProps {
  agentId: string
  config: AgentConfigValues
  onSave: (values: AgentConfigValues) => void
  isSaving: boolean
  children?: React.ReactNode
}

export function AgentSettingsTab({ agentId, config, onSave, isSaving, children }: AgentSettingsTabProps) {
  return (
    <div className="space-y-6">
      {/* Core agent config — always present */}
      <AgentConfigCard
        agentId={agentId}
        config={config}
        onSave={onSave}
        isSaving={isSaving}
        defaultCollapsed={false}
      />

      {/* Agent-specific settings sections (integrations, access, etc.) */}
      {children}

      {/* Future: Integration settings, access controls, notification preferences */}
      {!isHidden('agentSensitivity') && (
        <div className="rounded-lg border border-dashed border-[var(--color-card-border)] p-6 text-center">
          <p className="text-sm text-[var(--color-text-tertiary)]">
            More settings coming soon — integrations, access controls, notifications
          </p>
        </div>
      )}
    </div>
  )
}
