import { DEFAULT_AT_RISK_LINE, atRiskMarker, lineText } from './slo/sloText'
import { Tooltip } from './Tooltip'

export interface BudgetBarProps {
  remaining: number // 0.0 to 1.0
  burnRate: number
  showLabel?: boolean
  /** Where the budget turns at risk: its service's yellow line (an SLO budget's `at_risk_line`), the agent's default without one. */
  atRiskLine?: number
}

export function BudgetBar({ remaining, burnRate, showLabel = true, atRiskLine = DEFAULT_AT_RISK_LINE }: BudgetBarProps) {
  const pct = Math.max(0, Math.min(100, remaining * 100))
  const linePct = Math.max(0, Math.min(100, atRiskLine * 100))
  // Red at or under the at-risk line, as the SLO's status turns At risk there, wherever the line is
  const tone = pct <= linePct ? 'red' : pct > 50 ? 'green' : 'yellow'
  const color = { green: 'bg-green-500', yellow: 'bg-yellow-500', red: 'bg-red-500' }[tone]
  const bgColor = { green: 'bg-green-500/10', yellow: 'bg-yellow-500/10', red: 'bg-red-500/10' }[tone]
  const textColor = { green: 'text-green-700', yellow: 'text-yellow-700', red: 'text-red-700' }[tone]

  return (
    <div>
      {showLabel && (
        <div className="flex justify-between text-xs mb-1">
          <span className={textColor}>{pct.toFixed(1)}% remaining</span>
          <span className="text-surface-500">{burnRate.toFixed(2)}x burn rate</span>
        </div>
      )}
      <div className={`relative h-2 rounded-full ${bgColor}`}>
        <div
          className={`h-2 rounded-full transition-all duration-500 ${color}`}
          style={{ width: `${Math.max(pct, 0) > 0 ? `max(2px, ${pct}%)` : '0%'}` }}
        />
        {/* Threshold markers with tooltips */}
        <Tooltip content={atRiskMarker(atRiskLine)} side="top">
          <div className="absolute -top-1 h-[calc(100%+8px)] w-3 -translate-x-1/2 cursor-help" style={{ left: `${linePct}%` }}>
            <div className="absolute left-1/2 top-1 h-2 w-px border-l border-dashed border-surface-400" />
            <span className="absolute left-1/2 -translate-x-1/2 -top-3.5 text-[9px] text-surface-500">{lineText(atRiskLine)}</span>
          </div>
        </Tooltip>
        <Tooltip content="Below 50%: elevated risk — monitor burn rate closely" side="top">
          <div className="absolute left-[50%] -top-1 h-[calc(100%+8px)] w-3 -translate-x-1/2 cursor-help">
            <div className="absolute left-1/2 top-1 h-2 w-px border-l border-dashed border-surface-400" />
            <span className="absolute left-1/2 -translate-x-1/2 -top-3.5 text-[9px] text-surface-500">50%</span>
          </div>
        </Tooltip>
      </div>
    </div>
  )
}
