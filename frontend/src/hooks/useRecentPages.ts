import { useCallback, useMemo, useState } from 'react'
import { useLocation } from 'react-router-dom'

export interface RecentPage {
  path: string
  title: string
  visitedAt: number
}

const STORAGE_KEY = 'agenttel_recent_pages'
const MAX_RECENT = 10

function loadRecent(): RecentPage[] {
  try {
    const stored = localStorage.getItem(STORAGE_KEY)
    if (stored) return JSON.parse(stored)
  } catch { /* ignore */ }
  return []
}

function saveRecent(pages: RecentPage[]) {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(pages))
}

export function useRecentPages() {
  const location = useLocation()
  const [recent, setRecent] = useState<RecentPage[]>(loadRecent)

  const trackPage = useCallback((title: string) => {
    setRecent(prev => {
      const filtered = prev.filter(p => p.path !== location.pathname)
      const next = [
        { path: location.pathname, title, visitedAt: Date.now() },
        ...filtered,
      ].slice(0, MAX_RECENT)
      saveRecent(next)
      return next
    })
  }, [location.pathname])

  const pages = useMemo(() => recent, [recent])

  return { recentPages: pages, trackPage }
}
