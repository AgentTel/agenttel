/** A token with these claims, its payload in base64url as a JWT's is. The signature isn't read. */
export function tokenWith(claims: Record<string, unknown>): string {
  const b64url = (s: string) => btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
  return `${b64url('{"alg":"HS256","typ":"JWT"}')}.${b64url(JSON.stringify(claims))}.sig`
}

/** A token whose lifetime is `minutes` and that ran out a second ago. */
export function ranOutToken(minutes: number): string {
  const now = Math.floor(Date.now() / 1000)
  return tokenWith({ sub: 'u1', username: 'admin', role: 'admin', tid: 'default', iat: now - minutes * 60 - 1, exp: now - 1 })
}

/** A token good for another 59 minutes. */
export function goodToken(): string {
  const now = Math.floor(Date.now() / 1000)
  return tokenWith({ sub: 'u1', username: 'admin', role: 'admin', tid: 'default', iat: now - 60, exp: now + 3540 })
}
