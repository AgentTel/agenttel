import ReactEChartsCore from 'echarts-for-react/lib/core'
import { echarts } from '../lib/echarts-setup'

export interface SparklineProps {
  data: number[]
  color?: string
  width?: number
  height?: number
}

export function Sparkline({ data, color = '#3b82f6', width = 100, height = 32 }: SparklineProps) {
  const option = {
    animation: false,
    grid: { top: 2, right: 2, bottom: 2, left: 2 },
    xAxis: { type: 'category', show: false, data: data.map((_, i) => i) },
    yAxis: { type: 'value', show: false },
    series: [{
      type: 'line',
      data,
      smooth: true,
      symbol: 'none',
      lineStyle: { width: 1.5, color },
      areaStyle: {
        color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
          { offset: 0, color: color + '20' },
          { offset: 1, color: color + '05' },
        ]),
      },
    }],
  }

  return (
    <div style={{ width, height }}>
      <ReactEChartsCore echarts={echarts} option={option} style={{ width, height }} notMerge lazyUpdate />
    </div>
  )
}
