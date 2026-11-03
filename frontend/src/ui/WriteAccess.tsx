import { createContext, useContext, useMemo, type ReactNode } from 'react'

/**
 * Who can change things (design system, read-only; #242). One rule for anyone who
 * can't: actions stay visible and clickable, and a click explains instead of acting.
 * The public live demo and a viewer on an ordinary install differ only in the words.
 * Reading stays open: evidence, charts, tabs and the time control all work.
 */
export type ReadOnlyReason = 'demo' | 'viewer' | 'admin' | 'platform' | 'needs_operation'

/** What an action needs: most need an operator; settings that affect everyone need an admin. */
export type WriteLevel = 'operator' | 'admin'

export interface WriteAccess {
  /** Whether an action at this level does anything for this person, and if not, why. */
  check: (level?: WriteLevel) => { allowed: true } | { allowed: false; reason: ReadOnlyReason }
  /** "Run it yourself in a few minutes": the server's quickstart link, or the README's. */
  quickstartUrl: string
}

export const DEFAULT_QUICKSTART_URL = 'https://github.com/AgentTel/agenttel#quickstart'

export interface WriteAccessInput {
  /** The server runs as the public read-only demo (GET /api/auth/status read_only_demo). */
  readOnlyDemo: boolean
  /** The signed-in role (admin, operator, viewer); null without sign-in, which can do everything. */
  role: string | null
  quickstartUrl?: string | null
}

export function writeAccess({ readOnlyDemo, role, quickstartUrl }: WriteAccessInput): WriteAccess {
  return {
    quickstartUrl: quickstartUrl || DEFAULT_QUICKSTART_URL,
    check: (level = 'operator') => {
      if (readOnlyDemo) return { allowed: false, reason: 'demo' }
      // Becoming an operator wouldn't help with an admin's action, so a viewer gets the same words.
      if (level === 'admin' && (role === 'operator' || role === 'viewer')) return { allowed: false, reason: 'admin' }
      if (role === 'viewer') return { allowed: false, reason: 'viewer' }
      return { allowed: true }
    },
  }
}

const FULL_ACCESS = writeAccess({ readOnlyDemo: false, role: null })
const WriteAccessContext = createContext<WriteAccess>(FULL_ACCESS)

/** Without a provider everything is allowed: the server refuses writes anyway (403). */
export function WriteAccessProvider({ children, ...input }: WriteAccessInput & { children: ReactNode }) {
  const { readOnlyDemo, role, quickstartUrl } = input
  const value = useMemo(() => writeAccess({ readOnlyDemo, role, quickstartUrl }), [readOnlyDemo, role, quickstartUrl])
  return <WriteAccessContext.Provider value={value}>{children}</WriteAccessContext.Provider>
}

export function useWriteAccess(): WriteAccess {
  return useContext(WriteAccessContext)
}

/** The sentence after "<action> isn't available." */
export const READ_ONLY_TEXT: Record<ReadOnlyReason, string> = {
  demo: 'This is a read-only demo.',
  viewer: 'You have view-only access. Ask an admin to make you an operator.',
  admin: 'Only an admin can change this.',
  platform: 'Only the platform admin can change this.',
  needs_operation: 'This SLO needs an operation.',
}
