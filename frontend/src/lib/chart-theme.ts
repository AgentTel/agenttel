/** ECharts theme helpers for dark mode support */

export interface ChartThemeOptions {
  backgroundColor: string
  textStyle: { color: string }
  axisLine: { lineStyle: { color: string } }
  splitLine: { lineStyle: { color: string } }
  tooltip: { backgroundColor: string; borderColor: string; textStyle: { color: string } }
}

export function getChartTheme(resolvedTheme: 'light' | 'dark'): ChartThemeOptions {
  if (resolvedTheme === 'dark') {
    return {
      backgroundColor: 'transparent',
      textStyle: { color: '#9ca3af' },
      axisLine: { lineStyle: { color: '#363b50' } },
      splitLine: { lineStyle: { color: '#2a2e3e' } },
      tooltip: {
        backgroundColor: '#1e2130',
        borderColor: '#363b50',
        textStyle: { color: '#e5e7eb' },
      },
    }
  }

  return {
    backgroundColor: 'transparent',
    textStyle: { color: '#4b5563' },
    axisLine: { lineStyle: { color: '#e5e7eb' } },
    splitLine: { lineStyle: { color: '#f3f4f6' } },
    tooltip: {
      backgroundColor: '#ffffff',
      borderColor: '#e5e7eb',
      textStyle: { color: '#111827' },
    },
  }
}
