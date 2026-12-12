import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, DollarSign, Settings } from 'lucide-react'
import { toast } from 'sonner'
import { api, type LlmBudget } from '@/api/client'
import { Card, CardHeader, CardTitle } from '@/components/Card'
import { Modal } from '@/components/Modal'
import { isHidden } from '@/lib/hidden-features'
import { Button } from '@/ui'

// The monthly budget: hidden, because the server stores nothing yet.

function formatCost(usd: number | undefined | null): string {
  const v = usd ?? 0
  if (v < 0.01) return `$${v.toFixed(4)}`
  if (v < 1) return `$${v.toFixed(3)}`
  return `$${v.toFixed(2)}`
}

export function useLlmBudget() {
  return useQuery({
    queryKey: ['llmBudget'],
    queryFn: () => api.getLlmBudget(),
    staleTime: 60000,
    // The budget stores nothing yet, so it's hidden and never fetched.
    enabled: !isHidden('llmBudget'),
  })
}

function useSetLlmBudget() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (budget: LlmBudget) => api.setLlmBudget(budget),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['llmBudget'] })
    },
  })
}

export function CostAlertBanner({ currentSpend, budget }: { currentSpend: number; budget: LlmBudget }) {
  const pct = budget.monthly_budget_usd > 0
    ? (currentSpend / budget.monthly_budget_usd) * 100
    : 0
  const [dismissed, setDismissed] = useState(false)

  if (dismissed || pct < budget.alert_threshold_pct) return null

  const isUrgent = pct >= 95
  const daysInMonth = 30
  const today = new Date().getDate()
  const dailyRate = today > 0 ? currentSpend / today : 0
  const daysRemaining = budget.monthly_budget_usd > 0 && dailyRate > 0
    ? Math.max(0, Math.round((budget.monthly_budget_usd - currentSpend) / dailyRate))
    : null

  return (
    <div className={`rounded-lg border p-4 ${isUrgent
      ? 'bg-bad-soft border-line'
      : 'bg-warn-soft border-line'
    }`}>
      <div className="flex items-start gap-3">
        <AlertTriangle className={`w-5 h-5 mt-0.5 shrink-0 ${isUrgent ? 'text-text-2' : 'text-text-2'}`} />
        <div className="flex-1 min-w-0">
          <h4 className={`text-sm font-semibold ${isUrgent ? 'text-text' : 'text-text'}`}>
            Cost Alert
          </h4>
          <p className={`text-xs mt-1 ${isUrgent ? 'text-text' : 'text-text'}`}>
            Monthly spend is {formatCost(currentSpend)} &mdash; {pct.toFixed(0)}% of your {formatCost(budget.monthly_budget_usd)} budget.
            {daysRemaining !== null && daysRemaining < (daysInMonth - today) && (
              <> At current rate, you will exceed budget in {daysRemaining} day{daysRemaining !== 1 ? 's' : ''}.</>
            )}
          </p>
        </div>
        <button
          onClick={() => setDismissed(true)}
          className={`text-xs px-2 py-1 rounded ${isUrgent ? 'text-text-2 hover:bg-surface-2' : 'text-text-2 hover:bg-surface-2'} transition-colors`}
        >
          Dismiss
        </button>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Budget Configuration Card
// ---------------------------------------------------------------------------

/** The budget's fields, with the ring the app's other fields draw on keyboard focus: 2 px of accent on the field's edge. */
const FIELD =
  'w-full py-2 text-sm border border-surface-300 rounded-md bg-[var(--color-card-bg,#ffffff)] text-[var(--color-text-primary)] ' +
  'focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent'

export function BudgetConfigCard({ budget, currentSpend }: { budget: LlmBudget; currentSpend: number }) {
  const setBudget = useSetLlmBudget()
  const [showEdit, setShowEdit] = useState(false)
  const [editBudget, setEditBudget] = useState(budget.monthly_budget_usd)
  const [editThreshold, setEditThreshold] = useState(budget.alert_threshold_pct)

  const pct = budget.monthly_budget_usd > 0
    ? (currentSpend / budget.monthly_budget_usd) * 100
    : 0

  const barColor = pct >= 95 ? 'bg-bad-soft0' : pct >= 80 ? 'bg-warn-soft0' : 'bg-ok'

  const handleSave = async () => {
    try {
      await setBudget.mutateAsync({
        monthly_budget_usd: editBudget,
        alert_threshold_pct: editThreshold,
      })
      setShowEdit(false)
      toast.success('Budget settings saved')
    } catch (err) {
      toast.error(`Failed to save budget: ${err instanceof Error ? err.message : 'unknown'}`)
    }
  }

  return (
    <Card>
      <CardHeader>
        <div className="flex items-center gap-2">
          <DollarSign className="w-4 h-4 text-surface-500" />
          <CardTitle>Monthly Budget</CardTitle>
        </div>
        <Button
          write="admin"
          variant="ghost"
          size="sm"
          aria-label="Configure budget"
          onClick={() => {
            setEditBudget(budget.monthly_budget_usd)
            setEditThreshold(budget.alert_threshold_pct)
            setShowEdit(true)
          }}
        >
          <Settings className="w-4 h-4" />
        </Button>
      </CardHeader>

      <div className="space-y-3">
        <div className="flex items-baseline justify-between">
          <span className="text-sm text-surface-600">Current month</span>
          <span className="text-sm font-mono">
            <span className="font-semibold text-[var(--color-text-primary)]">{formatCost(currentSpend)}</span>
            <span className="text-surface-400"> / {formatCost(budget.monthly_budget_usd)}</span>
          </span>
        </div>

        {/* Progress bar */}
        <div className="h-3 bg-surface-100 rounded-full overflow-hidden">
          <div
            className={`h-full rounded-full transition-all duration-500 ${barColor}`}
            style={{ width: `${Math.min(pct, 100)}%` }}
          />
        </div>

        <div className="flex items-center justify-between text-xs text-surface-500">
          <span>{pct.toFixed(1)}% used</span>
          <span>Alert at {budget.alert_threshold_pct}%</span>
        </div>
      </div>

      {/* Edit Budget Modal */}
      <Modal
        open={showEdit}
        onClose={() => setShowEdit(false)}
        title="Configure Budget"
        description="Set monthly spending limit and alert threshold for LLM usage."
        width="sm"
      >
        <div className="space-y-4">
          <div>
            <label className="block text-xs font-medium text-surface-600 mb-1">
              Monthly Budget (USD)
            </label>
            <div className="relative">
              <span className="absolute left-3 top-1/2 -translate-y-1/2 text-surface-400">$</span>
              <input
                type="number"
                min={0}
                step={10}
                value={editBudget}
                onChange={e => setEditBudget(Number(e.target.value))}
                className={`${FIELD} pl-7 pr-3`}
              />
            </div>
          </div>
          <div>
            <label className="block text-xs font-medium text-surface-600 mb-1">
              Alert Threshold (%)
            </label>
            <div className="relative">
              <input
                type="number"
                min={50}
                max={100}
                value={editThreshold}
                onChange={e => setEditThreshold(Number(e.target.value))}
                className={`${FIELD} pr-8 pl-3`}
              />
              <span className="absolute right-3 top-1/2 -translate-y-1/2 text-surface-400">%</span>
            </div>
            <p className="text-[10px] text-surface-400 mt-1">
              Alert when monthly spend exceeds this percentage of budget
            </p>
          </div>
          <div className="flex justify-end gap-2 pt-2">
            <button
              onClick={() => setShowEdit(false)}
              className="px-3 py-2 text-sm rounded-lg border border-surface-300 text-surface-700 hover:bg-surface-50 transition-colors"
            >
              Cancel
            </button>
            <button
              onClick={handleSave}
              disabled={setBudget.isPending}
              className="px-3 py-2 text-sm font-medium rounded-lg bg-primary-600 text-white hover:bg-primary-700 disabled:opacity-50 transition-colors"
            >
              {setBudget.isPending ? 'Saving...' : 'Save Budget'}
            </button>
          </div>
        </div>
      </Modal>
    </Card>
  )
}
