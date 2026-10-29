import fs from 'node:fs'
import path from 'node:path'
import { test as base, expect, type ConsoleMessage, type Page } from '@playwright/test'

// One screenshot per gallery section, per theme, per viewport (the projects in
// playwright.config.ts). Sections are discovered from the page, so a new section needs no
// change here: run `npm run screens:update` to add its baselines.

const THEMES = ['light', 'dark'] as const
type Theme = (typeof THEMES)[number]
type Size = { width: number; height: number }

const SECTION = '[data-gallery-section]'

// The dev server proxies these to a backend that isn't running under the tests. The errors
// those requests log, and websocket noise, aren't the gallery's.
const BACKEND_PATH = /^\/(api|health|ws)(\/|$)/
const URL_IN_TEXT = /\b(?:https?|wss?):\/\/[^\s'")]+/g

function isBackendNoise(msg: ConsoleMessage): boolean {
  if (/websocket/i.test(msg.text())) return true
  const urls = [msg.location().url, ...(msg.text().match(URL_IN_TEXT) ?? [])]
  return urls.some(url => {
    try {
      return BACKEND_PATH.test(new URL(url).pathname)
    } catch {
      return false
    }
  })
}

// Every test fails on console errors or uncaught exceptions from the gallery itself.
const test = base.extend<{ consoleErrors: string[] }>({
  consoleErrors: [
    // `provide`, not the usual `use`: the react-hooks lint rule reads `use()` as a hook.
    async ({ page }, provide) => {
      const errors: string[] = []
      page.on('console', msg => {
        if (msg.type() === 'error' && !isBackendNoise(msg)) errors.push(msg.text())
      })
      page.on('pageerror', err => errors.push(`Uncaught ${err.name}: ${err.message}`))
      await provide(errors)
      expect(errors, 'console errors on /dev/ui').toEqual([])
    },
    { auto: true },
  ],
})

async function openGallery(page: Page, theme: Theme, section?: string) {
  const query = new URLSearchParams({ theme })
  if (section) query.set('section', section)
  await page.goto(`/dev/ui?${query}`)
  // The gallery applies `?theme=` from an effect after the first render.
  const html = page.locator('html')
  if (theme === 'dark') await expect(html).toHaveClass(/\bdark\b/)
  else await expect(html).not.toHaveClass(/\bdark\b/)
  await expect(page.locator(SECTION).first()).toBeVisible()
  await page.waitForLoadState('networkidle')
  await page.evaluate(() => document.fonts.ready.then(() => undefined))
  await settleCanvases(page)
}

/** Charts draw on canvas over several frames and animate in: wait until no canvas changes. */
async function settleCanvases(page: Page) {
  if ((await page.locator('canvas').count()) === 0) return
  let previous = ''
  await expect
    .poll(
      async () => {
        const current = await page.evaluate(() =>
          Array.from(document.querySelectorAll('canvas'), canvas => {
            const data = canvas.toDataURL()
            let hash = 0
            for (let i = 0; i < data.length; i++) hash = (hash * 31 + data.charCodeAt(i)) | 0
            return `${canvas.width}x${canvas.height}:${hash}`
          }).join('|'),
        )
        const settled = current === previous
        previous = current
        return settled
      },
      { message: 'charts finished drawing', intervals: [300], timeout: 15_000 },
    )
    .toBe(true)
}

/**
 * Grow the viewport to the page's height, so a tall section is captured without scrolling:
 * scrolled, the gallery's sticky header would cover the top of the section.
 */
async function fitViewportToPage(page: Page, viewport: Size) {
  const height = await page.evaluate(() => document.documentElement.scrollHeight)
  if (height <= viewport.height) return
  await page.setViewportSize({ width: viewport.width, height })
  await settleCanvases(page)
}

/** On `screens:update`, delete the baselines of sections that no longer exist. */
function pruneStaleBaselines(theme: Theme, ids: string[]) {
  const info = test.info()
  if (info.config.updateSnapshots === 'none' || info.config.updateSnapshots === 'default') return
  const dir = path.dirname(info.snapshotPath(`${ids[0]}-${theme}.png`, { kind: 'screenshot' }))
  const keep = new Set(ids.map(id => `${id}-${theme}.png`))
  for (const file of fs.existsSync(dir) ? fs.readdirSync(dir) : []) {
    if (file.endsWith(`-${theme}.png`) && !keep.has(file)) {
      fs.rmSync(path.join(dir, file))
      console.log(`Removed stale baseline ${path.relative(process.cwd(), path.join(dir, file))}`)
    }
  }
}

function startingViewport(page: Page): Size {
  const viewport = page.viewportSize()
  if (!viewport) throw new Error('the projects in playwright.config.ts must set a viewport')
  return viewport
}

for (const theme of THEMES) {
  test(`every section matches its screenshot (${theme})`, async ({ page }) => {
    const viewport = startingViewport(page)
    await page.emulateMedia({ colorScheme: theme })
    await openGallery(page, theme)

    const ids = await page.locator(SECTION).evaluateAll(els => els.map(el => el.getAttribute('data-gallery-section') ?? ''))
    expect(ids.length, 'gallery sections').toBeGreaterThan(0)
    // Ids name the baseline files: lowercase slugs, one section each.
    for (const id of ids) expect(id, 'section id').toMatch(/^[a-z0-9]+(-[a-z0-9]+)*$/)
    expect(new Set(ids).size, `duplicate section ids in ${ids.join(', ')}`).toBe(ids.length)

    // Each section alone (`?section=`), at the top of the page, in a viewport tall enough
    // for it: the section's own view, with nothing scrolled under the sticky header.
    for (const id of ids) {
      await test.step(id, async () => {
        await page.setViewportSize(viewport)
        await openGallery(page, theme, id)
        const section = page.locator(SECTION)
        await expect(section).toHaveCount(1)
        await fitViewportToPage(page, viewport)
        await expect.soft(section, `${id}, ${theme}`).toHaveScreenshot(`${id}-${theme}.png`)
      })
    }

    pruneStaleBaselines(theme, ids)
  })
}

test('the page never scrolls sideways', async ({ page }) => {
  // The design allows sideways scrolling only inside a table's own scroll container.
  await page.emulateMedia({ colorScheme: 'light' })
  await openGallery(page, 'light')
  const overflow = await page.evaluate(() => {
    const doc = document.scrollingElement ?? document.documentElement
    const width = window.innerWidth
    if (doc.scrollWidth <= width) return null
    // Name the elements that stick out and aren't inside a scroll container of their own.
    const clips = (el: Element) => ['auto', 'scroll', 'hidden', 'clip'].includes(getComputedStyle(el).overflowX)
    const offenders: string[] = []
    for (const el of Array.from(document.body.querySelectorAll('*'))) {
      if (el.getBoundingClientRect().right <= width + 0.5) continue
      let parent = el.parentElement
      while (parent && parent !== document.body && !clips(parent)) parent = parent.parentElement
      if (parent && parent !== document.body) continue
      const section = el.closest('[data-gallery-section]')?.getAttribute('data-gallery-section') ?? 'page'
      const classes = Array.from(el.classList).slice(0, 4).join('.')
      offenders.push(`${section}: <${el.tagName.toLowerCase()}${classes ? `.${classes}` : ''}>`)
    }
    return { scrollWidth: doc.scrollWidth, innerWidth: width, offenders: offenders.slice(0, 10) }
  })
  expect(overflow, 'the page is wider than the viewport').toBeNull()
})
