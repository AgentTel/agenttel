import { matchRoutes } from 'react-router-dom'
import { extensions } from '@extensions'
import { CORE_ROUTES } from '../routes'

/**
 * Whether this build has a page at an in-app link: one of core's own (routes.tsx) or one an
 * installed extension registered. A link the server sends, a notification's say, can name a
 * page only an extension serves; the UI follows it only when this build has that page.
 *
 *   '/slos/abc'          ──▶ true, core's
 *   '/incidents/abc'     ──▶ true only with an extension that registered /incidents/:id
 *   '', 'https://…'      ──▶ false: not an in-app path
 */
export function servesPath(link: string | null | undefined): boolean {
  if (!link || !link.startsWith('/') || link.startsWith('//')) return false
  const pathname = link.split(/[?#]/, 1)[0] ?? ''
  const routes = [...CORE_ROUTES, ...extensions.routes].map(({ path }) => ({ path }))
  return matchRoutes(routes, pathname) !== null
}
