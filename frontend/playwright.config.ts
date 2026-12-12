import { defineConfig } from '@playwright/test'

// Screenshot tests for the dev-only component gallery (/dev/ui). The gallery exists only
// in development builds, so the tests run against the Vite dev server. A page's layout
// checks run there too, with its API answered in the test (e2e/slo-drill.spec.ts).
//
// Baselines are Linux renders from the official Playwright image: the system font stack
// renders differently on macOS. Run them with `npm run screens` / `npm run screens:update`
// (scripts/screens.sh runs the tests in that image); CI runs in the same image.

const PORT = 5173
const CI = !!process.env.CI

export default defineConfig({
  testDir: './e2e',
  outputDir: './test-results',
  // e2e/__screenshots__/desktop/basics-light.png
  snapshotPathTemplate: '{testDir}/__screenshots__/{projectName}/{arg}{ext}',
  fullyParallel: true,
  forbidOnly: CI,
  retries: 0,
  // A missing baseline is a failure, never written implicitly: baselines come only from
  // `npm run screens:update`, so a run on macOS can't produce baselines CI won't match.
  updateSnapshots: 'none',
  reporter: CI ? [['list'], ['html', { open: 'never' }]] : 'list',
  expect: {
    toHaveScreenshot: {
      animations: 'disabled',
      caret: 'hide',
      scale: 'css',
      maxDiffPixelRatio: 0.01,
    },
  },
  use: {
    baseURL: `http://localhost:${PORT}`,
    browserName: 'chromium',
    locale: 'en-US',
    timezoneId: 'UTC',
    reducedMotion: 'reduce',
  },
  projects: [
    { name: 'desktop', use: { viewport: { width: 1280, height: 900 } } },
    { name: 'phone', use: { viewport: { width: 390, height: 844 } } },
    // Closing from the keyboard under reduced motion, where WebKit's late animation events once kept a closed
    // dialog on screen (e2e/closing.spec.ts). The baselines are Chromium's: the gallery doesn't run here.
    {
      name: 'webkit',
      testMatch: 'closing.spec.ts',
      use: { browserName: 'webkit', viewport: { width: 1280, height: 900 } },
    },
  ],
  webServer: {
    command: `npm run dev -- --port ${PORT} --strictPort`,
    url: `http://localhost:${PORT}/dev/ui`,
    reuseExistingServer: !CI,
    timeout: 120_000,
  },
})
