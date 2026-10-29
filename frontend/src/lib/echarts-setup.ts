/**
 * Tree-shaken ECharts imports — only the chart types and components we use.
 * Import `echarts` from this module instead of from 'echarts' directly.
 */
import * as echarts from 'echarts/core'
import { LineChart, BarChart, GraphChart, EffectScatterChart, ScatterChart } from 'echarts/charts'
import {
  GridComponent,
  TooltipComponent,
  MarkLineComponent,
  MarkAreaComponent,
  LegendComponent,
} from 'echarts/components'
import { CanvasRenderer } from 'echarts/renderers'

echarts.use([
  LineChart,
  BarChart,
  GraphChart,
  EffectScatterChart,
  ScatterChart,
  GridComponent,
  TooltipComponent,
  MarkLineComponent,
  MarkAreaComponent,
  LegendComponent,
  CanvasRenderer,
])

export { echarts }
