import { useState, useMemo, useCallback } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Plus, X } from 'lucide-react'
import { useTimeRange } from '../contexts/TimeRangeContext'
import type { TimeRange } from '../contexts/TimeRangeContext'

export interface SavedView {
  id: string
  name: string
  page: string
  filters: Record<string, string>
  timeRange?: TimeRange
  createdAt: string
}

export interface SavedViewsProps {
  pageKey: string
  className?: string
}

const STORAGE_KEY = 'agenttel_saved_views'

function loadViews(): SavedView[] {
  try {
    return JSON.parse(localStorage.getItem(STORAGE_KEY) || '[]')
  } catch {
    return []
  }
}

function saveViews(views: SavedView[]) {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(views))
}

export function SavedViews({ pageKey, className = '' }: SavedViewsProps) {
  const [searchParams, setSearchParams] = useSearchParams()
  const { timeRange, setTimeRange } = useTimeRange()
  const [views, setViews] = useState<SavedView[]>(loadViews)
  const [isCreating, setIsCreating] = useState(false)
  const [newName, setNewName] = useState('')

  const pageViews = useMemo(
    () => views.filter((v) => v.page === pageKey),
    [views, pageKey],
  )

  const currentFilters = useMemo(() => {
    const filters: Record<string, string> = {}
    searchParams.forEach((value, key) => {
      filters[key] = value
    })
    return filters
  }, [searchParams])

  const applyView = useCallback(
    (view: SavedView) => {
      const params = new URLSearchParams(view.filters)
      setSearchParams(params)
      if (view.timeRange) {
        setTimeRange(view.timeRange)
      }
    },
    [setSearchParams, setTimeRange],
  )

  const createView = useCallback(() => {
    if (!newName.trim()) return

    const view: SavedView = {
      id: crypto.randomUUID(),
      name: newName.trim(),
      page: pageKey,
      filters: currentFilters,
      timeRange,
      createdAt: new Date().toISOString(),
    }

    const updated = [...views, view]
    setViews(updated)
    saveViews(updated)
    setNewName('')
    setIsCreating(false)
  }, [newName, pageKey, currentFilters, timeRange, views])

  const deleteView = useCallback(
    (viewId: string) => {
      const updated = views.filter((v) => v.id !== viewId)
      setViews(updated)
      saveViews(updated)
    },
    [views],
  )

  const isViewActive = useCallback(
    (view: SavedView) => {
      const entries = Object.entries(view.filters)
      if (entries.length === 0) return searchParams.toString() === ''
      return entries.every(([k, v]) => searchParams.get(k) === v)
    },
    [searchParams],
  )

  return (
    <div className={`flex items-center gap-2 flex-wrap ${className}`}>
      <span className="text-xs text-surface-500">Saved Views:</span>

      {pageViews.map((view) => {
        const active = isViewActive(view)
        return (
          <span key={view.id} className="group relative inline-flex items-center">
            <button
              onClick={() => applyView(view)}
              className={`px-2.5 py-1 text-xs rounded-full border transition-colors ${
                active
                  ? 'bg-primary-50 dark:bg-primary-900/30 text-primary-700 dark:text-primary-300 border-primary-200 dark:border-primary-800'
                  : 'bg-surface-50 text-surface-600 border-surface-200 hover:bg-surface-100'
              }`}
            >
              {view.name}
            </button>
            <button
              onClick={() => deleteView(view.id)}
              className="hidden group-hover:flex absolute -top-1 -right-1 w-4 h-4 items-center justify-center rounded-full bg-surface-200 text-surface-600 hover:bg-red-200 dark:hover:bg-red-900/40 hover:text-red-700 dark:hover:text-red-400"
              aria-label={`Delete saved view: ${view.name}`}
            >
              <X className="w-2.5 h-2.5" />
            </button>
          </span>
        )
      })}

      {isCreating ? (
        <span className="inline-flex items-center gap-1">
          <input
            type="text"
            value={newName}
            onChange={(e) => setNewName(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter') createView()
              if (e.key === 'Escape') setIsCreating(false)
            }}
            placeholder="View name..."
            aria-label="Saved view name"
            className="w-32 px-2 py-1 text-xs border border-surface-200 rounded-md bg-[var(--color-card-bg,#ffffff)] focus:border-primary-500 focus:ring-1 focus:ring-primary-500 outline-none"
            autoFocus
          />
          <button
            onClick={createView}
            disabled={!newName.trim()}
            className="text-xs text-primary-600 hover:text-primary-800 disabled:opacity-50"
          >
            Save
          </button>
          <button
            onClick={() => setIsCreating(false)}
            className="text-xs text-surface-500 hover:text-surface-700"
          >
            Cancel
          </button>
        </span>
      ) : (
        <button
          onClick={() => setIsCreating(true)}
          className="inline-flex items-center gap-1 px-2 py-1 text-xs text-surface-500 hover:text-primary-600 dark:hover:text-primary-400 border border-dashed border-surface-300 rounded-full hover:border-primary-300 dark:hover:border-primary-700 transition-colors"
        >
          <Plus className="w-3 h-3" />
          Save Current
        </button>
      )}
    </div>
  )
}
