import { useState, type FormEvent } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { useAuth } from '../auth/useAuth'

const PERSONAL_DOMAINS = ['gmail.com', 'yahoo.com', 'hotmail.com', 'outlook.com', 'aol.com', 'icloud.com']

function getPasswordStrength(pw: string): { label: string; level: number; color: string } {
  if (pw.length === 0) return { label: '', level: 0, color: '' }
  if (pw.length < 8) return { label: 'Weak', level: 1, color: 'bg-red-500' }

  const hasUpper = /[A-Z]/.test(pw)
  const hasLower = /[a-z]/.test(pw)
  const hasNumber = /[0-9]/.test(pw)
  const hasSymbol = /[^A-Za-z0-9]/.test(pw)

  if (pw.length >= 12 && hasUpper && hasLower && hasNumber && hasSymbol) {
    return { label: 'Strong', level: 4, color: 'bg-emerald-500' }
  }
  if (hasUpper && hasLower && hasNumber) {
    return { label: 'Good', level: 3, color: 'bg-green-500' }
  }
  return { label: 'Fair', level: 2, color: 'bg-amber-500' }
}

function isPersonalEmail(email: string): boolean {
  const domain = email.split('@')[1]?.toLowerCase()
  return domain ? PERSONAL_DOMAINS.includes(domain) : false
}

function isValidEmail(email: string): boolean {
  return /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)
}

export function Signup() {
  const { signupEnabled } = useAuth()
  return signupEnabled ? <SignupForm /> : <SignupClosed />
}

/** Self-hosted installs: teammates are added by an admin, not by signing up. */
function SignupClosed() {
  return (
    <div className="min-h-screen bg-[var(--color-bg-secondary)] flex items-center justify-center px-4">
      <div className="w-full max-w-sm bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-[var(--color-card-border)] p-6 text-center">
        <h1 className="text-lg font-semibold text-[var(--color-text-primary)]">Sign-up is off</h1>
        <p className="text-sm text-[var(--color-text-secondary)] mt-2">
          This AgentTel server doesn't take sign-ups. Ask your admin to add you in Settings → Team.
        </p>
        <Link to="/login" className="inline-block mt-4 text-sm text-primary-600 hover:text-primary-700 font-medium">
          Back to sign in
        </Link>
      </div>
    </div>
  )
}

