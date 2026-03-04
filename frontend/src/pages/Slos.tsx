import { useSlos, useSloProposals, useSloBudget } from '../hooks'
import { PageHeader, StatusBadge, EmptyState, Spinner, BudgetBar, Sparkline } from '../components'

/** Generate 20 deterministic data points from a string seed using a simple hash */
function generateBurnRateTrend(seed: string): number[] {
  let hash = 0
  for (let i = 0; i < seed.length; i++) {
    hash = ((hash << 5) - hash + seed.charCodeAt(i)) | 0
  }
  const points: number[] = []
  for (let i = 0; i < 20; i++) {
    // Simple LCG-style pseudo-random from hash
    hash = (hash * 1103515245 + 12345) | 0
    const normalized = (Math.abs(hash) % 1000) / 1000 // 0..1
    points.push(0.5 + normalized * 1.5) // burn rate between 0.5x and 2.0x
  }
  return points
}

export default function Slos() {
  const slos = useSlos()
  const proposals = useSloProposals()

  if (slos.isLoading) return <Spinner label="Loading SLOs..." />

  return (
    <div className="space-y-6">
      <PageHeader
        title="SLO Dashboard"
        subtitle="Service Level Objectives managed by agents"
      />

      {/* Proposals */}
      {proposals.data && proposals.data.length > 0 && (
        <section>
          <div className="flex items-center gap-2 mb-3">
            <h2 className="text-lg font-medium">Agent Proposals</h2>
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
        <h2 className="text-lg font-medium mb-3">Active SLOs</h2>
        {slos.data?.length === 0 && (
          <EmptyState
            icon="slos"
            title="No SLOs defined yet"
            description="Start the SLO Agent to automatically discover and propose SLOs based on traffic analysis."
          />
        )}
        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          {slos.data?.map(slo => (
            <SloCard key={slo.id} slo={slo} />
          ))}
        </div>
      </section>
    </div>
  )
}

function SloCard({ slo }: { slo: { id: string; name: string; service_name: string; slo_type: string; target: number; window_days: number } }) {
  const budget = useSloBudget(slo.id)
  const remaining = budget.data?.budget?.budget_remaining ?? 1
  const burnRate = budget.data?.budget?.burn_rate ?? 0
  const trendData = generateBurnRateTrend(slo.name)
  const sparkColor = burnRate > 2 ? '#f87171' : burnRate > 1 ? '#facc15' : '#3b82f6'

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
          <div className="flex items-center gap-2">
            <p className={`text-sm font-medium ${burnRate > 2 ? 'text-red-700' : burnRate > 1 ? 'text-amber-700' : 'text-surface-800'}`}>
              {burnRate.toFixed(2)}x
            </p>
            <Sparkline data={trendData} color={sparkColor} width={72} height={24} />
          </div>
        </div>
      </div>

      <BudgetBar remaining={remaining} burnRate={burnRate} />
    </div>
  )
}
