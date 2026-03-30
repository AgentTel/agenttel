import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from 'react'

export interface DismissedCard {
  id: string
  dismissedAt: number
  snoozedUntil?: number
}

export interface FeedContextValue {
  expandedCards: Set<string>
  dismissedCards: Map<string, DismissedCard>
  handledForYouExpanded: boolean
  toggleCard: (id: string) => void
  dismissCard: (id: string, snoozeMinutes?: number) => void
  undoDismiss: (id: string) => void
  isCardDismissed: (id: string) => boolean
  setHandledForYouExpanded: (expanded: boolean) => void
}

const FeedContext = createContext<FeedContextValue | null>(null)

const DISMISSED_KEY = 'agenttel_feed_dismissed'

function loadDismissed(): Map<string, DismissedCard> {
  try {
    const stored = localStorage.getItem(DISMISSED_KEY)
    if (!stored) return new Map()
    const entries: DismissedCard[] = JSON.parse(stored)
    const now = Date.now()
    const active = entries.filter(d => !d.snoozedUntil || d.snoozedUntil > now)
    return new Map(active.map(d => [d.id, d]))
  } catch { /* ignore */ }
  return new Map()
}

function saveDismissed(dismissed: Map<string, DismissedCard>) {
  localStorage.setItem(DISMISSED_KEY, JSON.stringify(Array.from(dismissed.values())))
}

export function FeedProvider({ children }: { children: ReactNode }) {
  const [expandedCards, setExpandedCards] = useState<Set<string>>(new Set())
  const [dismissedCards, setDismissedCards] = useState<Map<string, DismissedCard>>(loadDismissed)
  const [handledForYouExpanded, setHandledForYouExpanded] = useState(false)

  const toggleCard = useCallback((id: string) => {
    setExpandedCards(prev => {
      const next = new Set(prev)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })
  }, [])

  const dismissCard = useCallback((id: string, snoozeMinutes?: number) => {
    setDismissedCards(prev => {
      const next = new Map(prev)
      next.set(id, {
        id,
        dismissedAt: Date.now(),
        snoozedUntil: snoozeMinutes ? Date.now() + snoozeMinutes * 60 * 1000 : undefined,
      })
      saveDismissed(next)
      return next
    })
  }, [])

  const undoDismiss = useCallback((id: string) => {
    setDismissedCards(prev => {
      const next = new Map(prev)
      next.delete(id)
      saveDismissed(next)
      return next
    })
  }, [])

  const isCardDismissed = useCallback((id: string) => {
    const card = dismissedCards.get(id)
    if (!card) return false
    if (card.snoozedUntil && card.snoozedUntil <= Date.now()) return false
    return true
  }, [dismissedCards])

  const value = useMemo<FeedContextValue>(
    () => ({
      expandedCards,
      dismissedCards,
      handledForYouExpanded,
      toggleCard,
      dismissCard,
      undoDismiss,
      isCardDismissed,
      setHandledForYouExpanded,
    }),
    [expandedCards, dismissedCards, handledForYouExpanded, toggleCard, dismissCard, undoDismiss, isCardDismissed],
  )

  return <FeedContext.Provider value={value}>{children}</FeedContext.Provider>
}

export function useFeed(): FeedContextValue {
  const ctx = useContext(FeedContext)
  if (!ctx) throw new Error('useFeed must be used within FeedProvider')
  return ctx
}
