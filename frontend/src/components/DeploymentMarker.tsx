/**
 * DeploymentMarker — generates ECharts markLine config for deployment markers
 * on time-series charts. Not a visual component — a config builder.
 *
 * Usage:
 *   const markLine = buildDeploymentMarkLine(deployments)
 *   // merge into echarts series option: { markLine }
 */

export interface DeploymentInfo {
  version: string
  deployed_at: string
  deployed_by?: string
}

export interface DeploymentMarkerProps {
  deployments: DeploymentInfo[]
  highlightVersion?: string
  className?: string
}

/**
 * Build an ECharts markLine option object from a list of deployments.
 * The result should be merged into a series or chart option.
 */
export function buildDeploymentMarkLine(
  deployments: DeploymentInfo[],
  highlightVersion?: string,
) {
  if (deployments.length === 0) return undefined

  return {
    symbol: 'none',
    silent: false,
    data: deployments.map((deploy) => {
      const isHighlighted = highlightVersion === deploy.version
      return {
        xAxis: deploy.deployed_at,
        lineStyle: {
          type: 'dashed' as const,
          color: isHighlighted ? '#ef4444' : '#9ca3af',
          width: isHighlighted ? 2 : 1,
        },
        label: {
          show: true,
          formatter: deploy.version,
          position: 'insideEndTop' as const,
          fontSize: 10,
          color: isHighlighted ? '#ef4444' : '#6b7280',
          rotate: 45,
        },
      }
    }),
  }
}

/**
 * Visual component that renders a deployment legend beneath a chart.
 * Shows deploy version + time as small pills.
 */
export function DeploymentMarker({
  deployments,
  highlightVersion,
  className = '',
}: DeploymentMarkerProps) {
  if (deployments.length === 0) return null

  return (
    <div className={`flex flex-wrap items-center gap-2 mt-1 ${className}`}>
      {deployments.map((deploy) => {
        const isHighlighted = highlightVersion === deploy.version
        return (
          <span
            key={`${deploy.version}-${deploy.deployed_at}`}
            className={`inline-flex items-center gap-1 text-xs px-1.5 py-0.5 rounded ${
              isHighlighted
                ? 'bg-red-50 text-red-700 border border-red-200'
                : 'bg-surface-50 text-surface-600 border border-surface-200'
            }`}
          >
            <span className={`w-1.5 h-1.5 rounded-full ${
              isHighlighted ? 'bg-red-500' : 'bg-surface-400'
            }`} />
            {deploy.version}
          </span>
        )
      })}
    </div>
  )
}
