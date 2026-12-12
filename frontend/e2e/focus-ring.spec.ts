import { test, expect, type Locator, type Page, type Route } from '@playwright/test'

// The focus ring of a control with none of its own, in a real browser: the design system's (2 px of accent, 2 px out,
// styles/index.css), never the browser's. The sidebar's Change password button is one, focus given back to it as its
// dialog closes with Escape. A control with a ring of its own, or with outline-none, keeps what it had. The API is
// answered here (page.route), with sign-in on and someone signed in, so the sidebar has its Change password and Sign
// out.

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

async function answerApi(page: Page) {
  await page.routeWebSocket(url => url.pathname.startsWith('/ws/'), () => {})
  // By the path's start: a glob would take the app's own modules under src/api/ too
  await page.route(url => url.pathname.startsWith('/api/'), async (route: Route) => {
    const path = new URL(route.request().url()).pathname
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    if (path === '/api/auth/status') return json(ok({ auth_enabled: true, signup_enabled: false, read_only_demo: false, first_run: false }))
    if (path === '/api/slos') return json(ok([slo]))
    return json({ detail: 'Not found' }, 404)
  })
}

/** Signed in, in the theme given: the app reads who from its stored sign-in, a token it only decodes, never checks. */
async function signedIn(page: Page, theme: 'light' | 'dark') {
  await page.addInitScript(theme => {
    const part = (value: object) => btoa(JSON.stringify(value))
    const who = { sub: 'user-1', username: 'alex', role: 'admin', tid: 'default', exp: Math.floor(Date.now() / 1000) + 3600 }
    localStorage.setItem('agenttel_token', `${part({ alg: 'none' })}.${part(who)}.unsigned`)
    localStorage.setItem('agenttel_theme', theme)
  }, theme)
  await answerApi(page)
}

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

/** A ring of 2 px of `colour`, `offset` out. */
async function expectRing(el: Locator, colour: string, offset: string) {
  await expect(el).toHaveCSS('outline-style', 'solid')
  await expect(el).toHaveCSS('outline-width', '2px')
  await expect(el).toHaveCSS('outline-color', colour)
  await expect(el).toHaveCSS('outline-offset', offset)
}

const sidebar = (page: Page) => page.getByRole('complementary', { name: 'Main navigation' })

/** The sidebar: from md up it's always shown; below it, the drawer the menu button opens. */
async function showSidebar(page: Page) {
  if ((page.viewportSize()?.width ?? 1280) < 768) await page.getByRole('button', { name: 'Main navigation' }).click()
  await expect(sidebar(page).getByRole('button', { name: 'Change password' })).toBeVisible()
}

for (const theme of ['light', 'dark'] as const) {
  test(`the key button, given focus back as Change password closes with Escape, has the design system's ring (${theme})`, async ({ page }) => {
    await signedIn(page, theme)
    await page.goto('/slos')
    await expect(page.getByRole('heading', { level: 1, name: 'SLOs' })).toBeVisible({ timeout: 15_000 })
    expect(await page.evaluate(() => document.documentElement.classList.contains('dark'))).toBe(theme === 'dark')
    await showSidebar(page)
    const key = sidebar(page).getByRole('button', { name: 'Change password' })
    await key.click()
    const dialog = page.getByRole('dialog', { name: 'Change password' })
    await expect(dialog).toBeVisible()

    await page.keyboard.press('Escape')
    await expect(dialog).toBeHidden()
    await expect(key).toBeFocused()
    const accent = await accentColour(page)
    await expectRing(key, accent, '2px')

    // Sign out, the next Tab stop, has none of its own either: the same ring
    await page.keyboard.press('Tab')
    const signOut = sidebar(page).getByRole('button', { name: 'Sign out' })
    await expect(signOut).toBeFocused()
    await expectRing(signOut, accent, '2px')
  })
}

test('a control with a ring of its own, or with outline-none, keeps it', async ({ page }) => {
  await signedIn(page, 'light')
  await page.goto('/slos')
  await expect(page.getByRole('heading', { level: 1, name: 'SLOs' })).toBeVisible({ timeout: 15_000 })
  const accent = await accentColour(page)

  // A select with a ring of its own that sits on its edge: no offset of the design system's added to it
  const filter = page.getByRole('searchbox', { name: 'Filter SLOs by operation or service' })
  await filter.click()
  await page.keyboard.press('Tab')
  const service = page.getByRole('combobox', { name: 'Service' })
  await expect(service).toBeFocused()
  await expectRing(service, accent, '0px')
  // The same ring on a search field sits 2 px in, as Tailwind's preflight has it for every search field
  await page.keyboard.press('Shift+Tab')
  await expect(filter).toBeFocused()
  await expectRing(filter, accent, '-2px')
  // A Button: the design system's ring, its own
  await page.keyboard.press('Shift+Tab')
  const create = page.getByRole('button', { name: 'Create SLO' })
  await expect(create).toBeFocused()
  await expectRing(create, accent, '2px')

  // A field with outline-none draws no outline: its border shows the focus
  await showSidebar(page)
  await sidebar(page).getByRole('button', { name: 'Change password' }).click()
  const dialog = page.getByRole('dialog', { name: 'Change password' })
  await expect(dialog).toBeVisible()
  const current = dialog.getByLabel('Current password')
  await current.focus()
  await expect(current).toBeFocused()
  await expect(current).toHaveCSS('outline-color', 'rgba(0, 0, 0, 0)')
})
