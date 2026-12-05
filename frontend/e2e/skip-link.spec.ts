import { test, expect, type Locator, type Page, type Route } from '@playwright/test'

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

/** The design system's accent as the browser computes it (rgb), in the theme the page is in. */
function accentColour(page: Page): Promise<string> {
  return page.evaluate(() => {
    const probe = document.createElement('i')
    probe.style.color = 'var(--accent)'
    document.body.append(probe)
    const colour = getComputedStyle(probe).color
    probe.remove()
    return colour
  })
}

/** The design system's focus ring: 2 px of accent, 2 px out. */
async function expectRing(el: Locator, accent: string, options?: { timeout: number }) {
  await expect(el).toHaveCSS('outline-style', 'solid', options)
  await expect(el).toHaveCSS('outline-width', '2px', options)
  await expect(el).toHaveCSS('outline-color', accent, options)
  await expect(el).toHaveCSS('outline-offset', '2px', options)
}

/** The routes these pages need answered; any other is a 404, as for a route this install doesn't have. */
async function answerApi(page: Page, { signIn = false, signUp = false } = {}) {
  await page.routeWebSocket(url => url.pathname.startsWith('/ws/'), () => {})
  // By the path's start: a glob would take the app's own modules under src/api/ too
  await page.route(url => url.pathname.startsWith('/api/'), async (route: Route) => {
    const path = new URL(route.request().url()).pathname
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    if (path === '/api/auth/status') return json(ok({ auth_enabled: signIn, signup_enabled: signUp, read_only_demo: false, first_run: false }))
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
    const accent = await accentColour(page)
    await expectRing(link, accent)

    await page.keyboard.press('Enter')
    await expect(heading).toBeFocused()
    await expect(link).not.toBeFocused()
    expect(new URL(page.url()).hash).toBe('')
    // The ring after a key, as the design system draws it, whole as soon as the heading has focus
    await expectRing(heading, accent, { timeout: 1_000 })
    // The next Tab goes on from the heading, into the page
    await page.keyboard.press('Tab')
    expect(await page.evaluate(() => document.querySelector('main')?.contains(document.activeElement) ?? false)).toBe(true)
  })

  test('the heading’s ring fits its words, not the column: the SLO page at 1280 px', async ({ page }) => {
    await page.setViewportSize({ width: 1280, height: 900 })
    await answerApi(page)
    await page.goto(`/slos/${slo.id}`)
    const heading = page.getByRole('heading', { level: 1, name: 'GET /products availability' })
    await expect(heading).toBeVisible({ timeout: 15_000 })

    await page.keyboard.press('Tab')
    await page.keyboard.press('Enter')
    await expect(heading).toBeFocused()
    await expectRing(heading, await accentColour(page), { timeout: 1_000 })

    // The box the ring goes around, against its words: as wide as they are (with the heading's own padding), where
    // the column is several times wider
    const m = await heading.evaluate(el => {
      const words = document.createRange()
      words.selectNodeContents(el)
      const w = words.getBoundingClientRect()
      const box = el.getBoundingClientRect()
      const column = el.parentElement!.getBoundingClientRect()
      const cs = getComputedStyle(el)
      return {
        box: { x: box.x, width: box.width },
        words: { x: w.x, width: w.width },
        column: { x: column.x, width: column.width },
        padding: parseFloat(cs.paddingLeft) + parseFloat(cs.paddingRight),
      }
    })
    expect(m.column.width).toBeGreaterThan(2 * m.words.width)
    expect(m.box.width).toBeLessThanOrEqual(m.words.width + m.padding + 1)
    expect(m.box.width).toBeGreaterThanOrEqual(m.words.width - 1)
    // Its words where they were: at the column's left edge
    expect(Math.abs(m.box.x - m.column.x)).toBeLessThan(1)
    expect(Math.abs(m.words.x - m.column.x)).toBeLessThan(1)
    // By PageHeading's own classes: as wide as its words, never wider than the column
    await expect(heading).toHaveClass(/(^|\s)w-fit(\s|$)/)
    await expect(heading).toHaveClass(/(^|\s)max-w-full(\s|$)/)
  })

  test('a click on the page’s heading leaves focus where it was: the heading takes focus from Skip to content only', async ({ page }) => {
    await answerApi(page)
    await page.goto('/decisions')
    const heading = page.getByRole('heading', { level: 1, name: 'Decisions' })
    await expect(heading).toBeVisible({ timeout: 15_000 })

    await heading.click()
    await expect(heading).not.toBeFocused()
    await expect(heading).not.toHaveAttribute('tabindex')
    // Nor does a key after the click draw a ring on it
    await page.keyboard.press('ArrowDown')
    await expect(heading).not.toBeFocused()
  })
})

