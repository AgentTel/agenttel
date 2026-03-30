import { useCallback, useEffect, useRef, useState } from 'react'

export interface TableKeyboardNavOptions {
  /** Total number of rows in the current view */
  rowCount: number
  /** Called when Enter is pressed on a focused row */
  onEnter?: (index: number) => void
  /** Whether to enable the keyboard navigation (default: true) */
  enabled?: boolean
}

export interface TableKeyboardNavResult {
  /** Currently focused row index (-1 means none) */
  activeIndex: number
  /** Set the active row index */
  setActiveIndex: (index: number) => void
  /** Props to spread on the <table> or table container element */
  tableProps: {
    tabIndex: number
    role: 'grid'
    'aria-activedescendant': string | undefined
    onKeyDown: (e: React.KeyboardEvent) => void
    ref: React.RefObject<HTMLElement | null>
  }
  /** Generate row props — spread on each <tr> */
  getRowProps: (index: number) => {
    id: string
    'aria-selected': boolean
    className: string
  }
}

/**
 * Hook providing keyboard navigation for tables.
 *
 * j / ArrowDown  - move to next row
 * k / ArrowUp    - move to previous row
 * Enter          - expand / navigate (calls onEnter)
 *
 * Manages aria-activedescendant for screen readers and
 * a focused row highlight class.
 */
export function useTableKeyboardNav({
  rowCount,
  onEnter,
  enabled = true,
}: TableKeyboardNavOptions): TableKeyboardNavResult {
  const [activeIndex, setActiveIndex] = useState(-1)
  const containerRef = useRef<HTMLElement | null>(null)

  // Reset active index when row count changes
  useEffect(() => {
    setActiveIndex(prev => {
      if (prev >= rowCount) return rowCount > 0 ? rowCount - 1 : -1
      return prev
    })
  }, [rowCount])

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (!enabled || rowCount === 0) return

      // Don't intercept if user is typing in an input/textarea/select
      const tag = (e.target as HTMLElement).tagName
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return

      switch (e.key) {
        case 'j':
        case 'ArrowDown':
          e.preventDefault()
          setActiveIndex(prev => {
            const next = prev < rowCount - 1 ? prev + 1 : prev
            scrollRowIntoView(next)
            return next
          })
          break
        case 'k':
        case 'ArrowUp':
          e.preventDefault()
          setActiveIndex(prev => {
            const next = prev > 0 ? prev - 1 : 0
            scrollRowIntoView(next)
            return next
          })
          break
        case 'Enter':
          if (activeIndex >= 0) {
            e.preventDefault()
            onEnter?.(activeIndex)
          }
          break
      }
    },
    [enabled, rowCount, activeIndex, onEnter],
  )

  const scrollRowIntoView = useCallback(
    (index: number) => {
      const row = containerRef.current?.querySelector(`[id="table-row-${index}"]`)
      row?.scrollIntoView({ block: 'nearest' })
    },
    [],
  )

  const getRowProps = useCallback(
    (index: number) => ({
      id: `table-row-${index}`,
      'aria-selected': index === activeIndex,
      className: index === activeIndex ? 'ring-2 ring-primary-400 ring-inset' : '',
    }),
    [activeIndex],
  )

  const activeDescendant = activeIndex >= 0 ? `table-row-${activeIndex}` : undefined

  return {
    activeIndex,
    setActiveIndex,
    tableProps: {
      tabIndex: 0,
      role: 'grid' as const,
      'aria-activedescendant': activeDescendant,
      onKeyDown: handleKeyDown,
      ref: containerRef,
    },
    getRowProps,
  }
}
