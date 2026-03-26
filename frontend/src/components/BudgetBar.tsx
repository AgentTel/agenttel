import { Tooltip } from './Tooltip'

export interface BudgetBarProps {
  remaining: number // 0.0 to 1.0
  burnRate: number
  showLabel?: boolean
}

export function BudgetBar({ remaining, burnRate, showLabel = true }: BudgetBarProps) {
  const pct = Math.max(0, Math.min(100, remaining * 100))
  const color = pct > 50 ? 'bg-green-500' : pct > 20 ? 'bg-yellow-500' : 'bg-red-500'
  const bgColor = pct > 50 ? 'bg-green-500/10' : pct > 20 ? 'bg-yellow-500/10' : 'bg-red-500/10'
  const textColor = pct > 50 ? 'text-green-700' : pct > 20 ? 'text-yellow-700' : 'text-red-700'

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
        <Tooltip content="Below 20%: critical — budget nearly exhausted" side="top">
          <div className="absolute left-[20%] -top-1 h-[calc(100%+8px)] w-3 -translate-x-1/2 cursor-help">
            <div className="absolute left-1/2 top-1 h-2 w-px border-l border-dashed border-surface-400" />
            <span className="absolute left-1/2 -translate-x-1/2 -top-3.5 text-[9px] text-surface-500">20%</span>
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
