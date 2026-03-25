import { useCallback, useState } from 'react'

export interface SavedView {
  id: string
  name: string
  page: string
  filters: Record<string, string>
  createdAt: number
}

const STORAGE_KEY = 'agenttel_saved_views'

function loadViews(): SavedView[] {
  try {
    const stored = localStorage.getItem(STORAGE_KEY)
    if (stored) return JSON.parse(stored)
  } catch { /* ignore */ }
  return []
}

function persistViews(views: SavedView[]) {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(views))
}

export function useSavedViews(page: string) {
  const [views, setViews] = useState<SavedView[]>(loadViews)

  const pageViews = views.filter(v => v.page === page)

  const saveView = useCallback((name: string, filters: Record<string, string>) => {
    setViews(prev => {
      const next = [
        ...prev,
        {
          id: `sv-${Date.now()}`,
          name,
          page,
          filters,
          createdAt: Date.now(),
        },
      ]
      persistViews(next)
      return next
    })
  }, [page])

  const deleteView = useCallback((id: string) => {
    setViews(prev => {
      const next = prev.filter(v => v.id !== id)
      persistViews(next)
      return next
    })
  }, [])

  return { views: pageViews, saveView, deleteView }
}
