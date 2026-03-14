import { useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { useSlos, useSloProposals, useSloBudget, useServices } from '../hooks'
import { PageHeader, StatusBadge, EmptyState, Spinner, BudgetBar, Sparkline, SmallSpinner, burnRateColor } from '../components'
import { useToast } from '../components/Toast'
import { api } from '../api/client'

export default function Slos() {
  const slos = useSlos({ refetchInterval: 30000 })
  const proposals = useSloProposals({ refetchInterval: 30000 })
  const [showCreateForm, setShowCreateForm] = useState(false)
  const [sloPage, setSloPage] = useState(0)
  const SLOS_PER_PAGE = 12

  if (slos.isLoading) return <Spinner label="Loading SLOs..." />

  if (slos.isError) return (
    <div className="p-8 text-center">
      <p className="text-red-600 font-medium">Failed to load SLOs</p>
      <p className="text-sm text-surface-500 mt-1">
        {slos.error instanceof Error ? slos.error.message : 'Unknown error'}
      </p>
      <button
        onClick={() => slos.refetch()}
        className="mt-3 px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500"
      >
        Retry
      </button>
    </div>
  )

  return (
    <div className="space-y-6">
      <PageHeader
        title="SLO Dashboard"
        subtitle="Service Level Objectives managed by agents"
      />

      {/* Create SLO button */}
      <div className="flex justify-end">
        <button
          onClick={() => setShowCreateForm(!showCreateForm)}
          className="px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500 transition-colors"
        >
          {showCreateForm ? 'Cancel' : 'Create SLO'}
        </button>
      </div>

      {/* Create SLO Form */}
      {showCreateForm && (
        <CreateSloForm onClose={() => setShowCreateForm(false)} />
      )}

      {/* Proposals */}
      {proposals.data && proposals.data.length > 0 && (
        <section>
          <div className="flex items-center gap-2 mb-3">
            <h2 className="text-lg font-medium text-surface-800">Agent Proposals</h2>
            <span className="text-xs bg-amber-50 text-amber-700 px-2 py-0.5 rounded-full">
              {proposals.data.filter(p => p.status === 'pending').length} pending
            </span>
          </div>
          <div className="space-y-3">
            {proposals.data.map(p => (
              <div
                key={p.id}
                className="bg-white rounded-lg border border-amber-200 shadow-card p-4"
              >
                <div className="flex items-center justify-between mb-2">
                  <div className="flex items-center gap-2">
                    <StatusBadge variant="info" label={p.slo_type} />
                    <span className="text-sm text-surface-800">
                      {p.service_name} / {p.operation_name}
                    </span>
                  </div>
                  <StatusBadge variant={p.status as 'pending' | 'approved' | 'rejected'} />
                </div>
                <p className="text-sm text-surface-600">{p.reasoning}</p>
                <div className="flex gap-4 mt-2 text-xs text-surface-500">
                  <span>
                    Target: {p.slo_type === 'availability'
                      ? `${(p.proposed_target * 100).toFixed(2)}%`
                      : `${p.proposed_target}ms P99`}
                  </span>
                  <span>Agent: {p.agent_id}</span>
                </div>
              </div>
            ))}
          </div>
        </section>
      )}

      {/* Active SLOs */}
      <section>
        <h2 className="text-lg font-medium text-surface-800 mb-3">Active SLOs</h2>
        {slos.data?.length === 0 && !showCreateForm && (
          <EmptyState
            icon="slos"
            title="No SLOs defined yet"
            description="Start the SLO Agent to automatically discover and propose SLOs, or create one manually."
          />
        )}
        {(() => {
          const allSlos = slos.data ?? []
          const totalPages = Math.ceil(allSlos.length / SLOS_PER_PAGE)
          const paginated = allSlos.slice(sloPage * SLOS_PER_PAGE, (sloPage + 1) * SLOS_PER_PAGE)
          return (
            <>
              <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                {paginated.map(slo => (
                  <SloCard key={slo.id} slo={slo} />
                ))}
              </div>
              {totalPages > 1 && (
                <div className="flex items-center justify-between mt-4">
                  <p className="text-sm text-surface-500">
                    Showing {sloPage * SLOS_PER_PAGE + 1}–{Math.min((sloPage + 1) * SLOS_PER_PAGE, allSlos.length)} of {allSlos.length} SLOs
                  </p>
                  <div className="flex items-center gap-2">
                    <button
                      onClick={() => setSloPage(p => Math.max(0, p - 1))}
                      disabled={sloPage === 0}
                      className="px-3 py-1.5 text-sm font-medium rounded-md border border-surface-200 text-surface-700 bg-white hover:bg-surface-50 disabled:opacity-40 disabled:cursor-not-allowed transition-all duration-200"
                    >
                      Previous
                    </button>
                    <span className="text-sm text-surface-500">Page {sloPage + 1} of {totalPages}</span>
                    <button
                      onClick={() => setSloPage(p => Math.min(totalPages - 1, p + 1))}
                      disabled={sloPage >= totalPages - 1}
                      className="px-3 py-1.5 text-sm font-medium rounded-md border border-surface-200 text-surface-700 bg-white hover:bg-surface-50 disabled:opacity-40 disabled:cursor-not-allowed transition-all duration-200"
                    >
                      Next
                    </button>
                  </div>
                </div>
              )}
            </>
          )
        })()}
      </section>
    </div>
  )
}

function CreateSloForm({ onClose }: { onClose: () => void }) {
  const { addToast } = useToast()
  const queryClient = useQueryClient()
  const services = useServices()
  const [saving, setSaving] = useState(false)

  const [serviceName, setServiceName] = useState('')
  const [operationName, setOperationName] = useState('')
  const [sloType, setSloType] = useState<'availability' | 'latency'>('availability')
  const [target, setTarget] = useState<string>('99.9')
  const [windowDays, setWindowDays] = useState<number>(30)
  const [name, setName] = useState('')

  const autoName = name || (serviceName ? `${serviceName}-${sloType}${operationName ? `-${operationName}` : ''}` : '')

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!serviceName) {
      addToast('error', 'Service name is required')
      return
    }

    const targetValue = parseFloat(target)
    if (isNaN(targetValue)) {
      addToast('error', 'Target must be a valid number')
      return
    }

    // For availability, convert percentage to decimal (e.g., 99.9 -> 0.999)
    const normalizedTarget = sloType === 'availability' ? targetValue / 100 : targetValue

    setSaving(true)
    try {
      const sloId = crypto.randomUUID?.() ?? `slo-${Date.now()}`
      await api.createSlo({
        id: sloId,
        name: autoName,
        service_name: serviceName,
        operation_name: operationName || serviceName,
        slo_type: sloType,
        target: normalizedTarget,
        window_days: windowDays,
      })
      addToast('success', `SLO "${autoName}" created successfully`)
      queryClient.invalidateQueries({ queryKey: ['slos'] })
      onClose()
    } catch (err) {
      addToast('error', `Failed to create SLO: ${err instanceof Error ? err.message : 'Unknown error'}`)
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="bg-white rounded-lg border border-surface-200 shadow-card p-6">
      <h2 className="text-lg font-medium mb-4">Create SLO</h2>
      <form onSubmit={handleSubmit} className="space-y-4">
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {/* Service Name */}
          <div>
            <label className="text-sm font-medium text-surface-700 block mb-1">Service</label>
            {services.data && services.data.length > 0 ? (
              <select
                value={serviceName}
                onChange={e => setServiceName(e.target.value)}
                className="w-full bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 focus:outline-none focus:border-primary-600"
                required
              >
                <option value="">Select a service...</option>
                {services.data.map(s => (
                  <option key={s.name} value={s.name}>{s.name}</option>
                ))}
              </select>
            ) : (
              <input
                type="text"
                value={serviceName}
                onChange={e => setServiceName(e.target.value)}
                placeholder="e.g. payment-service"
                className="w-full bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 placeholder-surface-400 focus:outline-none focus:border-primary-600"
                required
              />
            )}
          </div>

          {/* Operation Name */}
          <div>
            <label className="text-sm font-medium text-surface-700 block mb-1">Operation</label>
            <input
              type="text"
              value={operationName}
              onChange={e => setOperationName(e.target.value)}
              placeholder="e.g. POST /checkout"
              className="w-full bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 placeholder-surface-400 focus:outline-none focus:border-primary-600"
            />
            <p className="text-xs text-surface-500 mt-1">Leave empty for a service-wide SLO</p>
          </div>

          {/* SLO Type */}
          <div>
            <label className="text-sm font-medium text-surface-700 block mb-1">SLO Type</label>
            <select
              value={sloType}
              onChange={e => setSloType(e.target.value as 'availability' | 'latency')}
              className="w-full bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 focus:outline-none focus:border-primary-600"
            >
              <option value="availability">Availability</option>
              <option value="latency">Latency</option>
            </select>
          </div>

          {/* Target */}
          <div>
            <label className="text-sm font-medium text-surface-700 block mb-1">
              Target {sloType === 'availability' ? '(%)' : '(ms P99)'}
            </label>
            <input
              type="number"
              value={target}
              onChange={e => setTarget(e.target.value)}
              step={sloType === 'availability' ? '0.01' : '1'}
              min={sloType === 'availability' ? '0' : '1'}
              max={sloType === 'availability' ? '100' : undefined}
              placeholder={sloType === 'availability' ? '99.9' : '200'}
              className="w-full bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 placeholder-surface-400 focus:outline-none focus:border-primary-600"
              required
            />
            <p className="text-xs text-surface-500 mt-1">
              {sloType === 'availability'
                ? 'e.g. 99.9 for three nines availability'
                : 'e.g. 200 for 200ms P99 latency target'}
            </p>
          </div>

          {/* Window */}
          <div>
            <label className="text-sm font-medium text-surface-700 block mb-1">Window (days)</label>
            <input
              type="number"
              value={windowDays}
              onChange={e => setWindowDays(parseInt(e.target.value) || 30)}
              min={1}
              max={365}
              className="w-full bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 focus:outline-none focus:border-primary-600"
            />
          </div>

          {/* Name */}
          <div>
            <label className="text-sm font-medium text-surface-700 block mb-1">Name</label>
            <input
              type="text"
              value={name}
              onChange={e => setName(e.target.value)}
              placeholder={autoName || 'Auto-generated from service + type'}
              className="w-full bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 placeholder-surface-400 focus:outline-none focus:border-primary-600"
            />
            <p className="text-xs text-surface-500 mt-1">
              {autoName ? `Will be: ${autoName}` : 'Auto-generated if left empty'}
            </p>
          </div>
        </div>

        {/* Submit */}
        <div className="flex items-center gap-3 pt-2">
          <button
            type="submit"
            disabled={saving || !serviceName}
            className="px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500 disabled:opacity-40 disabled:cursor-not-allowed transition-all duration-200 flex items-center gap-2"
          >
            {saving && <SmallSpinner className="text-white" />}
            {saving ? 'Creating...' : 'Create SLO'}
          </button>
          <button
            type="button"
            onClick={onClose}
            className="px-4 py-2 text-sm rounded-md border border-surface-200 text-surface-700 hover:bg-surface-100 transition-colors"
          >
            Cancel
          </button>
        </div>
      </form>
    </section>
  )
}

