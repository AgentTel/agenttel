import { test, expect, type Locator, type Page, type Route } from '@playwright/test'

// The SLO page's drill-down in a real browser, which lays the page out and draws its charts as jsdom can't.
// The API is answered here (page.route), so no backend runs: a 99%-under-800 ms latency SLO on checkout's
// POST /checkout over the last 7 days, in 1 h buckets unless a test asks for wider ones. Sign-in is off,
// as /api/auth/status says.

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

/**
 * Buckets over the last 7 days, or `days`, an hour each by default, with a slow afternoon three days ago whose p99
 * reaches 11 s. The buckets `idle` gives had no requests.
 */
function series(now: number, step = HOUR, idle: (start: number) => boolean = () => false, days = 7) {
  const from = Math.floor((now - days * DAY) / step) * step
  const slow = Math.floor((now - 3 * DAY) / step) * step
  const buckets = []
  for (let t = from; t < now; t += step) {
    if (idle(t)) {
      buckets.push({ start: new Date(t).toISOString(), total: 0, errors: 0, bad: 0, sli: null, burn_rate: null, p99_ms: null })
      continue
    }
    const spike = t >= slow && t < slow + Math.max(3 * HOUR, step)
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
    step_seconds: step / 1000,
    as_of: new Date(now).toISOString(),
    resolution_seconds: 60,
    settle_seconds: 300,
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

/**
 * The routes the SLO page reads; any other is a 404, as for a route this install doesn't have. `operation` is the
 * SLO's, in place of POST /checkout. `clock` is when the answers are read, the page's own clock where a test fixes it.
 */
async function answerApi(page: Page, step = HOUR, idle?: (start: number) => boolean, operation = slo.operation_name, clock = Date.now) {
  await page.routeWebSocket(url => url.pathname.startsWith('/ws/'), () => {})
  // By the path's start: a glob would take the app's own modules under src/api/ too
  await page.route(url => url.pathname.startsWith('/api/'), async (route: Route) => {
    const path = new URL(route.request().url()).pathname
    const now = clock()
    const json = (body: unknown, status = 200) => route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
    if (path === '/api/auth/status') return json(ok({ auth_enabled: false, signup_enabled: false, read_only_demo: false, first_run: false }))
    if (path === `/api/slos/${SLO_ID}/budget`) {
      return json(
        ok({
          slo: { ...slo, operation_name: operation },
          service_frozen: false,
          budget: { budget_remaining: 0.4, burn_rate: 0.8, status: 'healthy', sli: 0.993, p99_ms: 640, warming_up: false, burn_windows: [] },
        }),
      )
    }
    if (path === `/api/slos/${SLO_ID}/series`) return json(ok(series(now, step, idle)))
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

  test('the charts that share the time axis start their plots at one x, so the band lines up on them', async ({ page }) => {
    await answerApi(page)
    // A link to the slow afternoon's first hour
    const at = Math.floor((Date.now() - 3 * DAY) / HOUR) * HOUR
    const iso = (t: number) => new Date(t).toISOString()
    await page.goto(`/slos/${SLO_ID}?from=now-7d&to=now&drill=slow&dfrom=${iso(at)}&dto=${iso(at + HOUR)}`)
    // As long as the charts take: on a dev server that hasn't built the page yet, it's a while
    await expect(page.getByRole('complementary', { name: /^Slow requests, / })).toBeVisible({ timeout: 15_000 })
    await chartsSettled(page, 5)

    // Requests under 800 ms, Burn rate, Slow requests and p99, whose y-axis labels are percentages, burns,
    // counts and durations, each as wide as its own. Within a pixel: ECharts lays a plot out to a fraction of one
    const lefts = () => page.locator('main figure [data-band="fill"]').evaluateAll(bands => bands.map(b => b.getBoundingClientRect().left))
    await expect
      .poll(async () => {
        const at = await lefts()
        return at.length === 4 && Math.max(...at) - Math.min(...at) < 1 ? 'one x' : at.map(x => x.toFixed(1)).join(', ')
      }, { message: 'where each chart draws the band', intervals: [250], timeout: 10_000 })
      .toBe('one x')
  })

  test('a press shades the bucket whose band holds the pointer, and the tooltip there names the bucket it opens', async ({ page }) => {
    // 6 h buckets, wide enough to press in either half of one
    await answerApi(page, 6 * HOUR)
    await page.goto(`/slos/${SLO_ID}`)
    await chartsSettled(page, 5)
    const chart = page.getByRole('application', { name: /^Slow requests of / })
    await chart.scrollIntoViewIfNeeded()
    const box = await chart.boundingBox()
    if (!box) throw new Error('the Slow requests chart has no box')
    const y = box.y + box.height / 2
    const band = chart.locator('[data-band="fill"]')

    // Where one bucket's band is: a press shades it; Esc lets the press go without picking
    await page.mouse.move(box.x + box.width / 2, y)
    await page.mouse.down()
    const slot = await band.boundingBox()
    if (!slot) throw new Error('a press drew no band')
    expect(slot.width).toBeGreaterThan(8)
    await page.keyboard.press('Escape')
    await page.mouse.up()
    await expect(band).toHaveCount(0)

    // In the right half of that band, where the next bucket's point is nearer. \s, as the drill's dates can
    // have no-break spaces
    const x = slot.x + slot.width * 0.8
    await page.mouse.move(x, y)
    const tip = chart.getByText(/^\d{1,2}\s[A-Z][a-z]{2}\s\d\d:\d\d\s–\s\d\d:\d\d$/)
    await expect(tip).toBeVisible()
    const named = await tip.textContent()

    // Off the plot, over the y axis's labels, the tooltip goes, and off the chart; back over the band, it's
    // back. Before the click, whose panel takes focus from the chart, which puts it away too
    await page.mouse.move(box.x + 2, y)
    await expect(tip).toBeHidden()
    await page.mouse.move(x, y)
    await expect(tip).toBeVisible()
    await page.mouse.move(box.x - 40, y)
    await expect(tip).toBeHidden()
    await page.mouse.move(x, y)
    await expect(tip).toBeVisible()

    await page.mouse.down()
    expect(await band.boundingBox()).toEqual(slot)
    await page.mouse.up()
    await expect(page.getByRole('complementary', { name: `Slow requests, ${named}` })).toBeVisible()
  })

  test('over a bucket with no requests, the tooltip names that bucket, the one a click there opens', async ({ page }) => {
    // 6 h buckets, three in a row with no requests two days ago
    const step = 6 * HOUR
    const idle = Math.floor((Date.now() - 2 * DAY) / step) * step
    await answerApi(page, step, t => t >= idle && t < idle + 3 * step)
    // Open on the bucket before them, whose band shows where they are
    const iso = (t: number) => new Date(t).toISOString()
    await page.goto(`/slos/${SLO_ID}?from=now-7d&to=now&drill=slow&dfrom=${iso(idle - step)}&dto=${iso(idle)}`)
    // As long as the charts take: on a dev server that hasn't built the page yet, it's a while
    await expect(page.getByRole('complementary', { name: /^Slow requests, / })).toBeVisible({ timeout: 15_000 })
    await chartsSettled(page, 5)
    const chart = page.getByRole('application', { name: /^Slow requests of / })
    await chart.scrollIntoViewIfNeeded()
    const band = chart.locator('[data-band="fill"]')
    const tip = chart.getByText(/\s·\sNo data$/)

    for (const k of [0, 1, 2]) {
      // In the right part of the bucket after the band, nearer the next bucket's point than its own, once
      // the page has done moving after the last click
      await chartsSettled(page, 5)
      const slot = await band.boundingBox()
      if (!slot) throw new Error('no band on the picked bucket')
      const x = slot.x + slot.width * 1.8
      const y = slot.y + slot.height / 2
      await page.mouse.move(x, y)
      await expect(tip).toBeVisible()
      const when = ((await tip.textContent()) ?? '').replace(/\s·\sNo data$/, '')

      // A click there opens that bucket, at the time the tooltip gave
      await page.mouse.click(x, y)
      await expect.poll(() => Date.parse(new URL(page.url()).searchParams.get('dfrom') ?? '')).toBe(idle + k * step)
      const name = new RegExp(`^Slow requests, ${when.replace(/\s+/g, '\\s')}\\s–`)
      await expect(page.getByRole('complementary', { name })).toBeVisible()
    }
  })

  test('Enter on the chart opens the panel with focus on its heading, in the ring the chart had', async ({ page }) => {
    await answerApi(page)
    await page.goto(`/slos/${SLO_ID}`)
    await chartsSettled(page, 5)
    // The app's focus ring: 2 px of the accent token, as the chart and the panel's buttons have it
    const accent = await page.evaluate(() => {
      const probe = document.body.appendChild(document.createElement('span'))
      probe.style.color = 'var(--accent)'
      const color = getComputedStyle(probe).color
      probe.remove()
      return color
    })
    const hasRing = async (el: Locator) => {
      await expect(el).toHaveCSS('outline-style', 'solid')
      await expect(el).toHaveCSS('outline-width', '2px')
      await expect(el).toHaveCSS('outline-color', accent)
    }

    // Focus from the keyboard's side, with no pointer: the chart shows the ring
    const chart = page.getByRole('application', { name: /^Slow requests of / })
    await chart.focus()
    expect(await chart.evaluate(e => e.matches(':focus-visible'))).toBe(true)
    await hasRing(chart)
    await page.keyboard.press('Enter')

    const heading = page.getByRole('complementary', { name: /^Slow requests, / }).getByRole('heading', { level: 2 })
    await expect(heading).toBeFocused()
    await hasRing(heading)
  })
})

test.describe('the panel heading’s focus ring', () => {
  // Docked beside the page on the desktop, a sheet on the phone. The eyebrow above the heading names the chart and
  // the SLO: one line for POST /checkout, two for a gRPC method's long name
  for (const [lines, operation] of [
    [1, slo.operation_name],
    [2, 'checkout.v1.QuoteService/GetQuote'],
  ] as const) {
    test(`clears the eyebrow on ${lines === 1 ? 'one line' : 'two lines'}, inside the panel`, async ({ page }) => {
      await answerApi(page, HOUR, undefined, operation)
      await page.goto(`/slos/${SLO_ID}`)
      await chartsSettled(page, 5)
      const chart = page.getByRole('application', { name: /^Slow requests of / })
      await chart.focus()
      await page.keyboard.press('Enter')
      const heading = page.getByRole('heading', { level: 2, name: /\d\d:\d\d/ })
      await expect(heading).toBeFocused()
      // As it stays: for a few frames after focus lands, the width can still be on its way from the browser's 3 px,
      // since the app's rule for reduced motion makes every transition short, not none
      await expect(heading).toHaveCSS('outline-width', '2px')

      // The ring's box: the heading's, out by the outline's offset and width
      const at = await heading.evaluate(h => {
        const style = getComputedStyle(h)
        const out = parseFloat(style.outlineOffset) + parseFloat(style.outlineWidth)
        const box = h.getBoundingClientRect()
        const eyebrow = h.previousElementSibling as HTMLElement
        const words = document.createRange()
        words.selectNodeContents(eyebrow)
        const panel = (h.closest('aside') ?? h.closest('[role="dialog"]')) as HTMLElement
        const edges = panel.getBoundingClientRect()
        return {
          ring: style.outlineStyle === 'solid' && h.matches(':focus-visible'),
          top: box.top - out,
          left: box.left - out,
          right: box.right + out,
          eyebrowLines: new Set(Array.from(words.getClientRects(), r => r.top)).size,
          eyebrowBottom: eyebrow.getBoundingClientRect().bottom,
          panel: { top: edges.top, left: edges.left, right: edges.right },
        }
      })
      expect(at.ring).toBe(true)
      expect(at.eyebrowLines).toBe(lines)
      // Its top edge is under the eyebrow's last line, a pixel clear of it, where the old one ran through its words
      expect(at.top).toBeGreaterThanOrEqual(at.eyebrowBottom + 1)
      // And all of it is inside the panel, which the sheet clips to its rounded edges
      expect(at.top).toBeGreaterThan(at.panel.top)
      expect(at.left).toBeGreaterThan(at.panel.left)
      expect(at.right).toBeLessThan(at.panel.right)
    })
  }
})

test.describe('the panel’s timed lists', () => {
  // Docked beside the page on the desktop, a sheet on the phone. The page's clock is fixed at 11 Nov 12:00 UTC, so
  // three days back reach 8 Nov, whose date is a digit shorter than 10 Nov's
  const NOW = Date.UTC(2026, 10, 11, 12)
  const at = (day: number, h: number, m = 0) => Date.UTC(2026, 10, day, h, m)
  const iso = (t: number) => new Date(t).toISOString()
  const row = (id: string, when: number, actor: string, label: string, description: string) => ({
    id,
    agent_id: actor === 'SLO agent' ? 'slo-agent' : 'error-budget-agent',
    action_type: actor === 'SLO agent' ? 'burn_rate_alert' : 'enforce_deployment_freeze',
    description,
    status: 'executed',
    timestamp: iso(when),
    actor_kind: 'agent',
    actor_label: actor,
    action_label: label,
    outcome: 'executed',
    service: 'checkout',
    input_data: { slo_id: SLO_ID },
  })
  const ROWS = [
    row('a1', at(8, 14, 34), 'SLO agent', 'Raised a burn-rate alert', 'POST /checkout latency is burning at 14× over the last hour.'),
    row('a2', at(10, 22, 4), 'Error Budget agent', 'Asked to record a freeze', 'Record a deployment freeze on checkout?'),
    row('a3', at(10, 22, 10), 'Error Budget agent', 'Recorded a freeze', "Its budget is down to 1.3% left. No deploys until it's back above 15%."),
  ]
  const DEPLOYS = [
    { id: 'd1', service: 'checkout', version: '0.9.3', previous_version: '0.9.2', deployed_at: iso(at(7, 23, 30)), source: 'api' },
    { id: 'd2', service: 'checkout', version: '0.10.0', previous_version: '0.9.3', deployed_at: iso(at(10, 9, 52)), source: 'api' },
  ]

  async function answer(page: Page) {
    await page.clock.setFixedTime(NOW)
    await answerApi(page, HOUR, undefined, slo.operation_name, () => NOW)
    // After answerApi's, so these answer first. The agents' rows, oldest first, with no earlier alert before them
    await page.route(
      url => url.pathname === '/api/audit',
      route => {
        const alerts = new URL(route.request().url()).searchParams.get('action') === 'burn_rate_alert'
        const from = Date.parse(new URL(route.request().url()).searchParams.get('from') ?? '')
        const rows = alerts ? [] : ROWS.filter(r => Date.parse(r.timestamp) >= from)
        return route.fulfill({ contentType: 'application/json', body: JSON.stringify(ok(rows)) })
      },
    )
    await page.route(
      url => url.pathname === '/api/deployments',
      route => route.fulfill({ contentType: 'application/json', body: JSON.stringify(ok(DEPLOYS)) }),
    )
  }

  /** Each row of a section's list: its time's words' width and right edge, its time column's left, and where its words start. */
  const rows = (page: Page, section: string) =>
    page
      .getByRole('heading', { level: 3, name: section })
      .locator('xpath=..')
      .locator('li')
      .evaluateAll(items =>
        items.map(li => {
          const time = li.querySelector('time') as HTMLElement
          const words = document.createRange()
          words.selectNodeContents(time)
          const text = words.getBoundingClientRect()
          return {
            time: time.textContent,
            width: text.width,
            timeLeft: time.getBoundingClientRect().left,
            timeRight: text.right,
            wordsLeft: (li.querySelector(':scope > span') as HTMLElement).getBoundingClientRect().left,
          }
        }),
      )

  test('start every row’s words at one x, past the widest time, when its rows carry their dates', async ({ page }) => {
    await answer(page)
    await page.goto(`/slos/${SLO_ID}?from=now-7d&to=now&drill=slow&dfrom=${iso(at(8, 0))}&dto=${iso(at(11, 0))}`)
    const agents = page.getByRole('heading', { level: 3, name: 'What the agents did' }).locator('xpath=..')
    await expect(agents.locator('li')).toHaveCount(3, { timeout: 15_000 })
    const changes = page.getByRole('heading', { level: 3, name: 'What changed' }).locator('xpath=..')
    await expect(changes.locator('li')).toHaveCount(2)

    for (const [section, times] of [
      ['What the agents did', ['8\u00a0Nov\u00a014:34', '10\u00a0Nov\u00a022:04', '10\u00a0Nov\u00a022:10']],
      ['What changed', ['7\u00a0Nov\u00a023:30', '10\u00a0Nov\u00a009:52']],
    ] as const) {
      const measured = await rows(page, section)
      expect(measured.map(r => r.time)).toEqual(times)
      // Each row's own time would start its words a digit's width apart: "8 Nov" is narrower than "10 Nov"
      const widths = measured.map(r => r.width)
      expect(Math.max(...widths) - Math.min(...widths)).toBeGreaterThan(4)
      // One x for every row's words, 10 px past the widest time's
      const lefts = measured.map(r => r.wordsLeft)
      expect(Math.max(...lefts) - Math.min(...lefts), `${section}: words start at ${lefts.join(', ')}`).toBeLessThan(0.5)
      expect(Math.min(...lefts) - Math.max(...measured.map(r => r.timeRight))).toBeGreaterThanOrEqual(9.5)
    }
  })

  test('keep a 44 px time column for times of day', async ({ page }) => {
    await answer(page)
    await page.goto(`/slos/${SLO_ID}?from=now-7d&to=now&drill=slow&dfrom=${iso(at(10, 22))}&dto=${iso(at(10, 23))}`)
    const agents = page.getByRole('heading', { level: 3, name: 'What the agents did' }).locator('xpath=..')
    await expect(agents.locator('li')).toHaveCount(2, { timeout: 15_000 })
    const measured = await rows(page, 'What the agents did')
    expect(measured.map(r => r.time)).toEqual(['22:04', '22:10'])
    // 44 px for the time and the 10 px gap: the approved design's column
    for (const r of measured) expect(Math.abs(r.wordsLeft - r.timeLeft - 54)).toBeLessThan(0.5)
  })
})

test.describe('the SLO page’s charts with deploys on them', () => {
  test.skip(({ viewport }) => (viewport?.width ?? 0) < 640, 'the top bar’s theme button shows from 640 px')

  // Each chart measures its plot after it draws, to pick its deploys' labels: a theme flipped mid-page once set that
  // going round without end, and React put the page's error in place of the charts
  test('draw on as the theme flips, light to dark and back', async ({ page }) => {
    const errors: string[] = []
    page.on('pageerror', e => errors.push(e.message))
    await answerApi(page)
    const now = Date.now()
    await page.route(
      url => url.pathname === '/api/deployments',
      route =>
        route.fulfill({
          contentType: 'application/json',
          body: JSON.stringify(
            ok(
              [
                ['1.0.0', 6 * HOUR],
                ['0.10.1', 30 * HOUR],
                ['0.10.0', 2 * DAY],
              ].map(([version, ago], i) => ({
                id: `deploy-${i}`,
                service: 'checkout',
                version,
                deployed_at: new Date(now - Number(ago)).toISOString(),
                source: 'api',
              })),
            ),
          ),
        }),
    )
    await page.goto(`/slos/${SLO_ID}`)
    await chartsSettled(page, 5)
    const theme = page.getByRole('button', { name: /^Theme: / })
    for (const want of ['Dark mode', 'Light mode']) {
      for (let i = 0; i < 3 && !(await theme.getAttribute('aria-label'))?.startsWith(`Theme: ${want}.`); i++) await theme.click()
      await expect(theme).toHaveAttribute('aria-label', new RegExp(`^Theme: ${want}\\.`))
      await expect(page.locator('html')).toHaveClass(want === 'Dark mode' ? /\bdark\b/ : /^(?!.*\bdark\b)/)
      await chartsSettled(page, 5)
      expect(errors).toEqual([])
    }
  })

  test('hovering each deploy’s line names its version and time, on the 90-day and 24-hour SLI, Burn rate and Errors charts', async ({
    page,
  }) => {
    const MINUTE = 60_000
    const now = Date.now()
    const edge = (daysAgo: number) => Math.floor(now / DAY) * DAY - daysAgo * DAY
    // Six deploys in ten days: one at a bucket's edge on the 90-day charts, and two a minute either side of one
    const deploys: [string, number][] = [
      ['0.9.2', now - 9.5 * DAY],
      ['0.9.3', edge(8) - MINUTE],
      ['0.10.0', edge(6)],
      ['0.9.3', edge(4) + MINUTE],
      ['0.10.1', now - 0.9 * DAY],
      ['1.0.0', now - 0.25 * DAY],
    ]
    await answerApi(page)
    // After answerApi's, so these answer first: an availability SLO, read over the page's range, in days over 90 days
    // and in quarter hours over 24 hours
    const availability = { ...slo, slo_type: 'availability', target: 0.99, objective: 0.99, threshold_ms: null, bad_noun: 'errors' }
    await page.route(
      url => url.pathname.startsWith(`/api/slos/${SLO_ID}/`) || url.pathname === '/api/deployments',
      async route => {
        const url = new URL(route.request().url())
        const json = (body: unknown) => route.fulfill({ contentType: 'application/json', body: JSON.stringify(ok(body)) })
        if (url.pathname === '/api/deployments') {
          return json(deploys.map(([version, at], i) => ({ id: `deploy-${i}`, service: 'checkout', version, deployed_at: new Date(at).toISOString(), source: 'api' })))
        }
        if (url.pathname === `/api/slos/${SLO_ID}/budget`) {
          return json({
            slo: availability,
            service_frozen: false,
            budget: { budget_remaining: 0.4, burn_rate: 0.8, status: 'healthy', sli: 0.993, p99_ms: 640, warming_up: false, burn_windows: [] },
          })
        }
        if (url.pathname === `/api/slos/${SLO_ID}/series`) {
          const days = url.searchParams.get('from') === 'now-90d' ? 90 : 1
          return json(series(Date.now(), days === 90 ? DAY : 15 * MINUTE, undefined, days))
        }
        return route.fallback()
      },
    )
    // "9 Dec 23:59", as the page's clock reads it (UTC here)
    const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
    const two = (n: number) => String(n).padStart(2, '0')
    const when = (t: number) => {
      const d = new Date(t)
      return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${two(d.getUTCHours())}:${two(d.getUTCMinutes())}`
    }

    for (const [range, count] of [
      ['now-90d', 6],
      ['now-24h', 2],
    ] as const) {
      await page.goto(`/slos/${SLO_ID}?from=${range}&to=now`)
      // Error budget left, Availability (SLI), Burn rate and Errors
      await chartsSettled(page, 4)
      for (const chart of [
        page.getByRole('img', { name: /^SLI of / }),
        page.getByRole('img', { name: /^Burn rate of / }),
        page.getByRole('application', { name: /^Errors of / }),
      ]) {
        await chart.scrollIntoViewIfNeeded()
        // Where ECharts draws each deploy's line across the page, from the chart's own scale
        const drawn = chart.locator('[_echarts_instance_]')
        const lines = await drawn.evaluate(async (el, times) => {
          const setup = '/src/lib/echarts-setup.ts'
          const { echarts } = await import(/* @vite-ignore */ setup)
          const instance = echarts.getInstanceByDom(el)
          const box = el.getBoundingClientRect()
          const { min, max } = instance.getOption().xAxis[0]
          return {
            y: box.top + box.height / 2,
            xs: times.filter(t => t >= min && t <= max).map(t => [t, box.left + instance.convertToPixel({ xAxisIndex: 0 }, t)]),
          }
        }, deploys.map(([, at]) => at))
        expect(lines.xs).toHaveLength(count)
        for (const [at, x] of lines.xs as [number, number][]) {
          const [version] = deploys.find(([, t]) => t === at) ?? []
          // Anywhere on the line, a pixel wide
          for (const dx of [-0.5, 0, 0.5]) {
            await page.mouse.move(x + dx, lines.y)
            await expect(chart.getByText(`Deploy ${version} · ${when(at)}`), `${version} at ${dx} px`).toBeVisible()
          }
        }
        await page.mouse.move(0, 0)
      }
    }
  })
})
