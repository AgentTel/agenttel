export interface SidebarSparklineProps {
  data: number[]
  color?: string
  width?: number
  height?: number
  className?: string
}

export function SidebarSparkline({
  data,
  color = '#818cf8',
  width = 48,
  height = 16,
  className = '',
}: SidebarSparklineProps) {
  if (data.length === 0) return null

  const barWidth = 3
  const gap = 1
  const maxVal = Math.max(...data, 1)

  return (
    <svg
      width={width}
      height={height}
      className={`opacity-60 ${className}`}
      aria-label="Agent activity sparkline"
      role="img"
    >
      {data.map((val, i) => {
        const barHeight = Math.max((val / maxVal) * height, val > 0 ? 1 : 0)
        return (
          <rect
            key={i}
            x={i * (barWidth + gap)}
            y={height - barHeight}
            width={barWidth}
            height={barHeight}
            fill={color}
            rx={1}
          />
        )
      })}
    </svg>
  )
}
