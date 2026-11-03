import { describe, expect, it, vi } from 'vitest'

// A build with one extension page: the answer comes from core's routes and the registry's.
vi.mock('@extensions', () => ({ extensions: { routes: [{ path: '/runbooks/:runbookId', element: null }] } }))

import { servesPath } from '../served-paths'

describe('servesPath', () => {
  it.each(['/', '/slos', '/slos/s1', '/services/checkout', '/agents/slo-agent', '/approvals', '/settings/usage?tab=1', '/traces/t1#span'])(
    "core's page %s",
    link => expect(servesPath(link)).toBe(true),
  )

  it("an installed extension's page", () => {
    expect(servesPath('/runbooks/r1')).toBe(true)
  })

  it.each(['/incidents/i1', '/incidents', '/runbooks', '/slos/s1/no-such-tab'])('no page here: %s', link => {
    expect(servesPath(link)).toBe(false)
  })

  it.each(['', null, undefined, 'slos', 'https://example.com/slos', '//example.com/slos'])('not an in-app path: %s', link => {
    expect(servesPath(link)).toBe(false)
  })
})
