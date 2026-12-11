import { test, expect, type Locator, type Page, type Route } from '@playwright/test'

// Closing dialogs, a menu, a popover and a tooltip from the keyboard, on the SLO page. Radix keeps an element that is
// closing on the page until its closing animation ends. Under reduced motion an element that fades out on close has no
// closing animation, so each is gone as Escape is pressed: in WebKit too, whose events for the 0.01 ms fade index.css
// leaves came late and kept a closed dialog on screen, with focus inside it. A tooltip shown on Tab is gone as Tab
// moves on, and the notifications menu as Escape is pressed, even with their animation events held back: WebKit kept
// a tooltip on screen until its late events came. Without reduced motion the dialogs still fade out. A dialog gives
// focus back to what opened it once it's gone: Modify target, or More actions for one opened from its menu. Chromium
// runs both; the webkit project (playwright.config.ts) runs reduced motion. The API is answered here, as in
// slo-drill.spec.ts.

const SLO_ID = 'slo-latency'
const HOUR = 3_600_000

const slo = {
  id: SLO_ID,
  name: 'checkout-latency',
  service_name: 'checkout',
  operation_name: 'POST /checkout',
  slo_type: 'latency',
  target: 800,
  objective: 0.99,
  threshold_ms: 800,
  statement: '99% of requests under 800 ms',
  statement_short: '99% under 800 ms',
  bad_noun: 'slow requests',
  window_days: 7,
  created_by: 'slo-agent',
}

const ok = (data: unknown) => ({ data, error: null, meta: { timestamp: new Date().toISOString() } })

/** A steady last 24 hours, an hour a bucket */
function series(now: number) {
  const from = Math.floor((now - 24 * HOUR) / HOUR) * HOUR
  const buckets = []
  for (let t = from; t < now; t += HOUR) {
    buckets.push({ start: new Date(t).toISOString(), total: 2900, errors: 1, bad: 12, sli: 1 - 12 / 2900, burn_rate: 12 / 2900 / 0.01, p99_ms: 640 })
  }
  return {
    slo_id: SLO_ID,
    from: new Date(from).toISOString(),
    to: new Date(now).toISOString(),
    step_seconds: 3600,
    as_of: new Date(now).toISOString(),
    resolution_seconds: 60,
    settle_seconds: 300,
    slo_updated_at: null,
    covered_from: null,
    buckets,
  }
}

/** The routes the SLO page reads; any other is a 404, as for a route this install doesn't have */
async function answerApi(page: Page) {
  await page.routeWebSocket(url => url.pathname.startsWith('/ws/'), () => {})
  // By the path's start: a glob would take the app's own modules under src/api/ too
  await page.route(url => url.pathname.startsWith('/api/'), async (route: Route) => {
    const path = new URL(route.request().url()).pathname
    const now = Date.now()
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    if (path === '/api/auth/status') return json(ok({ auth_enabled: false, signup_enabled: false, read_only_demo: false, first_run: false }))
    if (path === `/api/slos/${SLO_ID}/budget`) {
      return json(
        ok({
          slo,
          service_frozen: false,
          budget: { budget_remaining: 0.4, burn_rate: 0.8, status: 'healthy', sli: 0.993, p99_ms: 640, warming_up: false, burn_windows: [] },
        }),
      )
    }
    if (path === `/api/slos/${SLO_ID}/series`) return json(ok(series(now)))
    if (path === `/api/slos/${SLO_ID}/budget-history`) {
      return json(ok({ slo_id: SLO_ID, window_days: 7, step_seconds: 21_600, covered_from: null, points: [] }))
    }
    if (path === `/api/slos/${SLO_ID}/status-history`) {
      const start = new Date(now - 24 * HOUR).toISOString()
      return json(
        ok({
          slo_id: SLO_ID,
          period_start: start,
          period_end: new Date(now).toISOString(),
          covered_from: null,
          segments: [{ start, end: new Date(now).toISOString(), status: 'healthy', avg_sli: 0.993 }],
          summary: { healthy_pct: 100, at_risk_pct: 0, breached_pct: 0, no_data_pct: 0, not_held_pct: 0 },
        }),
      )
    }
    if (path === `/api/slos/${SLO_ID}/correction-windows` || path === '/api/deployments') return json(ok([]))
    return json({ detail: 'Not found' }, 404)
  })
}

