/**
 * A sign-in that ran out: the sign-in page says so, and signing in again goes back to the page the person was on.
 *
 *   a login ends, not by Sign out ───▶ keepPlace(token, page): the page, and the token's lifetime if its exp has passed
 *   the sign-in page opens ──────────▶ readSignedOutAfter(), then clearSignedOutAfter(): told once, not after a reload
 *   signing in ──────────────────────▶ takeReturnPath(): the kept page if it's one of this app's, else none ("/")
 *   Sign out ────────────────────────▶ forgetPlace(): nothing told, nothing kept
 *
 * "Ran out" is read from the token itself, never from a 401: a token refused before its exp (a new signing key, a
 * removed or deactivated account) keeps the page but tells nothing. Both are kept in this tab's session storage,
 * not in the URL, so a link can't make the sign-in page say it, or choose where signing in lands; the kept page is
 * checked again when it's taken.
 */

const SIGNED_OUT_AFTER_KEY = 'agenttel_signed_out_after'
const RETURN_KEY = 'agenttel_return_to'
/** Never a page to go back to: signing in from it would only come back here. */
const SIGN_IN_PAGES = new Set(['/login', '/signup'])

/** The token's claims, read without checking its signature: only the server decides whether it's good. */
function claimsOf(token: string): Record<string, unknown> | null {
  try {
    const part = token.split('.')[1]
    if (!part) return null
    const base64 = part.replace(/-/g, '+').replace(/_/g, '/')
    const claims: unknown = JSON.parse(atob(base64.padEnd(base64.length + ((4 - (base64.length % 4)) % 4), '=')))
    return claims && typeof claims === 'object' ? (claims as Record<string, unknown>) : null
  } catch {
    return null
  }
}

/**
 * The token's lifetime in minutes (exp - iat) when its exp has passed; null while it's still good, or when its
 * lifetime can't be read (no iat, or under half a minute).
 */
export function ranOutAfter(token: string, now: number = Date.now()): number | null {
  const claims = claimsOf(token)
  const exp = claims?.exp
  const iat = claims?.iat
  if (typeof exp !== 'number' || typeof iat !== 'number' || !Number.isFinite(exp) || !Number.isFinite(iat)) return null
  if (now < exp * 1000) return null
  const minutes = Math.round((exp - iat) / 60)
  return minutes >= 1 ? minutes : null
}

/** `count` of `unit`, in the singular for one ("1 minute") and the plural otherwise ("2 minutes"). */
function countOf(count: number, unit: 'minute' | 'hour'): string {
  return `${count} ${unit}${count === 1 ? '' : 's'}`
}

/**
 * A lifetime in words: whole hours past 60 minutes in hours ("8 hours"), anything else in minutes ("60 minutes",
 * "1 minute").
 */
export function formatLifetime(minutes: number): string {
  return minutes > 60 && minutes % 60 === 0 ? countOf(minutes / 60, 'hour') : countOf(minutes, 'minute')
}

/** A path that is plainly this origin's: one "/" first, never "//" or "/\", nothing a URL parser would drop. */
function isPlainPath(text: string): boolean {
  if (!text.startsWith('/') || text[1] === '/' || text[1] === '\\') return false
  // A tab or a newline is dropped by the URL parser: "/<tab>/host" would read as "//host"
  for (let i = 0; i < text.length; i++) {
    const code = text.charCodeAt(i)
    if (code < 0x20 || code === 0x7f) return false
  }
  return true
}

/**
 * `raw` as a page of this app to go back to: a same-origin path with its query and hash, or null. It must be a
 * plain path as written, after each round of decoding (an encoding that doesn't decode is refused) and once the
 * URL parser has resolved it, resolve to this origin, and not be the sign-in or sign-up page.
 */
export function safeReturnPath(raw: unknown): string | null {
  if (typeof raw !== 'string' || raw.length > 2048) return null
  let text = raw
  for (let round = 0; ; round++) {
    if (!isPlainPath(text)) return null
    let decoded: string
    try {
      decoded = decodeURIComponent(text)
    } catch {
      return null
    }
    if (decoded === text) break
    if (round === 3) return null
    text = decoded
  }
  const origin = window.location.origin
  let url: URL
  try {
    url = new URL(raw, origin)
  } catch {
    return null
  }
  if (url.origin !== origin) return null
  // The parser resolves dot segments: "/.//host" comes out as "//host", which the browser reads as another origin
  if (!isPlainPath(url.pathname)) return null
  if (isSignInPage(url.pathname)) return null
  return `${url.pathname}${url.search}${url.hash}`
}

/** The sign-in or sign-up page, as the router matches it: in any case, encoded or not, with or without a final "/". */
function isSignInPage(pathname: string): boolean {
  let path: string
  try {
    path = decodeURIComponent(pathname)
  } catch {
    return true
  }
  return SIGN_IN_PAGES.has(path.replace(/\/+$/, '').toLowerCase())
}

function storage(): Storage | null {
  try {
    return window.sessionStorage
  } catch {
    return null
  }
}

/**
 * A login ended without the person signing out: keep `page` to go back to, and the token's lifetime if it ran out.
 * Nothing is kept when no token was held.
 */
export function keepPlace(token: string | null, page: string, now: number = Date.now()): void {
  const store = storage()
  if (!token || !store) return
  const after = ranOutAfter(token, now)
  if (after === null) store.removeItem(SIGNED_OUT_AFTER_KEY)
  else store.setItem(SIGNED_OUT_AFTER_KEY, String(after))
  const path = safeReturnPath(page)
  if (path === null) store.removeItem(RETURN_KEY)
  else store.setItem(RETURN_KEY, path)
}

/** The lifetime, in minutes, of the sign-in that ran out in this tab; null if none did. */
export function readSignedOutAfter(): number | null {
  const kept = storage()?.getItem(SIGNED_OUT_AFTER_KEY)
  if (!kept || !/^[1-9][0-9]*$/.test(kept)) return null
  return Number(kept)
}

export function clearSignedOutAfter(): void {
  storage()?.removeItem(SIGNED_OUT_AFTER_KEY)
}

/** The page to go back to after signing in, if one was kept and it's this app's; it's forgotten either way. */
export function takeReturnPath(): string | null {
  const store = storage()
  const kept = store?.getItem(RETURN_KEY)
  store?.removeItem(RETURN_KEY)
  store?.removeItem(SIGNED_OUT_AFTER_KEY)
  return safeReturnPath(kept)
}

/** A sign-out or a new sign-in: nothing from an earlier login is told or kept. */
export function forgetPlace(): void {
  storage()?.removeItem(RETURN_KEY)
  storage()?.removeItem(SIGNED_OUT_AFTER_KEY)
}

/** The page the browser is on, with its query and hash. */
export function currentPage(): string {
  const { pathname, search, hash } = window.location
  return `${pathname ?? ''}${search ?? ''}${hash ?? ''}`
}