function SloCard({ slo }: { slo: { id: string; name: string; service_name: string; slo_type: string; target: number; window_days: number } }) {
  const budget = useSloBudget(slo.id)
  const remaining = budget.data?.budget?.budget_remaining
  const burnRate = budget.data?.budget?.burn_rate
  const isLoading = budget.isLoading
  const hasError = budget.isError
  const displayBurnRate = burnRate ?? 0
  const displayRemaining = remaining ?? 1
  const trendData = budget.data?.budget?.burn_rate != null
    ? Array(20).fill(budget.data.budget.burn_rate) as number[]
    : []
  const sparkColor = burnRateColor(displayBurnRate)

  return (
    <div className="bg-white rounded-lg border border-surface-200 shadow-card p-4">
      <div className="flex justify-between items-start mb-3">
        <div>
          <h3 className="font-medium text-surface-800">{slo.name}</h3>
          <p className="text-xs text-surface-500 mt-0.5">{slo.service_name}</p>
        </div>
        <StatusBadge variant="info" label={slo.slo_type} />
      </div>

      <div className="grid grid-cols-3 gap-3 mb-3">
        <div>
          <p className="text-xs text-surface-500">Target</p>
          <p className="text-sm font-medium text-surface-800">
            {slo.slo_type === 'availability'
              ? `${(slo.target * 100).toFixed(2)}%`
              : `${slo.target}ms`}
          </p>
        </div>
        <div>
          <p className="text-xs text-surface-500">Window</p>
          <p className="text-sm font-medium text-surface-800">{slo.window_days}d</p>
        </div>
        <div>
          <p className="text-xs text-surface-500">Burn Rate</p>
          {isLoading ? (
            <p className="text-sm text-surface-400">Loading...</p>
          ) : hasError ? (
            <p className="text-sm text-red-500">Error</p>
          ) : (
            <div className="flex items-center gap-2">
              <p className={`text-sm font-medium ${displayBurnRate >= 5 ? 'text-red-700' : displayBurnRate >= 2 ? 'text-orange-700' : displayBurnRate >= 1 ? 'text-amber-700' : 'text-surface-800'}`}>
                {displayBurnRate.toFixed(2)}x
              </p>
              {trendData.length > 0 && (
                <Sparkline data={trendData} color={sparkColor} width={72} height={24} />
              )}
            </div>
          )}
        </div>
      </div>

      {!isLoading && !hasError && (
        <BudgetBar remaining={displayRemaining} burnRate={displayBurnRate} />
      )}
      {isLoading && (
        <div className="h-2 bg-surface-100 rounded-full animate-pulse" />
      )}
      {hasError && (
        <p className="text-xs text-red-500">Budget data unavailable</p>
      )}
    </div>
  )
}
