import { execFile } from 'node:child_process'
import { mkdtempSync, readdirSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'
import { describe, it, expect } from 'vitest'

/**
 * `npm run build` warns about any JS chunk over 500 kB after minification (Vite's default
 * build.chunkSizeWarningLimit, which vite.config.ts leaves as it is). This runs the same `vite build`
 * into a scratch folder and checks no chunk is over that size.
 */
const LIMIT_KB = 500
const root = join(dirname(fileURLToPath(import.meta.url)), '../..')

// vite.config.ts's build, with one more entry when `extraEntry` is given: a module with that source.
const BUILD = `
import { build } from 'vite'
const [root, outDir, extraEntry] = process.argv.slice(1)
const id = '\\0extra-entry'
await build({
  root,
  configFile: root + '/vite.config.ts',
  logLevel: 'error',
  build: {
    outDir,
    emptyOutDir: true,
    rollupOptions: extraEntry ? { input: { index: root + '/index.html', extra: 'extra-entry' } } : {},
  },
  plugins: extraEntry
    ? [{ name: 'extra-entry', resolveId: s => (s === 'extra-entry' ? id : null), load: i => (i === id ? extraEntry : null) }]
    : [],
})
`

/** Builds the bundle and returns each JS chunk's source, by file name. */
async function buildChunks(extraEntry = ''): Promise<Record<string, string>> {
  const outDir = mkdtempSync(join(tmpdir(), 'bundle-chunks-'))
  try {
    // In a process of its own, as `npm run build` runs it: Vite's bundler needs Node's globals, not
    // jsdom's, and production picks React's production build. The open-source bundle, with no extension.
    // Awaited, not run synchronously: a build can outlast the 60 s Vitest gives a worker to hear back
    // from the runner, and a blocked worker reports that as an unhandled error, failing the run.
    await promisify(execFile)(process.execPath, ['--input-type=module', '-e', BUILD, root, outDir, extraEntry], {
      cwd: root,
      env: { ...process.env, NODE_ENV: 'production', AGENTTEL_EXTENSIONS: '' },
      maxBuffer: 64 * 1024 * 1024,
    })
    const assets = join(outDir, 'assets')
    const chunks: Record<string, string> = {}
    for (const name of readdirSync(assets)) {
      if (name.endsWith('.js')) chunks[name] = readFileSync(join(assets, name), 'utf8')
    }
    return chunks
  } finally {
    rmSync(outDir, { recursive: true, force: true })
  }
}

/** The chunks each chunk imports statically (`import ... from "./x.js"`, `import "./x.js"`). */
function staticImports(chunks: Record<string, string>): Record<string, string[]> {
  const graph: Record<string, string[]> = {}
  for (const [name, source] of Object.entries(chunks)) {
    graph[name] = [...source.matchAll(/(?:\bfrom|\bimport)\s*["']\.\/([^"']+\.js)["']/g)].map(m => m[1])
  }
  return graph
}

/** One cycle of static imports between chunks, as chunk names, or [] when there is none. */
function findCycle(graph: Record<string, string[]>): string[] {
  const done = new Set<string>()
  const path: string[] = []
  const visit = (name: string): string[] => {
    const at = path.indexOf(name)
    if (at >= 0) return [...path.slice(at), name]
    if (done.has(name)) return []
    path.push(name)
    for (const next of graph[name] ?? []) {
      const cycle = visit(next)
      if (cycle.length) return cycle
    }
    path.pop()
    done.add(name)
    return []
  }
  for (const name of Object.keys(graph)) {
    const cycle = visit(name)
    if (cycle.length) return cycle
  }
  return []
}

describe('the production bundle', () => {
  it(`has no JS chunk over ${LIMIT_KB} kB`, async () => {
    const chunks = await buildChunks()
    expect(Object.keys(chunks).length).toBeGreaterThan(1)
    const large = Object.entries(chunks)
      .map(([name, source]) => [name, Buffer.byteLength(source) / 1000] as const)
      .filter(([, kb]) => kb > LIMIT_KB)
      .map(([name, kb]) => `${name} ${kb.toFixed(1)} kB`)
    expect(large).toEqual([])
  }, 180_000)

  // A chunk that imports itself through others runs a module before the ones it needs, and the app
  // fails to start. An extension may use the full `echarts-for-react`, which imports all of `echarts`.
  it('has no cycle of imports between chunks, also with the full echarts-for-react', async () => {
    for (const extraEntry of ['', "export { default } from 'echarts-for-react'"]) {
      const graph = staticImports(await buildChunks(extraEntry))
      expect(Object.keys(graph).length).toBeGreaterThan(1)
      expect(findCycle(graph)).toEqual([])
    }
  }, 360_000)

  it('finds a cycle between chunks', () => {
    expect(findCycle({ 'a.js': ['b.js'], 'b.js': ['a.js'] })).toEqual(['a.js', 'b.js', 'a.js'])
    expect(findCycle({ 'a.js': ['b.js', 'c.js'], 'b.js': ['c.js'], 'c.js': [] })).toEqual([])
    expect(staticImports({ 'a.js': 'import{x as y}from"./b.js";import"./c.js";import("./d.js")' })).toEqual({
      'a.js': ['b.js', 'c.js'],
    })
  })
})
