import type { ReactNode } from 'react'

export interface TabPanelProps {
  tabKey: string
  children: ReactNode
}

export function TabPanel({ tabKey, children }: TabPanelProps) {
  return (
    <div key={tabKey} role="tabpanel" aria-labelledby={`tab-${tabKey}`} className="animate-fade-in">
      {children}
    </div>
  )
}
