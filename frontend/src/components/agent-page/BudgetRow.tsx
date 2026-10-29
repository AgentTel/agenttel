import type { ReactNode } from 'react'
import type { SloInfo } from '../../api/client'
import { formatBurn, formatTarget } from '../../lib/format'
import { BudgetCell } from '@/ui/BudgetCell'
import { StatusPill } from '@/ui/Pill'

/** "availability 97.89%", "latency, p99 under 725 ms". */
export function sloTargetText(slo: Pick<SloInfo, 'slo_type' | 'target'>) {
  const target = formatTarget(slo.slo_type, slo.target)
  return slo.slo_type === 'availability' ? `availability ${target}` : `latency, p99 under ${target}`
}

/** "checkout · POST /checkout". */
export function sloLabel(slo: Pick<SloInfo, 'service_name' | 'operation_name'>) {
  return slo.operation_name ? `${slo.service_name} · ${slo.operation_name}` : slo.service_name
}

/** The last hour's burn, in the SLO's own terms; latency compares the p99 with its target. */
function burnText(slo: SloInfo) {
  if (slo.budget_status === 'no_data' || slo.burn_rate == null) return null
  return slo.slo_type === 'availability'
    ? `${formatBurn(slo.burn_rate)} burn · last hour`
    : `p99 at ${formatBurn(slo.burn_rate)} target · last hour`
}

function warmingHours(slo: SloInfo) {
  if (!slo.budget_warming_up_until) return null
  return Math.max(0, 24 - (new Date(slo.budget_warming_up_until).getTime() - Date.now()) / 3_600_000)
}

/**
 * One budget row for both agents and the SLO page (B10, R1): the budget cell,
 * the burn with its window, and the status word the API serves.
 */
export function BudgetRow({ name, sub, slo, muted }: { name: ReactNode; sub: ReactNode; slo: SloInfo; muted?: boolean }) {
  const status = slo.budget_status ?? 'no_data'
  const burn = burnText(slo)
  return (
    <li className="grid grid-cols-1 items-center gap-x-4 gap-y-1.5 border-b border-line px-4 py-3 last:border-b-0 sm:grid-cols-[minmax(0,1fr)_minmax(0,auto)_auto]">
      <div className="min-w-0">
        <div className={muted ? 'break-words text-[13px] text-text-2' : 'break-words text-[13px] font-semibold text-text'}>{name}</div>
        <div className="text-xs text-text-3">{sub}</div>
      </div>
      <div className="grid gap-0.5 text-[13px]">
        <BudgetCell status={status} remaining={slo.budget_remaining} windowDays={slo.window_days} warmingUpHours={warmingHours(slo)} />
        {burn && <span className="text-xs tabular-nums text-text-2">{burn}</span>}
      </div>
      {/* With no data the cell already says so */}
      {status !== 'no_data' && <StatusPill status={status} className="justify-self-start sm:justify-self-end" />}
    </li>
  )
}
