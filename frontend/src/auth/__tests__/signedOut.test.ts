import { describe, it, expect, afterEach } from 'vitest'
import {
  formatLifetime,
  keepPlace,
  ranOutAfter,
  readSignedOutAfter,
  safeReturnPath,
  takeReturnPath,
} from '../signedOut'
import { tokenWith } from './tokens'


const NOW = Date.UTC(2026, 11, 13, 12, 0, 0)
const s = (ms: number) => Math.floor(ms / 1000)

afterEach(() => {
  sessionStorage.clear()
})

describe('the lifetime, in words', () => {
  it.each([
    [60, '60 minutes'],
    [480, '8 hours'],
    [90, '90 minutes'],
    [120, '2 hours'],
    [1440, '24 hours'],
    [30, '30 minutes'],
    [61, '61 minutes'],
  ])('%i minutes reads "%s"', (minutes, words) => {
    expect(formatLifetime(minutes)).toBe(words)
  })

  it('reads a lifetime of one in the singular', () => {
    expect(formatLifetime(1)).toBe('1 minute')
    expect(formatLifetime(2)).toBe('2 minutes')
  })
})

describe('whether a sign-in ran out, from the token itself', () => {
  it("is the token's lifetime, exp - iat, once exp has passed", () => {
    const token = tokenWith({ sub: 'u1', iat: s(NOW) - 3600 - 5, exp: s(NOW) - 5 })
    expect(ranOutAfter(token, NOW)).toBe(60)
  })

  it('reads an eight-hour token as 480 minutes', () => {
    expect(ranOutAfter(tokenWith({ iat: s(NOW) - 8 * 3600, exp: s(NOW) }), NOW)).toBe(480)
  })

  it('is nothing while the token is still good: a 401 for it is not a sign-in running out', () => {
    expect(ranOutAfter(tokenWith({ iat: s(NOW) - 60, exp: s(NOW) + 3540 }), NOW)).toBeNull()
  })

  it.each([
    ['no iat', { exp: s(NOW) - 10 }],
    ['no exp', { iat: s(NOW) - 3600 }],
    ['exp before iat', { iat: s(NOW), exp: s(NOW) - 3600 }],
    ['a lifetime under half a minute', { iat: s(NOW) - 20, exp: s(NOW) - 5 }],
    ['claims that are not numbers', { iat: 'then', exp: 'now' }],
  ])('is nothing with %s: the lifetime is not known', (_name, claims) => {
    expect(ranOutAfter(tokenWith(claims), NOW)).toBeNull()
  })

  it.each([['not a token'], ['a.%%%.b'], ['']])('is nothing for %j', token => {
    expect(ranOutAfter(token, NOW)).toBeNull()
  })

  it('reads a payload with base64url characters', () => {
    // "~~~" and "???" encode to base64 with + and /, written - and _ in a JWT
    const token = tokenWith({ username: '~~~???', iat: s(NOW) - 3600, exp: s(NOW) - 1 })
    expect(token.split('.')[1]).toMatch(/[-_]/)
    expect(ranOutAfter(token, NOW)).toBe(60)
  })
})

