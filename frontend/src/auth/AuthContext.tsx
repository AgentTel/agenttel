import { createContext, useCallback, useEffect, useMemo, useState, type ReactNode } from 'react'
import { useNavigate, useLocation } from 'react-router-dom'
import { sendHeld } from '../components/decisions/held'

const TOKEN_KEY = 'agenttel_token'
const ONBOARDED_KEY = 'agenttel_onboarded'

export interface AuthUser {
  id: string
  username: string
  role: string
  tenant_id: string
}

export interface AuthContextValue {
  user: AuthUser | null
  token: string | null
  isAuthenticated: boolean
  authEnabled: boolean | null  // null = still loading
  signupEnabled: boolean  // public sign-up (off on self-hosted installs)
  /** The public read-only demo (#242): every write is refused, and actions explain why. */
  readOnlyDemo: boolean
  /** Where "Run it yourself in 5 minutes" goes; null for the default. */
  quickstartUrl: string | null
  login: (username: string, password: string) => Promise<void>
  signup: (name: string, email: string, password: string, company: string) => Promise<{ isNewSignup: boolean }>
  logout: () => void
  needsOnboarding: boolean
  completeOnboarding: () => void
}

export const AuthContext = createContext<AuthContextValue | null>(null)

function decodeJwtPayload(token: string): AuthUser | null {
  try {
    const parts = token.split('.')
    if (parts.length < 2) return null
    const payload = JSON.parse(atob(parts[1]!))
    return {
      id: payload.sub,
      username: payload.username,
      role: payload.role,
      tenant_id: payload.tid || 'default',
    }
  } catch {
    return null
  }
}

function isTokenExpired(token: string): boolean {
  try {
    const parts = token.split('.')
    if (parts.length < 2) return true
    const payload = JSON.parse(atob(parts[1]!))
    if (!payload.exp) return false
    return Date.now() >= payload.exp * 1000
  } catch {
    return true
  }
}

const PUBLIC_PATHS = ['/login', '/signup', '/']

export function AuthProvider({ children }: { children: ReactNode }) {
  const navigate = useNavigate()
  const location = useLocation()

  const [token, setToken] = useState<string | null>(() => {
    const stored = localStorage.getItem(TOKEN_KEY)
    if (stored && isTokenExpired(stored)) {
      localStorage.removeItem(TOKEN_KEY)
      return null
    }
    return stored
  })
  const [authEnabled, setAuthEnabled] = useState<boolean | null>(null)
  const [signupEnabled, setSignupEnabled] = useState(false)
  const [readOnlyDemo, setReadOnlyDemo] = useState(false)
  const [quickstartUrl, setQuickstartUrl] = useState<string | null>(null)
  const [needsOnboarding, setNeedsOnboarding] = useState(false)

  const user = useMemo(() => (token ? decodeJwtPayload(token) : null), [token])
  const isAuthenticated = user !== null

  // Check auth status on mount
  useEffect(() => {
    let cancelled = false
    fetch('/api/auth/status')
      .then(r => r.json())
      .then(body => {
        if (!cancelled) {
          setAuthEnabled(body.data?.auth_enabled ?? false)
          setSignupEnabled(body.data?.signup_enabled ?? false)
          setReadOnlyDemo(body.data?.read_only_demo ?? false)
          setQuickstartUrl(body.data?.quickstart_url ?? null)
        }
      })
      .catch(() => {
        if (!cancelled) setAuthEnabled(false)
      })
    return () => { cancelled = true }
  }, [])

  // Redirect to /login if auth is enabled and user is not authenticated
  useEffect(() => {
    if (authEnabled === null) return  // still loading
    if (!authEnabled) return  // auth disabled, skip
    if (isAuthenticated) return
    // The public read-only demo (#242): a visitor without an account reads everything
    // as a viewer, so there's no sign-in to send them to
    if (readOnlyDemo) return
    if (PUBLIC_PATHS.includes(location.pathname)) return
    navigate('/login', { replace: true })
  }, [authEnabled, isAuthenticated, readOnlyDemo, location.pathname, navigate])

  const login = useCallback(async (username: string, password: string) => {
    const res = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password }),
    })
    if (!res.ok) {
      const body = await res.json().catch(() => ({}))
      throw new Error(body.detail || 'Login failed')
    }
    const data = await res.json()
    const accessToken = data.access_token
    localStorage.setItem(TOKEN_KEY, accessToken)
    setToken(accessToken)
    navigate('/', { replace: true })
  }, [navigate])

  const signup = useCallback(async (name: string, email: string, password: string, company: string) => {
    const res = await fetch('/api/auth/signup', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, email, password, company_name: company }),
    })
    if (!res.ok) {
      const body = await res.json().catch(() => ({}))
      throw new Error(body.detail || 'Signup failed')
    }
    const data = await res.json()
    const accessToken = data.access_token
    localStorage.setItem(TOKEN_KEY, accessToken)
    setToken(accessToken)
    setNeedsOnboarding(true)
    return { isNewSignup: true }
  }, [])

  const logout = useCallback(() => {
    // Decisions still inside their Undo window go now, while the token still works:
    // their first requests start before it's cleared
    void sendHeld()
    localStorage.removeItem(TOKEN_KEY)
    localStorage.removeItem(ONBOARDED_KEY)
    setToken(null)
    setNeedsOnboarding(false)
    navigate('/', { replace: true })
  }, [navigate])

  const completeOnboarding = useCallback(() => {
    localStorage.setItem(ONBOARDED_KEY, 'true')
    setNeedsOnboarding(false)
    navigate('/', { replace: true })
  }, [navigate])

  const value = useMemo<AuthContextValue>(() => ({
    user,
    token,
    isAuthenticated,
    authEnabled,
    signupEnabled,
    readOnlyDemo,
    quickstartUrl,
    login,
    signup,
    logout,
    needsOnboarding,
    completeOnboarding,
  }), [user, token, isAuthenticated, authEnabled, signupEnabled, readOnlyDemo, quickstartUrl, login, signup, logout, needsOnboarding, completeOnboarding])

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}
