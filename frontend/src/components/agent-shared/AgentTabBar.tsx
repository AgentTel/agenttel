import { useRef, useCallback } from 'react'
import { motion } from 'motion/react'
import { usePrefersReducedMotion } from '../../hooks/usePrefersReducedMotion'
import type { LucideIcon } from 'lucide-react'

export interface TabDefinition {
  id: string
  label: string
  icon?: LucideIcon
  count?: number
}

export interface AgentTabBarProps {
  tabs: TabDefinition[]
  activeTab: string
  onTabChange: (tabId: string) => void
  className?: string
}

export function AgentTabBar({ tabs, activeTab, onTabChange, className = '' }: AgentTabBarProps) {
  const prefersReduced = usePrefersReducedMotion()
  const tabRefs = useRef<(HTMLButtonElement | null)[]>([])

  const focusTab = useCallback((index: number) => {
    tabRefs.current[index]?.focus()
  }, [])

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent, index: number) => {
      const len = tabs.length
      let nextIndex = index

      switch (e.key) {
        case 'ArrowRight':
          e.preventDefault()
          nextIndex = (index + 1) % len
          focusTab(nextIndex)
          break
        case 'ArrowLeft':
          e.preventDefault()
          nextIndex = (index - 1 + len) % len
          focusTab(nextIndex)
          break
        case 'Home':
          e.preventDefault()
          focusTab(0)
          break
        case 'End':
          e.preventDefault()
          focusTab(len - 1)
          break
        case 'Enter':
        case ' ':
          e.preventDefault()
          onTabChange(tabs[index]!.id)
          break
      }
    },
    [tabs, focusTab, onTabChange]
  )

  return (
    <div
      role="tablist"
      aria-label="Agent sections"
      className={`flex border-b border-[var(--color-border-primary)] px-6 overflow-x-auto scrollbar-hide ${className}`}
    >
      {tabs.map((tab, index) => {
        const isActive = tab.id === activeTab
        const Icon: LucideIcon | undefined = tab.icon

        return (
          <button
            key={tab.id}
            ref={(el) => { tabRefs.current[index] = el }}
            role="tab"
            aria-selected={isActive}
            tabIndex={isActive ? 0 : -1}
            onClick={() => onTabChange(tab.id)}
            onKeyDown={(e) => handleKeyDown(e, index)}
            className={`relative px-4 py-2.5 text-sm font-medium whitespace-nowrap transition-colors focus-visible:ring-2 focus-visible:ring-primary-500 focus-visible:ring-offset-2 focus-visible:outline-none ${
              isActive
                ? 'text-primary-600'
                : 'text-[var(--color-text-tertiary)] hover:text-[var(--color-text-secondary)]'
            }`}
          >
            <span className="flex items-center gap-1.5">
              {Icon && <Icon className="w-4 h-4" />}
              {tab.label}
              {tab.count != null && tab.count > 0 && (
                <span className="ml-1 inline-flex items-center justify-center w-5 h-5 rounded-full bg-primary-100 text-primary-700 text-xs font-medium">
                  {tab.count}
                </span>
              )}
            </span>
            {isActive && (
              <motion.div
                layoutId="tab-indicator"
                className="absolute bottom-0 left-0 right-0 h-0.5 bg-primary-600"
                transition={
                  prefersReduced
                    ? { duration: 0 }
                    : { type: 'spring', stiffness: 500, damping: 30 }
                }
              />
            )}
          </button>
        )
      })}
    </div>
  )
}
