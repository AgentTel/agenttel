import { useState, useMemo } from 'react'
import { ChevronDown, Loader2, Settings } from 'lucide-react'
import { motion } from 'motion/react'
import * as Switch from '@radix-ui/react-switch'
import { usePrefersReducedMotion } from '../../hooks/usePrefersReducedMotion'
import { isHidden } from '../../lib/hidden-features'
import type { AgentPolicy } from '../../api/client'
import { Button } from '@/ui/Button'

export interface AgentConfigValues {
  policy: AgentPolicy
  loopIntervalSeconds: number
  enabled: boolean
  sensitivity: 'low' | 'medium' | 'high'
}

export interface AgentConfigCardProps {
  agentId: string
  config: AgentConfigValues
  onSave: (values: AgentConfigValues) => void
  isSaving: boolean
  className?: string
  defaultCollapsed?: boolean
}

const SENSITIVITY_LABELS = ['Low', 'Medium', 'High'] as const
const SENSITIVITY_VALUES = ['low', 'medium', 'high'] as const

function getInitialCollapsed(): boolean {
  try {
    return localStorage.getItem('agenttel_config_collapsed') === 'true'
  } catch {
    return false
  }
}

export function AgentConfigCard({ agentId, config, onSave, isSaving, className = '', defaultCollapsed }: AgentConfigCardProps) {
  const prefersReduced = usePrefersReducedMotion()
  const [collapsed, setCollapsed] = useState(() => {
    if (defaultCollapsed !== undefined) return defaultCollapsed
    return getInitialCollapsed()
  })
  const [policy, setPolicy] = useState(config.policy)
  const [interval, setInterval] = useState(config.loopIntervalSeconds)
  const [enabled, setEnabled] = useState(config.enabled)
  const [sensitivity, setSensitivity] = useState<number>(
    Math.max(0, SENSITIVITY_VALUES.indexOf(config.sensitivity))
  )

  const isDirty = useMemo(
    () =>
      policy !== config.policy ||
      interval !== config.loopIntervalSeconds ||
      enabled !== config.enabled ||
      (SENSITIVITY_VALUES[sensitivity] ?? 'medium') !== config.sensitivity,
    [policy, interval, enabled, sensitivity, config]
  )

  function toggleCollapse() {
    const next = !collapsed
    setCollapsed(next)
    try {
      localStorage.setItem('agenttel_config_collapsed', String(next))
    } catch { /* ignore */ }
  }

  function handleSave() {
    onSave({
      policy,
      loopIntervalSeconds: interval,
      enabled,
      sensitivity: SENSITIVITY_VALUES[sensitivity] ?? 'medium',
    })
  }

  return (
    <div className={`bg-[var(--color-card-bg)] rounded-xl border border-[var(--color-card-border)] ${className}`}>
      {/* Header */}
      <button
        onClick={toggleCollapse}
        aria-expanded={!collapsed}
        aria-controls="agent-config-content"
        className="w-full flex items-center justify-between p-4 hover:bg-[var(--color-bg-tertiary)] transition-colors rounded-t-xl"
      >
        <div className="flex items-center gap-2">
          <Settings className="w-4 h-4 text-[var(--color-text-tertiary)]" />
          <span className="font-medium text-[var(--color-text-primary)]">Agent Configuration</span>
        </div>
        <ChevronDown
          className={`w-4 h-4 text-[var(--color-text-tertiary)] transition-transform ${collapsed ? '-rotate-90' : ''}`}
        />
      </button>

      {/* Content */}
      <motion.div
        id="agent-config-content"
        initial={false}
        animate={{
          height: collapsed ? 0 : 'auto',
          opacity: collapsed ? 0 : 1,
        }}
        transition={prefersReduced ? { duration: 0 } : { duration: 0.2, ease: 'easeInOut' }}
        style={{ overflow: 'hidden' }}
      >
        <fieldset className="px-4 pb-4 space-y-4">
          <legend className="sr-only">Agent Configuration</legend>

          {/* Policy */}
          <div>
            <label htmlFor={`policy-${agentId}`} className="block text-xs font-medium text-[var(--color-text-secondary)] uppercase tracking-wide mb-1">
              Policy
            </label>
            <select
              id={`policy-${agentId}`}
              value={policy}
              onChange={(e) => setPolicy(e.target.value as AgentConfigValues['policy'])}
              className="w-full rounded-md border border-[var(--color-card-border)] bg-[var(--color-card-bg)] text-[var(--color-text-primary)] px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
            >
              <option value="auto-approve">Auto-approve</option>
              <option value="require-approval">Require approval</option>
              <option value="record-only">Off: record only</option>
              <option value="disabled">Off: not running</option>
            </select>
          </div>

          {/* Loop Interval */}
          <div>
            <label htmlFor={`interval-${agentId}`} className="block text-xs font-medium text-[var(--color-text-secondary)] uppercase tracking-wide mb-1">
              Loop Interval (seconds)
            </label>
            <input
              id={`interval-${agentId}`}
              type="number"
              min={10}
              max={3600}
              step={10}
              value={interval}
              onChange={(e) => setInterval(Number(e.target.value))}
              className="w-20 rounded-md border border-[var(--color-card-border)] bg-[var(--color-card-bg)] text-[var(--color-text-primary)] px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-primary-500"
            />
          </div>

          {/* Enabled toggle */}
          <div className="flex items-center justify-between">
            <label htmlFor={`enabled-${agentId}`} className="text-xs font-medium text-[var(--color-text-secondary)] uppercase tracking-wide">
              Enabled
            </label>
            <Switch.Root
              id={`enabled-${agentId}`}
              checked={enabled}
              onCheckedChange={setEnabled}
              className="w-11 h-6 rounded-full relative bg-[var(--color-bg-tertiary)] data-[state=checked]:bg-primary-500 transition-colors focus:outline-none focus:ring-2 focus:ring-primary-500 focus:ring-offset-2"
            >
              <Switch.Thumb className="block w-4 h-4 rounded-full bg-white transition-transform translate-x-1 data-[state=checked]:translate-x-6" />
            </Switch.Root>
          </div>

          {/* Sensitivity slider */}
          {!isHidden('agentSensitivity') && (
            <div>
              <label htmlFor={`sensitivity-${agentId}`} className="block text-xs font-medium text-[var(--color-text-secondary)] uppercase tracking-wide mb-1">
                Sensitivity
              </label>
              <input
                id={`sensitivity-${agentId}`}
                type="range"
                min={0}
                max={2}
                step={1}
                value={sensitivity}
                onChange={(e) => setSensitivity(Number(e.target.value))}
                aria-label="Sensitivity"
                aria-valuetext={SENSITIVITY_LABELS[sensitivity]}
                className="w-full"
              />
              <div className="flex justify-between text-xs text-[var(--color-text-tertiary)] mt-1">
                {SENSITIVITY_LABELS.map((label) => (
                  <span key={label}>{label}</span>
                ))}
              </div>
            </div>
          )}

          {/* Save button */}
          {isDirty && (
            <Button bare write="admin"
              type="button"
              onClick={handleSave}
              aria-disabled={!isDirty}
              disabled={isSaving}
              className="w-full flex items-center justify-center gap-2 rounded-md bg-primary-600 px-4 py-2 text-sm font-medium text-white hover:bg-primary-700 disabled:opacity-50 disabled:cursor-not-allowed transition-colors"
            >
              {isSaving && <Loader2 className="w-4 h-4 animate-spin" />}
              {isSaving ? 'Saving...' : 'Save Changes'}
            </Button>
          )}
        </fieldset>
      </motion.div>
    </div>
  )
}
