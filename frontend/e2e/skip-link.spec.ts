import { test, expect, type Page, type Route } from '@playwright/test'

// Skip to content (WCAG 2.4.1 Bypass Blocks) and each tab's title (WCAG 2.4.2 Page Titled) in a real browser, which
// draws the link and moves focus as jsdom can't. The API is answered here (page.route), so no backend runs: sign-in
// is off, as /api/auth/status says, unless a test turns it on.

const slo = {
  id: 'slo-1',
  name: 'storefront-products-availability',
  service_name: 'storefront',
  operation_name: 'GET /products',
  slo_type: 'availability',
  target: 0.999,
  objective: 0.999,
  threshold_ms: null,
  statement: '99.9% availability',
  statement_short: '99.9%',
  bad_noun: 'failed requests',
  window_days: 30,
  created_by: 'slo-agent',
}

const ok = (data: unknown) => ({ data, error: null, meta: { timestamp: new Date().toISOString() } })

/** The routes these pages need answered; any other is a 404, as for a route this install doesn't have. */
async function answerApi(page: Page, { signIn = false } = {}) {
  await page.routeWebSocket(url => url.pathname.startsWith('/ws/'), () => {})
  // By the path's start: a glob would take the app's own modules under src/api/ too
  await page.route(url => url.pathname.startsWith('/api/'), async (route: Route) => {
    const path = new URL(route.request().url()).pathname
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    if (path === '/api/auth/status') return json(ok({ auth_enabled: signIn, signup_enabled: false, read_only_demo: false, first_run: false }))
    if (path === '/api/slos') return json(ok([slo]))
    if (path === `/api/slos/${slo.id}/budget`) {
      return json(ok({ slo, service_frozen: false, budget: { budget_remaining: 0.7, burn_rate: 0.4, sli: 0.9995, status: 'healthy', warming_up: false } }))
    }
    return json({ detail: 'Not found' }, 404)
  })
}

test.describe('Skip to content', () => {
  test('is the first Tab stop, hidden until it has focus, then a button at the top left that moves focus to the heading', async ({ page }) => {
    await answerApi(page)
    await page.goto('/decisions')
    const heading = page.getByRole('heading', { level: 1, name: 'Decisions' })
    // As long as the page takes: on a dev server that hasn't built it yet, it's a while
    await expect(heading).toBeVisible({ timeout: 15_000 })

    // Hidden, and still read out: a 1 px clip, not display: none
    const link = page.getByRole('link', { name: 'Skip to content' })
    await expect(link).toBeAttached()
    const hidden = await link.boundingBox()
    expect(hidden && hidden.width <= 1 && hidden.height <= 1).toBe(true)

    await page.keyboard.press('Tab')
    await expect(link).toBeFocused()
    // Over the top bar at its top left, as tall as a button (32 px), with the design system's ring
    const shown = await link.boundingBox()
    expect(shown).not.toBeNull()
    expect(Math.round(shown!.x)).toBe(8)
    expect(Math.round(shown!.y)).toBe(4)
    expect(Math.round(shown!.height)).toBe(32)
    await expect(link).toHaveCSS('outline-style', 'solid')
    await expect(link).toHaveCSS('outline-width', '2px')
    await expect(link).toHaveCSS('outline-offset', '2px')

    await page.keyboard.press('Enter')
    await expect(heading).toBeFocused()
    await expect(link).not.toBeFocused()
    expect(new URL(page.url()).hash).toBe('')
    // The ring after a key, as the design system draws it
    await expect(heading).toHaveCSS('outline-style', 'solid')
    // The next Tab goes on from the heading, into the page
    await page.keyboard.press('Tab')
    expect(await page.evaluate(() => document.querySelector('main')?.contains(document.activeElement) ?? false)).toBe(true)
  })
})

test.describe('each tab’s title', () => {
  test('is the page’s heading, then AgentTel, and follows the heading as it changes', async ({ page }) => {
    await answerApi(page)
    await page.goto('/decisions')
    await expect(page).toHaveTitle('Decisions · AgentTel', { timeout: 15_000 })

    await page.goto(`/slos/${slo.id}`)
    await expect(page.getByRole('heading', { level: 1, name: 'GET /products availability' })).toBeVisible({ timeout: 15_000 })
    await expect(page).toHaveTitle('GET /products availability · AgentTel')

    await page.goto('/report')
    await expect(page).toHaveTitle('Reliability report · AgentTel', { timeout: 15_000 })
  })

  test('is "Sign in · AgentTel" on the sign-in page', async ({ page }) => {
    await answerApi(page, { signIn: true })
    await page.goto('/login')
    await expect(page.getByRole('heading', { level: 1, name: 'Sign in to AgentTel' })).toBeVisible({ timeout: 15_000 })
    await expect(page).toHaveTitle('Sign in · AgentTel')
  })
})
