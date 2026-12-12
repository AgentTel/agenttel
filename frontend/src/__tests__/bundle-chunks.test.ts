import { execFileSync } from 'node:child_process'
import { mkdtempSync, readdirSync, rmSync, statSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, it, expect } from 'vitest'

/**
 * `npm run build` warns about any JS chunk over 500 kB after minification (Vite's default
 * build.chunkSizeWarningLimit, which vite.config.ts leaves as it is). This runs the same `vite build`
 * into a scratch folder and checks no chunk is over that size.
 */
const LIMIT_KB = 500
const root = join(dirname(fileURLToPath(import.meta.url)), '../..')

function chunkSizes(): Record<string, number> {
  const outDir = mkdtempSync(join(tmpdir(), 'bundle-chunks-'))
  try {
    // In a process of its own, as `npm run build` runs it: Vite's bundler needs Node's globals, not
    // jsdom's, and production picks React's production build. The open-source bundle, with no extension.
    execFileSync(process.execPath, [join(root, 'node_modules/vite/bin/vite.js'), 'build', '--outDir', outDir, '--logLevel', 'error'], {
      cwd: root,
      env: { ...process.env, NODE_ENV: 'production', AGENTTEL_EXTENSIONS: '' },
      stdio: 'pipe',
    })
    const assets = join(outDir, 'assets')
    const sizes: Record<string, number> = {}
    for (const name of readdirSync(assets)) {
      if (name.endsWith('.js')) sizes[name] = statSync(join(assets, name)).size / 1000
    }
    return sizes
  } finally {
    rmSync(outDir, { recursive: true, force: true })
  }
}

describe('the production bundle', () => {
  it(`has no JS chunk over ${LIMIT_KB} kB`, () => {
    const sizes = chunkSizes()
    expect(Object.keys(sizes).length).toBeGreaterThan(1)
    const large = Object.entries(sizes)
      .filter(([, kb]) => kb > LIMIT_KB)
      .map(([name, kb]) => `${name} ${kb.toFixed(1)} kB`)
    expect(large).toEqual([])
  }, 180_000)
})