test.describe('each tab’s title', () => {
  test('is the page’s heading, then AgentTel, and follows the heading as it changes', async ({ page }) => {
    // Four pages, each built on its first visit by a dev server
    test.slow()
    await answerApi(page)
    await page.goto('/decisions')
    await expect(page).toHaveTitle('Decisions · AgentTel', { timeout: 15_000 })

    await page.goto(`/slos/${slo.id}`)
    await expect(page.getByRole('heading', { level: 1, name: 'GET /products availability' })).toBeVisible({ timeout: 15_000 })
    await expect(page).toHaveTitle('GET /products availability · AgentTel')

    await page.goto('/report')
    await expect(page).toHaveTitle('Reliability report · AgentTel', { timeout: 15_000 })

    // In place: Settings keeps its page and its h1 from one section to the next, and changes the h1's words
    await page.goto('/settings/general')
    const heading = page.getByRole('heading', { level: 1 })
    await expect(heading).toHaveText('General', { timeout: 15_000 })
    // A Settings section's, as its breadcrumb names it: "Settings / General"
    await expect(page).toHaveTitle('General · Settings · AgentTel')
    await heading.evaluate(el => el.setAttribute('data-was-general', ''))
    if ((page.viewportSize()?.width ?? 1280) < 640) await page.getByLabel('Settings section').selectOption('/settings/policies')
    else await page.getByRole('navigation', { name: 'Settings' }).getByRole('link', { name: 'Agent policies' }).click()
    await expect(heading).toHaveText('Agent policies')
    await expect(page).toHaveTitle('Agent policies · Settings · AgentTel')
    await expect(heading).toHaveAttribute('data-was-general', '')
  })

  test('is "Sign in · AgentTel" on the sign-in page', async ({ page }) => {
    await answerApi(page, { signIn: true })
    await page.goto('/login')
    await expect(page.getByRole('heading', { level: 1, name: 'Sign in to AgentTel' })).toBeVisible({ timeout: 15_000 })
    await expect(page).toHaveTitle('Sign in · AgentTel')
  })

  for (const [state, signUp, heading] of [['off', false, 'Sign-up is off'], ['on', true, 'Create your account']] as const) {
    test(`is "Sign up · AgentTel" on the sign-up page, with sign-up ${state}`, async ({ page }) => {
      await answerApi(page, { signIn: true, signUp })
      await page.goto('/signup')
      await expect(page.getByRole('heading', { level: 1, name: heading })).toBeVisible({ timeout: 15_000 })
      await expect(page).toHaveTitle('Sign up · AgentTel')
    })
  }

  test('is index.html’s "AgentTel" while a page loads, with no heading yet', async ({ page }) => {
    await answerApi(page)
    // The SLO's answer never comes, so its page stays loading
    await page.route(url => url.pathname === `/api/slos/${slo.id}/budget`, () => new Promise<void>(() => {}))
    await page.goto(`/slos/${slo.id}`)
    await expect(page.getByLabel('Loading the SLO')).toBeVisible({ timeout: 15_000 })
    await expect(page.getByRole('heading', { level: 1 })).toHaveCount(0)
    await expect(page).toHaveTitle('AgentTel')
  })
})
