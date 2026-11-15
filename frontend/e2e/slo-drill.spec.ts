import { test, expect, type Page, type Route } from '@playwright/test'

// The SLO page's drill-down in a real browser, which lays the page out as jsdom can't. The API is answered
// here (page.route), so no backend runs: a 99%-under-800 ms latency SLO on checkout's POST /checkout over
// the last 7 days, in 1 h buckets. Sign-in is off, as /api/auth/status says.

const SLO_ID = 'slo-latency'
const HOUR = 3_600_000
const DAY = 24 * HOUR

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

/** Hourly buckets over the last 7 days, with a slow afternoon three days ago whose p99 reaches 11 s. */
function series(now: number) {
  const from = Math.floor((now - 7 * DAY) / HOUR) * HOUR
  const slow = Math.floor((now - 3 * DAY) / HOUR) * HOUR
  const buckets = []
  for (let t = from; t < now; t += HOUR) {
    const spike = t >= slow && t < slow + 3 * HOUR
    const total = 2900
    const bad = spike ? 1200 : 12
    buckets.push({
      start: new Date(t).toISOString(),
      total,
      errors: spike ? 40 : 1,
      bad,
      sli: 1 - bad / total,
      burn_rate: bad / total / 0.01,
      p99_ms: spike ? 11_000 : 640,
    })
  }
  return {
    slo_id: SLO_ID,
    from: new Date(from).toISOString(),
    to: new Date(now).toISOString(),
    step_seconds: 3600,
    as_of: new Date(now).toISOString(),
    resolution_seconds: 60,
    slo_updated_at: null,
    covered_from: null,
    buckets,
  }
}

function budgetHistory(now: number) {
  const points = []
  for (let t = now - 7 * DAY; t <= now; t += 6 * HOUR) {
    points.push({ at: new Date(t).toISOString(), budget_remaining: 0.9 - (0.5 * (t - now + 7 * DAY)) / (7 * DAY), partial: false })
  }
  return { slo_id: SLO_ID, window_days: 7, step_seconds: 21_600, covered_from: null, points }
}

/** The routes the SLO page reads; any other is a 404, as for a route this install doesn't have. */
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
    if (path === `/api/slos/${SLO_ID}/budget-history`) return json(ok(budgetHistory(now)))
    if (path === `/api/slos/${SLO_ID}/status-history`) {
      const start = new Date(now - 7 * DAY).toISOString()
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

/** Every chart drawn, and none still changing size. */
async function chartsSettled(page: Page, count: number) {
  let previous = ''
  await expect
    .poll(
      async () => {
        const sizes = await page.locator('main figure canvas').evaluateAll(els => els.map(c => `${c.clientWidth}x${c.clientHeight}`).join('|'))
        const settled = sizes === previous && sizes.split('|').length === count
        previous = sizes
        return settled
      },
      { message: 'charts drawn', intervals: [250], timeout: 15_000 },
    )
    .toBe(true)
}

test.describe('the SLO page with a drill-down panel', () => {
  test.skip(({ viewport }) => (viewport?.width ?? 0) < 1220, 'the panel docks beside the page from 1220 px with the sidebar open')

  test('a click on a latency chart docks the panel, and every chart fits its column beside it', async ({ page }) => {
    await answerApi(page)
    await page.goto(`/slos/${SLO_ID}`)
    // Error budget left, Requests under 800 ms, Burn rate, Slow requests, and p99 latency across both columns
    await chartsSettled(page, 5)

    // A click in its plot, after the page has loaded with no panel: the charts were drawn two to a row, and
    // p99 across both
    const chart = page.getByRole('application', { name: /^Slow requests of / })
    await chart.scrollIntoViewIfNeeded()
    const box = await chart.boundingBox()
    if (!box) throw new Error('the Slow requests chart has no box')
    await page.mouse.click(box.x + box.width * 0.6, box.y + box.height / 2)

    const panel = page.getByRole('complementary', { name: /^Slow requests, / })
    await expect(panel).toBeVisible()
    await expect(page).toHaveURL(/[?&]drill=slow&/)
    const panelLeft = (await panel.boundingBox())?.x ?? Infinity

    // The page narrows beside the panel and its charts go to one column: each chart, canvas and all, ends
    // inside that column and left of the panel
    const overflow = () =>
      page.locator('main figure').evaluateAll(
        (figures, limitRight) =>
          figures.flatMap(figure => {
            const column = figure.closest('.grid')?.getBoundingClientRect().right ?? Infinity
            const canvas = figure.querySelector('canvas')?.getBoundingClientRect().right ?? 0
            const right = Math.max(figure.getBoundingClientRect().right, canvas)
            const limit = Math.min(column, limitRight)
            const name = (figure.getAttribute('aria-label') ?? '').split(',')[0]
            return right > limit + 0.5 ? [`${name}: ends at ${Math.round(right)} px, past ${Math.round(limit)} px`] : []
          }),
        panelLeft,
      )
    await expect.poll(overflow, { message: 'charts past their column', intervals: [250], timeout: 10_000 }).toEqual([])
    // And they stay there once they've been drawn at their new width
    await chartsSettled(page, 5)
    expect(await overflow()).toEqual([])
  })
})
