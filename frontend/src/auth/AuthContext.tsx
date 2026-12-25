import { createContext, startTransition, useCallback, useEffect, useMemo, useState, type ReactNode } from 'react'
import { useNavigate, useLocation } from 'react-router-dom'
import { sendHeld } from '../components/decisions/held'
import { currentPage, forgetPlace, keepPlace, ranOutAfter, takeReturnPath } from './signedOut'

const TOKEN_KEY = 'agenttel_token'

/** What sign-up says when the server gives no sentence of its own, or can't be reached. */
export const SIGNUP_FAILED = "Couldn't create your account. Try again."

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
  signupEnabled: boolean  // public sign-up (SIGNUP_ENABLED, off by default)
  /** The public read-only demo: every write is refused, and actions explain why. */
  readOnlyDemo: boolean
  /** Where "Run it yourself in a few minutes" goes; null for the default. */
  quickstartUrl: string | null
  /** The install has yet to see a span (and isn't a read-only demo); false when the server can't tell. */
  firstRun: boolean
  login: (username: string, password: string) => Promise<void>
  signup: (name: string, email: string, password: string, team: string) => Promise<void>
  logout: () => void
  /** Keep signing in with this token: changing the password ends every sign-in made before, this one included. */
  replaceToken: (accessToken: string) => void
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
      // The sign-in ran out while the app was closed: the sign-in page says so, and signing in comes back here
      keepPlace(stored, location.pathname + location.search + location.hash)
      localStorage.removeItem(TOKEN_KEY)
      return null
    }
    return stored
  })
  const [authEnabled, setAuthEnabled] = useState<boolean | null>(null)
  const [signupEnabled, setSignupEnabled] = useState(false)
  const [readOnlyDemo, setReadOnlyDemo] = useState(false)
  const [quickstartUrl, setQuickstartUrl] = useState<string | null>(null)
  const [firstRun, setFirstRun] = useState(false)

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
          setFirstRun(body.data?.first_run ?? false)
        }
      })
      .catch(() => {
        if (!cancelled) setAuthEnabled(false)
      })
    return () => { cancelled = true }
  }, [])

  // Another tab dropped the shared token after its own request was refused: if this tab's sign-in ran out too, this
  // tab's sign-in page says so, and signing in comes back to this page. A sign-in in another tab ends that
  useEffect(() => {
    if (!token) return
    const onStorage = (event: StorageEvent) => {
      if (event.key !== null && event.key !== TOKEN_KEY) return
      const stored = localStorage.getItem(TOKEN_KEY)
      if (stored === null) {
        if (ranOutAfter(token) !== null) keepPlace(token, currentPage())
      } else if (stored !== token) {
        forgetPlace()
      }
    }
    window.addEventListener('storage', onStorage)
    return () => window.removeEventListener('storage', onStorage)
  }, [token])

  // Redirect to /login if auth is enabled and user is not authenticated
  useEffect(() => {
    if (authEnabled === null) return  // still loading
    if (!authEnabled) return  // auth disabled, skip
    if (isAuthenticated) return
    // The public read-only demo: a visitor without an account reads everything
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
      const body = await res.json().catch(() => null)
      // The server's own sentence when it sends one: a 422's detail is a list, never "[object Object]"
      const detail: unknown = body?.detail
      throw new Error(typeof detail === 'string' && detail ? detail : 'Login failed')
    }
    const data = await res.json().catch(() => null)
    const accessToken: unknown = data?.access_token
    if (typeof accessToken !== 'string' || !accessToken) throw new Error('Login failed')
    localStorage.setItem(TOKEN_KEY, accessToken)
    // Back to the page a login that ended was on, if it's one of this app's. The router changes the page in a
    // transition: the token lands in the same one, or the sign-in page's own redirect to "/" would win
    const target = takeReturnPath() ?? '/'
    startTransition(() => {
      setToken(accessToken)
      navigate(target, { replace: true })
    })
  }, [navigate])

  const signup = useCallback(async (name: string, email: string, password: string, team: string) => {
    let res: Response
    try {
      res = await fetch('/api/auth/signup', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        // The API still calls the team name company_name
        body: JSON.stringify({ name, email, password, company_name: team }),
      })
    } catch {
      throw new Error(SIGNUP_FAILED)
    }
    if (!res.ok) {
      const body = await res.json().catch(() => null)
      // The server's own sentence when it sends one. A 422's detail is a list of field errors,
      // which would read "[object Object]"
      const detail: unknown = body?.detail
      throw new Error(typeof detail === 'string' && detail ? detail : SIGNUP_FAILED)
    }
    // A 2xx that isn't the server's (a proxy's HTML page) or has no token signs nobody in
    const data = await res.json().catch(() => null)
    const accessToken: unknown = data?.access_token
    if (typeof accessToken !== 'string' || !accessToken) throw new Error(SIGNUP_FAILED)
    forgetPlace()
    localStorage.setItem(TOKEN_KEY, accessToken)
    setToken(accessToken)
  }, [])

  const replaceToken = useCallback((accessToken: string) => {
    localStorage.setItem(TOKEN_KEY, accessToken)
    setToken(accessToken)
  }, [])

  const logout = useCallback(() => {
    // Decisions still inside their Undo window go now, while the token still works:
    // their first requests start before it's cleared
    void sendHeld()
    // Signing out isn't a sign-in running out: the sign-in page says nothing, and keeps no page to go back to
    forgetPlace()
    localStorage.removeItem(TOKEN_KEY)
    setToken(null)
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
    firstRun,
    login,
    signup,
    logout,
    replaceToken,
  }), [user, token, isAuthenticated, authEnabled, signupEnabled, readOnlyDemo, quickstartUrl, firstRun, login, signup, logout, replaceToken])

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}
