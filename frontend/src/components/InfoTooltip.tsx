import { Tooltip } from './Tooltip'
import { Info } from 'lucide-react'

export interface InfoTooltipProps {
  text: string
  className?: string
  side?: 'top' | 'right' | 'bottom' | 'left'
}

export function InfoTooltip({ text, className = '', side = 'top' }: InfoTooltipProps) {
  return (
    <Tooltip content={text} side={side}>
      <span className={`inline-flex items-center ${className}`}>
        <Info className="w-3.5 h-3.5 text-[var(--color-text-tertiary,#9ca3af)] cursor-help ml-1" />
      </span>
    </Tooltip>
  )
}
