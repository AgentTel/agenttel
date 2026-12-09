import { test, expect, type Page, type Route } from '@playwright/test'

// The chat panel left open, restored open at the next page load, in a real browser: it takes no focus as the page
// loads, and it comes after the page (App), so the first Tab and a screen reader start with the page's own controls.
// Its ways in still put focus straight in its question box. The API is answered here (page.route): sign-in off, no
// SLOs, and every other read not found.

const ok = (data: unknown) => ({ data, error: null, meta: { timestamp: new Date().toISOString() } })

async function answerApi(page: Page) {
  await page.routeWebSocket(url => url.pathname.startsWith('/ws/'), () => {})
  // By the path's start: a glob would take the app's own modules under src/api/ too
  await page.route(url => url.pathname.startsWith('/api/'), async (route: Route) => {
    const path = new URL(route.request().url()).pathname
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    if (path === '/api/auth/status') return json(ok({ auth_enabled: false, signup_enabled: false, read_only_demo: false, first_run: false }))
    if (path === '/api/slos') return json(ok([]))
    return json({ detail: 'Not found' }, 404)
  })
}

const chat = (page: Page) => page.getByRole('complementary', { name: 'Agent Chat' })
const questionBox = (page: Page) => page.getByRole('textbox', { name: 'Ask a question' })
const wide = (page: Page) => (page.viewportSize()?.width ?? 0) >= 768

/** Whether focus is in the chat's question box now, with no wait: "at once". */
const inTheBoxNow = (page: Page) =>
  page.evaluate(() => document.activeElement?.matches('textarea[aria-label="Ask a question"]') ?? false)

async function load(page: Page, { restoreOpen }: { restoreOpen: boolean }) {
  if (restoreOpen) await page.addInitScript(() => localStorage.setItem('agenttel_chat_open', 'true'))
  await answerApi(page)
  await page.goto('/slos')
  await expect(page.getByRole('main')).toBeVisible()
  if (restoreOpen) await expect(questionBox(page)).toBeVisible()
}

/** Ask Agent: the sidebar's, from md up; below md, the drawer's, which the menu button opens over the page. */
async function askAgent(page: Page) {
  if (!wide(page) && (await page.getByRole('button', { name: 'Main navigation' }).getAttribute('aria-expanded')) !== 'true') await openDrawer(page)
  await page.getByRole('complementary', { name: 'Main navigation' }).getByRole('button', { name: 'Ask Agent' }).click()
}

const openDrawer = (page: Page) => page.getByRole('button', { name: 'Main navigation' }).click()

/**
 * What's drawn on top where the open drawer meets the open chat: over the drawer, and over its overlay right of it.
 * The chat's layer is inert while the drawer is open, and hit-testing passes through an inert element, so the test
 * lifts that for its own moment: elementFromPoint then finds what's drawn on top.
 */
const drawnOnTop = (page: Page) =>
  page.evaluate(() => {
    const panel = document.querySelector('textarea[aria-label="Ask a question"]')!.closest('aside')!
    const drawer = document.querySelector('aside[aria-label="Main navigation"]')!
    const layers = Array.from(document.querySelectorAll('[inert]')).filter(el => el.contains(panel))
    layers.forEach(el => el.removeAttribute('inert'))
    try {
      const d = drawer.getBoundingClientRect()
      const c = panel.getBoundingClientRect()
      const y = c.top + c.height / 2
      const at = (x: number) => {
        const el = document.elementFromPoint(x, y)
        return panel.contains(el) ? 'chat' : drawer.contains(el) ? 'drawer' : 'overlay'
      }
      return { overDrawer: at((Math.max(d.left, c.left) + d.right) / 2), rightOfDrawer: at((d.right + c.right) / 2) }
    } finally {
      layers.forEach(el => el.setAttribute('inert', ''))
    }
  })

test.describe('the chat panel, restored open', () => {
  test("isn't the first Tab stop: that's the page's first control, and the chat comes after the page", async ({ page }) => {
    await load(page, { restoreOpen: true })
    // It took no focus as the page loaded
    expect(await page.evaluate(() => document.activeElement === document.body)).toBe(true)

    await page.keyboard.press('Tab')
    const landed = await page.evaluate(() => {
      const focused = document.activeElement
      const panel = document.querySelector('textarea[aria-label="Ask a question"]')?.closest('aside')
      // The page's first stop: a link that skips to its content where it starts with one, else the top bar's first
      // control on screen
      const skip = Array.from(document.querySelectorAll('a')).find(a => /skip to/i.test(a.textContent ?? ''))
      const topBar = Array.from(document.querySelectorAll<HTMLElement>('header a[href], header button, header input, header [tabindex]'))
        .find(el => el.tabIndex >= 0 && !el.matches(':disabled') && el.checkVisibility())
      return { inChat: !!panel?.contains(focused), first: focused === (skip ?? topBar), name: focused?.getAttribute('aria-label') ?? focused?.textContent?.trim() }
    })
    expect(landed.inChat, `the first Tab landed on "${landed.name}" in the chat`).toBe(false)
    expect(landed.first, `the first Tab landed on "${landed.name}"`).toBe(true)

    // A screen reader's order, the accessibility tree's: the top bar, the page, then the chat
    const tree = (await page.locator('body').ariaSnapshot()).split('\n')
    const at = (re: RegExp) => tree.findIndex(line => re.test(line))
    const [banner, main, panel] = [at(/^\s*- banner\b/), at(/^\s*- main\b/), at(/^\s*- complementary "Agent Chat"/)]
    expect(banner).toBeGreaterThanOrEqual(0)
    expect(main).toBeGreaterThan(banner)
    expect(panel, 'the chat after the page').toBeGreaterThan(main)
  })

  test('Ask Agent puts focus in its question box at once, and the drawer below md stays over it', async ({ page }) => {
    await load(page, { restoreOpen: true })
    await expect(chat(page)).toBeVisible()
    if (!wide(page)) {
      // Below md the drawer and its overlay open over the open chat, which comes after them in the page
      await openDrawer(page)
      // In, from the window's left edge
      await expect.poll(async () => (await page.getByRole('complementary', { name: 'Main navigation' }).boundingBox())?.x).toBe(0)
      expect(await drawnOnTop(page)).toEqual({ overDrawer: 'drawer', rightOfDrawer: 'overlay' })
    }
    await askAgent(page)
    expect(await inTheBoxNow(page)).toBe(true)
    await expect(questionBox(page)).toBeFocused()
  })
})

test.describe('the chat panel, closed', () => {
  test('Ctrl+Shift+C and Ask Agent each open it with focus in its question box at once', async ({ page }) => {
    await load(page, { restoreOpen: false })
    await page.keyboard.press('Control+Shift+KeyC')
    expect(await inTheBoxNow(page)).toBe(true)
    await expect(questionBox(page)).toBeFocused()

    // Escape in it closes it: inert, out of the Tab order and the screen reader's reading
    await page.keyboard.press('Escape')
    await expect(page.locator('aside:has(textarea[aria-label="Ask a question"])')).toHaveAttribute('inert', '')
    await askAgent(page)
    expect(await inTheBoxNow(page)).toBe(true)
    await expect(questionBox(page)).toBeFocused()
  })
})