describe('the page to go back to', () => {
  it('keeps a deep link with its query and hash', () => {
    expect(safeReturnPath('/slos/checkout-latency?window=7d&tab=burn#history')).toBe(
      '/slos/checkout-latency?window=7d&tab=burn#history',
    )
  })

  it('keeps an encoded query as it is', () => {
    expect(safeReturnPath('/traces?q=service%3Dcheckout%20slow')).toBe('/traces?q=service%3Dcheckout%20slow')
  })

  it.each([
    ['an outside URL', 'https://evil.example/slos'],
    ['an outside URL, upper case', 'HTTPS://evil.example'],
    ['this origin written as a full URL', 'http://localhost:3000/slos'],
    ['a protocol-relative URL', '//evil.example'],
    ['a protocol-relative URL, three slashes', '///evil.example'],
    ['a backslash after the slash', '/\\evil.example'],
    ['two backslashes', '\\\\evil.example'],
    ['javascript:', 'javascript:alert(1)'],
    ['JavaScript:', 'JavaScript:alert(1)'],
    ['data:', 'data:text/html,hi'],
    ['a path with no leading slash', 'slos'],
    ['an encoded protocol-relative URL', '%2F%2Fevil.example'],
    ['encoded slashes after the slash', '/%2F%2Fevil.example'],
    ['an encoded second slash', '/%2Fevil.example'],
    ['an encoded backslash', '/%5Cevil.example'],
    ['a double-encoded second slash', '/%252Fevil.example'],
    ['a triple-encoded second slash', '/%25252Fevil.example'],
    ['an encoded javascript:', 'javascript%3Aalert(1)'],
    ['a tab between the slashes', '/\t/evil.example'],
    ['an encoded tab between the slashes', '/%09/evil.example'],
    ['a newline between the slashes', '/\n/evil.example'],
    ['a leading space', ' /slos'],
    ['encoding that does not decode', '/slos%E0%A4%A'],
    ['the sign-in page', '/login'],
    ['the sign-in page with a query', '/login?next=/slos'],
    ['the sign-in page with a trailing slash', '/login/'],
    ['the sign-up page', '/signup'],
    ['the sign-in page in capitals', '/LOGIN'],
    ['the sign-in page, capitalised', '/Login'],
    ['the sign-in page with an encoded letter', '/%6Cogin'],
    ['a dot segment before two slashes', '/.//evil.example'],
    ['a parent segment before two slashes', '/a/..//evil.example'],
    ['an encoded dot segment before two slashes', '/%2e//evil.example'],
    ['a dot segment before a backslash', '/./\\evil.example'],
    ['nothing', ''],
  ])('is none for %s', (_name, raw) => {
    expect(safeReturnPath(raw)).toBeNull()
  })

  it.each([[null], [undefined], [42], [{ path: '/slos' }]])('is none for %j', raw => {
    expect(safeReturnPath(raw)).toBeNull()
  })
})

describe('keeping the place when a sign-in ends', () => {
  it('keeps the lifetime and the page when the token ran out', () => {
    keepPlace(tokenWith({ iat: s(NOW) - 3600, exp: s(NOW) - 1 }), '/slos/x?a=1#b', NOW)
    expect(readSignedOutAfter()).toBe(60)
    expect(takeReturnPath()).toBe('/slos/x?a=1#b')
  })

  it('keeps the page but says nothing when the token had not run out', () => {
    keepPlace(tokenWith({ iat: s(NOW) - 60, exp: s(NOW) + 3540 }), '/slos/x', NOW)
    expect(readSignedOutAfter()).toBeNull()
    expect(takeReturnPath()).toBe('/slos/x')
  })

  it('keeps nothing when no sign-in was held', () => {
    keepPlace(null, '/slos/x', NOW)
    expect(readSignedOutAfter()).toBeNull()
    expect(takeReturnPath()).toBeNull()
  })

  it('keeps no page it would not go back to', () => {
    keepPlace(tokenWith({ iat: s(NOW) - 3600, exp: s(NOW) - 1 }), '/login', NOW)
    expect(readSignedOutAfter()).toBe(60)
    expect(takeReturnPath()).toBeNull()
  })

  it('goes back once: the page is forgotten when it is taken', () => {
    keepPlace(tokenWith({ iat: s(NOW) - 3600, exp: s(NOW) - 1 }), '/slos', NOW)
    expect(takeReturnPath()).toBe('/slos')
    expect(takeReturnPath()).toBeNull()
  })

  it('checks a kept page again when it is taken', () => {
    sessionStorage.setItem('agenttel_return_to', '//evil.example')
    expect(takeReturnPath()).toBeNull()
  })

  it.each([['0'], ['-60'], ['sixty'], ['1.5']])('reads no lifetime from a kept %j', kept => {
    sessionStorage.setItem('agenttel_signed_out_after', kept)
    expect(readSignedOutAfter()).toBeNull()
  })
})
