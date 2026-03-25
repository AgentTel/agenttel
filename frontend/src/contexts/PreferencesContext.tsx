import { createContext, useCallback, useContext, useMemo, useState, type ReactNode } from 'react'

export type Density = 'compact' | 'comfortable' | 'spacious'
export type DateFormat = 'relative' | 'absolute' | 'iso'

export interface Preferences {
  density: Density
  timezone: string
  dateFormat: DateFormat
}

export interface PreferencesContextValue {
  preferences: Preferences
  setPreference: <K extends keyof Preferences>(key: K, value: Preferences[K]) => void
  resetPreferences: () => void
}

const PreferencesContext = createContext<PreferencesContextValue | null>(null)

const STORAGE_KEY = 'agenttel_preferences'

const DEFAULT_PREFERENCES: Preferences = {
  density: 'comfortable',
  timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
  dateFormat: 'relative',
}

function loadPreferences(): Preferences {
  try {
    const stored = localStorage.getItem(STORAGE_KEY)
    if (stored) return { ...DEFAULT_PREFERENCES, ...JSON.parse(stored) }
  } catch { /* ignore */ }
  return DEFAULT_PREFERENCES
}

export function PreferencesProvider({ children }: { children: ReactNode }) {
  const [preferences, setPreferences] = useState<Preferences>(loadPreferences)

  const setPreference = useCallback(<K extends keyof Preferences>(key: K, value: Preferences[K]) => {
    setPreferences(prev => {
      const next = { ...prev, [key]: value }
      localStorage.setItem(STORAGE_KEY, JSON.stringify(next))
      return next
    })
  }, [])

  const resetPreferences = useCallback(() => {
    localStorage.removeItem(STORAGE_KEY)
    setPreferences(DEFAULT_PREFERENCES)
  }, [])

  const value = useMemo<PreferencesContextValue>(
    () => ({ preferences, setPreference, resetPreferences }),
    [preferences, setPreference, resetPreferences],
  )

  return <PreferencesContext.Provider value={value}>{children}</PreferencesContext.Provider>
}

export function usePreferences(): PreferencesContextValue {
  const ctx = useContext(PreferencesContext)
  if (!ctx) throw new Error('usePreferences must be used within PreferencesProvider')
  return ctx
}