/** From now on, the name of each animation that starts on an element Radix has marked closed */
async function watchClosingAnimations(page: Page): Promise<() => Promise<string[]>> {
  await page.evaluate(() => {
    const seen: string[] = []
    ;(window as unknown as { closingAnimations: string[] }).closingAnimations = seen
    document.addEventListener(
      'animationstart',
      e => {
        if (e.target instanceof Element && e.target.getAttribute('data-state') === 'closed') seen.push(e.animationName)
      },
      true,
    )
  })
  return () => page.evaluate(() => (window as unknown as { closingAnimations: string[] }).closingAnimations)
}

/**
 * From now on, no animation event reaches a tooltip, menu or popover content, as if each came late. Radix's Popper
 * holds a content's animation off until it has placed it, so Presence learns the animation from its animationstart:
 * one that hasn't come makes a close wait for the animationend. WebKit sent them late: a tooltip shown on Tab stayed
 * after Tab moved on, in one run 2.2 s, until they came.
 */
async function holdPopperAnimationEvents(page: Page) {
  await page.evaluate(() => {
    for (const type of ['animationstart', 'animationend', 'animationcancel']) {
      window.addEventListener(
        type,
        e => {
          if (e.target instanceof Element && e.target.closest('[data-radix-popper-content-wrapper]')) e.stopPropagation()
        },
        true,
      )
    }
  })
}

/**
 * Waits for the page to run the tasks it had queued. Radix takes Escape only in the layer it has drawn as the top one,
 * and React draws a layer that has just opened that way in a later task: an Escape that comes first is dropped, and
 * a browser can hand a key over before queued tasks. No person is that quick, but a test is: the time range popover
 * stayed open after Escape in some runs. A message posted now is handled after the ones posted before it, React's
 * among them; twice, as React can split its work across tasks.
 */
async function settled(page: Page) {
  await page.evaluate(
    () =>
      new Promise<void>(resolve => {
        const after = (then: () => void) => {
          const channel = new MessageChannel()
          channel.port1.onmessage = () => then()
          channel.port2.postMessage(null)
        }
        after(() => after(resolve))
      }),
  )
}

type Closed = { left: number; leftClosing: number; closing: () => Promise<string[]> }

/** Opens with Enter on the opener, then Escape; returns what is left on the page as Escape returns */
async function openAndEscape(page: Page, opener: Locator, opened: Locator): Promise<Closed> {
  await opener.focus()
  await page.keyboard.press('Enter')
  await expect(opened).toBeVisible()
  const closing = await watchClosingAnimations(page)
  await settled(page)
  await page.keyboard.press('Escape')
  // Counted once, with no retry: what Radix still has on the page (an overlay and its dialog are its children)
  const left = await opened.count()
  const leftClosing = await page.locator('body > [data-state="closed"]').count()
  return { left, leftClosing, closing }
}

/** Under reduced motion the dialog was gone as Escape returned, its overlay too, and no fade ran; without, it fades out and then it's gone */
async function expectDialogClosed(page: Page, dialog: Locator, reducedMotion: 'reduce' | 'no-preference', { left, leftClosing, closing }: Closed) {
  if (reducedMotion === 'reduce') {
    expect({ left, leftClosing }).toEqual({ left: 0, leftClosing: 0 })
    await page.waitForTimeout(100)
    expect(await closing()).toEqual([])
  } else {
    await expect.poll(closing, { message: 'closing animations' }).toContain('fade-out')
    await expect(dialog).toHaveCount(0)
    await expect(page.locator('body > [data-state="closed"]')).toHaveCount(0)
  }
}

