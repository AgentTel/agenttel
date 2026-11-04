import { describe, it, expect } from 'vitest'
import { extensions } from '@extensions'
import { CORE_ROUTES } from '../../routes'

/**
 * Every in-app link with a literal path must reach a route. The bell's
 * "View all notifications" and the agent pages' "Agents" breadcrumb both went
 * to the 404 page before.
 */
const sources = import.meta.glob('../../**/*.{ts,tsx}', { query: '?raw', import: 'default', eager: true }) as Record<string, string>
const isTest = (path: string) => /__tests__|\.test\.|\/test\/|test-utils/.test(path)

// App.tsx's own routes (sign-in and the like), the signed-in pages' table, and the extensions'
const appSource = sources['../../App.tsx'] ?? ''
const routePaths = [
  ...[...appSource.matchAll(/<Route path="([^"]+)"/g)].map(m => m[1]!),
  ...CORE_ROUTES.map(r => r.path),
  ...extensions.routes.map(r => r.path),
].filter(p => p !== '*' && p !== '/*')

const reaches = (target: string) =>
  routePaths.some(route => new RegExp(`^${route.replace(/:[^/]+/g, '[^/]+')}$`).test(target))

describe('no dead in-app links', () => {
  it('found the routes', () => {
    expect(routePaths).toContain('/slos/:sloId')
  })

  it('links only to paths that have a route', () => {
    const dead: string[] = []
    for (const [path, code] of Object.entries(sources)) {
      if (isTest(path)) continue
      const targets = [
        ...code.matchAll(/navigate\('(\/[\w/-]*)'\)/g),
        ...code.matchAll(/\bto="(\/[\w/-]*)"/g),
      ].map(m => m[1]!)
      for (const target of targets) if (!reaches(target)) dead.push(`${path} → ${target}`)
    }
    expect(dead).toEqual([])
  })
})