function SignupForm() {
  const { signup } = useAuth()
  const navigate = useNavigate()
  const [name, setName] = useState('')
  const [email, setEmail] = useState('')
  const [password, setPassword] = useState('')
  const [company, setCompany] = useState('')
  const [termsAccepted, setTermsAccepted] = useState(false)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(false)
  const [emailTouched, setEmailTouched] = useState(false)
  const [passwordTouched, setPasswordTouched] = useState(false)

  const strength = getPasswordStrength(password)
  const showEmailHint = emailTouched && email.includes('@') && isPersonalEmail(email)
  const emailError = emailTouched && email.length > 0 && !isValidEmail(email)
    ? 'Please enter a valid email address'
    : null
  const passwordError = passwordTouched && password.length > 0 && password.length < 8
    ? 'Password must be at least 8 characters'
    : null

  const canSubmit = !loading && !!name && !!email && !!password && !!company
    && termsAccepted && !emailError && password.length >= 8

  const handleSubmit = async (e: FormEvent) => {
    e.preventDefault()
    if (!termsAccepted) return
    setError('')
    setLoading(true)
    try {
      await signup(name, email, password, company)
      // Home's setup checklist takes a new account from here: its key, the snippet, the first span
      navigate('/', { replace: true })
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Signup failed')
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
          <h1 className="text-xl font-semibold text-[var(--color-text-primary)]">Create your account</h1>
          <p className="text-sm text-[var(--color-text-secondary)] mt-1">Start monitoring with AI agents</p>
        </div>

        {/* Form */}
        <form onSubmit={handleSubmit} className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-[var(--color-card-border)] shadow-card p-6 space-y-4">
          {error && (
            <div className="bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-md px-4 py-3 text-sm text-red-700 dark:text-red-400" role="alert">
              {error}
            </div>
          )}

          <div>
            <label htmlFor="name" className="block text-sm font-medium text-[var(--color-text-secondary)] mb-1">
              Full name
            </label>
            <input
              id="name"
              type="text"
              value={name}
              onChange={e => setName(e.target.value)}
              required
              autoFocus
              autoComplete="name"
              aria-label="Full name"
              className="w-full px-3 py-2 text-sm text-[var(--color-text-primary)] bg-[var(--color-bg-primary)] border border-[var(--color-border-primary)] rounded-md focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-primary-500 placeholder-[var(--color-text-tertiary)]"
              placeholder="Jane Smith"
            />
          </div>

          <div>
            <label htmlFor="email" className="block text-sm font-medium text-[var(--color-text-secondary)] mb-1">
              Work email
            </label>
            <input
              id="email"
              type="email"
              value={email}
              onChange={e => setEmail(e.target.value)}
              onBlur={() => setEmailTouched(true)}
              required
              autoComplete="email"
              aria-label="Work email"
              aria-invalid={!!emailError}
              className={`w-full px-3 py-2 text-sm text-[var(--color-text-primary)] bg-[var(--color-bg-primary)] border rounded-md focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-primary-500 placeholder-[var(--color-text-tertiary)] ${
                emailError ? 'border-red-400 dark:border-red-600' : 'border-[var(--color-border-primary)]'
              }`}
              placeholder="jane@company.com"
            />
            {emailError && (
              <p className="text-xs text-red-600 dark:text-red-400 mt-1">{emailError}</p>
            )}
            {showEmailHint && !emailError && (
              <p className="text-xs text-amber-600 dark:text-amber-400 mt-1">Please use a work email</p>
            )}
          </div>

          <div>
            <label htmlFor="password" className="block text-sm font-medium text-[var(--color-text-secondary)] mb-1">
              Password
            </label>
            <input
              id="password"
              type="password"
              value={password}
              onChange={e => setPassword(e.target.value)}
              onBlur={() => setPasswordTouched(true)}
              required
              minLength={8}
              autoComplete="new-password"
              aria-label="Password"
              aria-invalid={!!passwordError}
              className={`w-full px-3 py-2 text-sm text-[var(--color-text-primary)] bg-[var(--color-bg-primary)] border rounded-md focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-primary-500 placeholder-[var(--color-text-tertiary)] ${
                passwordError ? 'border-red-400 dark:border-red-600' : 'border-[var(--color-border-primary)]'
              }`}
              placeholder="Min. 8 characters"
            />
            {passwordError && (
              <p className="text-xs text-red-600 dark:text-red-400 mt-1">{passwordError}</p>
            )}
            {password.length > 0 && !passwordError && (
              <div className="mt-2">
                <div className="flex gap-1" aria-label={`Password strength: ${strength.label}`}>
                  {[1, 2, 3, 4].map(i => (
                    <div
                      key={i}
                      className={`h-1 flex-1 rounded-full transition-colors ${
                        i <= strength.level ? strength.color : 'bg-surface-200'
                      }`}
                    />
                  ))}
                </div>
                <p className={`text-xs mt-1 ${
                  strength.level <= 1 ? 'text-red-600'
                    : strength.level === 2 ? 'text-amber-600'
                    : 'text-green-600'
                }`}>
                  {strength.label}
                </p>
              </div>
            )}
          </div>

          <div>
            <label htmlFor="company" className="block text-sm font-medium text-[var(--color-text-secondary)] mb-1">
              Company name
            </label>
            <input
              id="company"
              type="text"
              value={company}
              onChange={e => setCompany(e.target.value)}
              required
              autoComplete="organization"
              aria-label="Company name"
              className="w-full px-3 py-2 text-sm text-[var(--color-text-primary)] bg-[var(--color-bg-primary)] border border-[var(--color-border-primary)] rounded-md focus:outline-none focus:ring-2 focus:ring-primary-500 focus:border-primary-500 placeholder-[var(--color-text-tertiary)]"
              placeholder="Acme Corp"
            />
          </div>

          {/* Terms & Conditions */}
          <div className="flex items-start gap-2">
            <input
              id="terms"
              type="checkbox"
              checked={termsAccepted}
              onChange={e => setTermsAccepted(e.target.checked)}
              required
              className="h-4 w-4 mt-0.5 rounded border-[var(--color-border-primary)] text-primary-600 focus:ring-primary-500"
            />
            <label htmlFor="terms" className="text-xs text-[var(--color-text-secondary)]">
              I agree to the{' '}
              <span className="text-primary-600 hover:text-primary-700 cursor-pointer">Terms of Service</span>
              {' '}and{' '}
              <span className="text-primary-600 hover:text-primary-700 cursor-pointer">Privacy Policy</span>
            </label>
          </div>

          <button
            type="submit"
            disabled={!canSubmit}
            className="w-full px-4 py-2.5 text-sm font-medium rounded-md bg-primary-600 text-white hover:bg-primary-500 disabled:opacity-40 disabled:cursor-not-allowed transition-colors"
          >
            {loading ? 'Creating account...' : 'Create account'}
          </button>
        </form>

        <p className="text-center text-sm text-[var(--color-text-secondary)] mt-4">
          Already have an account?{' '}
          <Link to="/login" className="text-primary-600 hover:text-primary-700 font-medium">
            Log in
          </Link>
        </p>
      </div>
    </div>
  )
}