for (const reducedMotion of ['reduce', 'no-preference'] as const) {
  test.describe(`closing from the keyboard, ${reducedMotion === 'reduce' ? 'with' : 'without'} reduced motion`, () => {
    test.use({ reducedMotion })
    test.skip(({ viewport }) => (viewport?.width ?? 0) < 640, 'from the keyboard: the desktop width is enough')
    test.skip(({ browserName }) => browserName !== 'chromium' && reducedMotion !== 'reduce', 'other engines run reduced motion')

    test.beforeEach(async ({ page }) => {
      await answerApi(page)
      await page.goto(`/slos/${SLO_ID}`)
      // As long as the page takes: on a dev server that hasn't built it yet, it's a while
      await expect(page.getByRole('heading', { level: 1 })).toBeVisible({ timeout: 15_000 })
    })

    test('Modify target, opened with Enter and closed with Escape', async ({ page }) => {
      const opener = page.getByRole('button', { name: 'Modify target' })
      const dialog = page.getByRole('dialog', { name: 'Modify target' })
      await expectDialogClosed(page, dialog, reducedMotion, await openAndEscape(page, opener, dialog))
      // The Modal gives focus back to the button that opened it
      await expect(opener).toBeFocused()
    })

    // Each opens from a menu item, which is gone by the time it closes, and gives focus back to More actions
    for (const [item, role, name] of [
      ['Add correction', 'dialog', 'Add correction'],
      ['Remove SLO', 'alertdialog', 'Remove this SLO?'],
    ] as const) {
      test(`${item} from the More actions menu, opened with Enter and closed with Escape`, async ({ page }) => {
        const more = page.getByRole('button', { name: 'More actions' })
        await more.focus()
        await page.keyboard.press('Enter')
        // Radix moves focus a moment after each key: wait for it before the next
        await expect(page.getByRole('menuitem', { name: 'Copy SLO ID' })).toBeFocused()
        await page.keyboard.press('End')
        await expect(page.getByRole('menuitem', { name: 'Remove SLO' })).toBeFocused()
        if (item === 'Add correction') await page.keyboard.press('ArrowUp')
        const menuItem = page.getByRole('menuitem', { name: item })
        await expect(menuItem).toBeFocused()
        const dialog = page.getByRole(role, { name })
        await expectDialogClosed(page, dialog, reducedMotion, await openAndEscape(page, menuItem, dialog))
        await expect(more).toBeFocused()
      })
    }

    test('the More actions menu, opened with Enter and closed with Escape', async ({ page }) => {
      const opener = page.getByRole('button', { name: 'More actions' })
      const { left, leftClosing, closing } = await openAndEscape(page, opener, page.getByRole('menu'))
      expect({ left, leftClosing }).toEqual({ left: 0, leftClosing: 0 })
      expect(await closing()).toEqual([])
      await expect(opener).toBeFocused()
    })

    test('a tooltip shown on Tab, with Tab moving on', async ({ page }) => {
      if (reducedMotion === 'reduce') await holdPopperAnimationEvents(page)
      // The theme button comes after Notifications in the top bar, and its tooltip opens on a focus that draws the ring
      await page.getByRole('button', { name: /^Notifications/ }).focus()
      await page.keyboard.press('Tab')
      await expect(page.getByRole('button', { name: /^Theme: / })).toBeFocused()
      // Radix's words for screen readers, inside the box that shows them
      const tooltip = page.getByRole('tooltip')
      await expect(tooltip).toHaveCount(1)
      await page.keyboard.press('Tab')
      if (reducedMotion === 'reduce') {
        // Counted once, with no retry: the box Radix places, and the words in it
        const left = await page.locator('[data-radix-popper-content-wrapper]').count()
        expect({ left, words: await tooltip.count() }).toEqual({ left: 0, words: 0 })
      } else {
        await expect(tooltip).toHaveCount(0)
      }
    })

    test('the notifications menu, opened with Enter and closed with Escape', async ({ page }) => {
      if (reducedMotion === 'reduce') await holdPopperAnimationEvents(page)
      const opener = page.getByRole('button', { name: /^Notifications/ })
      const menu = page.getByRole('menu')
      const { left } = await openAndEscape(page, opener, menu)
      if (reducedMotion === 'reduce') expect(left).toBe(0)
      else await expect(menu).toHaveCount(0)
      await expect(opener).toBeFocused()
    })

    test('the time range popover, opened with Enter and closed with Escape', async ({ page }) => {
      const opener = page.getByRole('button', { name: /^Time range: / })
      const { left, leftClosing, closing } = await openAndEscape(page, opener, page.getByRole('dialog', { name: 'Time range' }))
      expect({ left, leftClosing }).toEqual({ left: 0, leftClosing: 0 })
      expect(await closing()).toEqual([])
      await expect(opener).toBeFocused()
    })
  })
}
