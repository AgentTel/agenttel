import { useEffect, useState, useRef, type FormEvent } from 'react'
import { Link } from 'react-router-dom'
import { Eye, EyeOff } from 'lucide-react'
import { useAuth } from '../auth/useAuth'
import { isHidden } from '../lib/hidden-features'
import { useDocumentTitle } from '../lib/pageTitle'
import { Banner } from '@/ui/Banner'
import { clearSignedOutAfter, formatLifetime, readSignedOutAfter } from '../auth/signedOut'

export function Login() {
  const { login, signupEnabled, firstRun } = useAuth()
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [showResetHelp, setShowResetHelp] = useState(false)
  const [rememberMe, setRememberMe] = useState(false)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [shaking, setShaking] = useState(false)
  const formRef = useRef<HTMLFormElement>(null)
  // A sign-in that ran out in this tab is told once: a reload, or the next sign-in, doesn't tell it again
  const [signedOutAfter] = useState(readSignedOutAfter)
  useEffect(() => {
    clearSignedOutAfter()
  }, [])
  // The tab says what the page is for: "Sign in · AgentTel"
  useDocumentTitle('Sign in')

  useEffect(() => {
    if (!shaking) return
    const timer = setTimeout(() => setShaking(false), 500)
    return () => clearTimeout(timer)
  }, [shaking])

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    setError('')
    setLoading(true)
    try {
      await login(username, password)
    } catch (err) {
      const message = err instanceof Error ? err.message : 'Login failed'
      setError(message)
      setShaking(true)
    } finally {
      setLoading(false)
    }
  }

  return (
    <div className="min-h-screen bg-[var(--color-bg-secondary)] flex items-center justify-center px-4">
      <div className="w-full max-w-sm">
        {/* Logo */}
        <div className="flex flex-col items-center mb-8">
          <div className="w-12 h-12 rounded-xl bg-primary-600 flex items-center justify-center mb-3">
            <span className="text-white text-lg font-bold">AT</span>
          </div>
          <h1 className="text-xl font-semibold text-[var(--color-text-primary)]">Sign in to AgentTel</h1>
          <p className="text-sm text-[var(--color-text-secondary)] mt-1">AI-powered observability platform</p>
        </div>

        {/* Form */}
        <form
          ref={formRef}
          onSubmit={handleSubmit}
          className={`bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-[var(--color-card-border)] shadow-card p-6 space-y-4 transition-transform ${
            shaking ? 'animate-[shake_0.5s_ease-in-out]' : ''
          }`}
          style={shaking ? { animation: 'shake 0.5s ease-in-out' } : undefined}
        >
          {signedOutAfter !== null && (
            <Banner tone="info" title={`You were signed out after ${formatLifetime(signedOutAfter)}.`}>
              Sign in again to go back to where you were.
            </Banner>
          )}

          {error && (
            <div className="bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-md px-4 py-3 text-sm text-red-700 dark:text-red-400" role="alert">
              {error}
            </div>
          )}

          <div>
            <label htmlFor="username" className="block text-sm font-medium text-[var(--color-text-secondary)] mb-1">
              Email or username
            </label>
            <input
              id="username"
              type="text"
              value={username}
              onChange={e => setUsername(e.target.value)}
              required
              aria-label="Email or username"
              autoFocus
              autoComplete="username"
              className="w-full px-3 py-2 text-sm text-[var(--color-text-primary)] bg-[var(--color-bg-primary)] border border-[var(--color-border-primary)] rounded-md focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-primary-500 placeholder-[var(--color-text-tertiary)]"
              placeholder="Enter your email or username"
            />
          </div>

          {/* "Forgot password?" shows in the label row but comes after the field in the DOM, so Tab reaches
              it after the password (and its show button), before Sign in. Its help follows it in the DOM
              and shows above the field. */}
          <div className="grid grid-cols-[minmax(0,1fr)_auto] items-center">
            <label
              htmlFor="password"
              className="col-start-1 row-start-1 justify-self-start mb-1 block text-sm font-medium text-[var(--color-text-secondary)]"
            >
              Password
            </label>
            <div className="relative col-span-2 row-start-3">
              <input
                id="password"
                type={showPassword ? 'text' : 'password'}
                value={password}
                onChange={e => setPassword(e.target.value)}
                required
                aria-label="Password"
                autoComplete="current-password"
                className="w-full px-3 py-2 pr-10 text-sm text-[var(--color-text-primary)] bg-[var(--color-bg-primary)] border border-[var(--color-border-primary)] rounded-md focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-primary-500 placeholder-[var(--color-text-tertiary)]"
                placeholder="Enter your password"
              />
              <button
                type="button"
                onClick={() => setShowPassword(!showPassword)}
                className="absolute right-2 top-1/2 -translate-y-1/2 text-[var(--color-text-tertiary)] hover:text-[var(--color-text-secondary)]"
                aria-label={showPassword ? 'Hide password' : 'Show password'}
              >
                {showPassword ? (
                  <EyeOff className="w-4 h-4" />
                ) : (
                  <Eye className="w-4 h-4" />
                )}
              </button>
            </div>
            <button
              type="button"
              onClick={() => setShowResetHelp(!showResetHelp)}
              aria-expanded={showResetHelp}
              aria-controls="reset-help"
              className="col-start-2 row-start-1 mb-1 text-xs text-primary-600 hover:text-primary-700"
            >
              Forgot password?
            </button>
            {showResetHelp && (
              <p id="reset-help" className="col-span-2 row-start-2 text-xs text-[var(--color-text-secondary)] mb-2">
                Ask your AgentTel admin to reset it. If you run this server:{' '}
                <code className="text-[11px]">
                  <span className="whitespace-nowrap">docker compose exec backend</span>{' '}
                  <span className="whitespace-nowrap">agenttel reset-password &lt;username&gt;</span>
                </code>
              </p>
            )}
          </div>

          {/* Remember me */}
          {!isHidden('ssoSignIn') && (
            <div className="flex items-center">
              <input
                id="remember-me"
                type="checkbox"
                checked={rememberMe}
                onChange={e => setRememberMe(e.target.checked)}
                className="h-4 w-4 rounded border-[var(--color-border-primary)] text-primary-600 focus:ring-primary-500"
              />
              <label htmlFor="remember-me" className="ml-2 text-sm text-[var(--color-text-secondary)]">
                Remember me
              </label>
            </div>
          )}

          <button
            type="submit"
            disabled={loading || !username || !password}
            className="w-full px-4 py-2.5 text-sm font-medium rounded-md bg-primary-600 text-white hover:bg-primary-500 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
          >
            {loading ? 'Signing in...' : 'Sign in'}
          </button>

          {/* Until the first span, while sign-up is off (SIGNUP_ENABLED, the default): with sign-up on, visitors have their own accounts */}
          {firstRun && !signupEnabled && (
            <Banner tone="info" title="First sign-in?">
              The username is <b className="font-medium text-text">admin</b>; the password is in the backend log:{' '}
              <code className="rounded border border-line bg-surface px-1 font-mono text-xs">docker compose logs backend</code>
            </Banner>
          )}

          {/* SSO Placeholder */}
          {!isHidden('ssoSignIn') && (
            <>
              <div className="relative">
                <div className="absolute inset-0 flex items-center">
                  <div className="w-full border-t border-[var(--color-border-primary)]" />
                </div>
                <div className="relative flex justify-center text-xs">
                  <span className="px-2 bg-[var(--color-card-bg,#ffffff)] text-[var(--color-text-tertiary)]">or</span>
                </div>
              </div>

              <button
                type="button"
                disabled
                className="w-full px-4 py-2.5 text-sm font-medium rounded-md border border-[var(--color-border-primary)] text-[var(--color-text-tertiary)] bg-[var(--color-bg-primary)] cursor-not-allowed transition-colors"
                title="Coming soon"
              >
                Sign in with SSO
              </button>
            </>
          )}
        </form>

        <p className="text-center text-sm text-[var(--color-text-secondary)] mt-4">
          {signupEnabled ? (
            <>
              Don't have an account?{' '}
              <Link to="/signup" className="text-primary-600 hover:text-primary-700 font-medium">
                Sign up
              </Link>
            </>
          ) : (
            'No account yet? Ask your AgentTel admin to add you.'
          )}
        </p>

      </div>

      {/* Shake animation keyframes */}
      <style>{`
        @keyframes shake {
          0%, 100% { transform: translateX(0); }
          15% { transform: translateX(-10px); }
          30% { transform: translateX(10px); }
          45% { transform: translateX(-10px); }
          60% { transform: translateX(10px); }
          75% { transform: translateX(-5px); }
          90% { transform: translateX(5px); }
        }
      `}</style>
    </div>
  )
}
