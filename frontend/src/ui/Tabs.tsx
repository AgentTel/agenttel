import { useId, useLayoutEffect, useRef, type KeyboardEvent, type ReactNode } from 'react'
import { useSearchParams } from 'react-router-dom'
import { cn } from '@/lib/utils'
import { Count } from './Chip'

export interface TabItem {
  id: string
  label: string
  /** A count after the label, in blue. */
  count?: number
}

export interface TabsProps {
  tabs: TabItem[]
  /** Names the tab list for screen readers: "Service sections". */
  label: string
  /** The URL parameter that keeps the tab, so a link opens the same tab. The default tab leaves the URL clean. */
  param?: string
  /** The tab shown when the URL names none; the first by default. A page can pick it from its state (Home: Decide when something waits). */
  defaultTab?: string
  /** The panel for the selected tab. `select` moves to another as a click on it does, for a link inside the panel. */
  children: (active: string, select: (id: string) => void) => ReactNode
  className?: string
}

/**
 * Tabs kept in the URL (?tab=slos). Arrow keys, Home and End move between tabs
 * and select them. On a narrow screen the row scrolls sideways instead of wrapping,
 * and brings the selected tab into view.
 */
export function Tabs({ tabs, label, param = 'tab', defaultTab, children, className }: TabsProps) {
  const [params, setParams] = useSearchParams()
  const base = useId()
  const row = useRef<HTMLDivElement>(null)
  const refs = useRef<(HTMLButtonElement | null)[]>([])

  const requested = params.get(param)
  const fallback = tabs.some(t => t.id === defaultTab) ? defaultTab : tabs[0]?.id
  const active = tabs.some(t => t.id === requested) ? requested! : fallback

  // The whole selected tab in view, as the page opens, as it's selected, and as a count that arrives later moves it,
  // unless a person has scrolled the row since. Only the row scrolls, by its own scrollLeft: scrollIntoView would
  // scroll the page too
  const shown = useRef({ index: -1, scrollLeft: 0 })
  const selectedIndex = tabs.findIndex(t => t.id === active)
  const labels = tabs.map(t => `${t.label} ${t.count ?? ''}`).join('|')
  useLayoutEffect(() => {
    const tab = refs.current[selectedIndex]
    if (!row.current || !tab) return
    if (shown.current.index === selectedIndex && shown.current.scrollLeft !== row.current.scrollLeft) return
    const edges = row.current.getBoundingClientRect()
    const { left, right } = tab.getBoundingClientRect()
    if (left < edges.left) row.current.scrollLeft -= Math.ceil(edges.left - left)
    else if (right > edges.right) row.current.scrollLeft += Math.ceil(right - edges.right)
    shown.current = { index: selectedIndex, scrollLeft: row.current.scrollLeft }
  }, [selectedIndex, labels])

  const select = (index: number) => {
    const tab = tabs[index]
    if (!tab) return
    setParams(p => {
      if (tab.id === fallback) p.delete(param)
      else p.set(param, tab.id)
      return p
    })
    refs.current[index]?.focus()
  }

  const onKeyDown = (e: KeyboardEvent, index: number) => {
    const last = tabs.length - 1
    const next = { ArrowRight: index === last ? 0 : index + 1, ArrowLeft: index === 0 ? last : index - 1, Home: 0, End: last }[e.key]
    if (next === undefined) return
    e.preventDefault()
    select(next)
  }

  const tabId = (id: string) => `${base}-tab-${id}`
  const panelId = `${base}-panel`

  return (
    <div className={className}>
      <div
        ref={row}
        role="tablist"
        aria-label={label}
        className="flex gap-1 overflow-x-auto border-b border-line [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
      >
        {tabs.map((t, i) => {
          const selected = t.id === active
          return (
            <button
              key={t.id}
              ref={el => {
                refs.current[i] = el
              }}
              type="button"
              role="tab"
              id={tabId(t.id)}
              aria-selected={selected}
              aria-controls={panelId}
              tabIndex={selected ? 0 : -1}
              onClick={() => select(i)}
              onKeyDown={e => onKeyDown(e, i)}
              className={cn(
                '-mb-px inline-flex items-center gap-1.5 whitespace-nowrap border-b-2 px-2.5 py-2 text-[13px]',
                'focus-visible:rounded focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent',
                selected ? 'border-accent font-medium text-text' : 'border-transparent text-text-2 hover:text-text',
              )}
            >
              {t.label}
              {t.count != null && <Count value={t.count} />}
            </button>
          )
        })}
      </div>
      {active && (
        <div role="tabpanel" id={panelId} aria-labelledby={tabId(active)} tabIndex={0} className="pt-3 focus-visible:outline-none">
          {children(active, id => select(tabs.findIndex(t => t.id === id)))}
        </div>
      )}
    </div>
  )
}
