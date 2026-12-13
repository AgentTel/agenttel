import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { describe, it, expect } from 'vitest'

/**
 * The web image and CI build the frontend on the same Node release, and that release is one every
 * installed package accepts (its `engines.node`), so `npm ci` prints no EBADENGINE warning.
 */
const here = dirname(fileURLToPath(import.meta.url))
const read = (relative: string) => readFileSync(join(here, relative), 'utf8')

const dockerfile = read('../../Dockerfile')
const ciWorkflow = read('../../../.github/workflows/ci.yml')
const lock = JSON.parse(read('../../package-lock.json')) as {
  packages: Record<string, { engines?: { node?: string } }>
}

const image = /^FROM node:([\d.]+)-alpine(@sha256:[0-9a-f]{64})? AS build$/m.exec(dockerfile)
const imageNode = image?.[1]

/** The `node-version` of each step in a workflow, quoted or not. */
function nodeVersions(workflow: string): string[] {
  return [...workflow.matchAll(/node-version:[ \t]*(.*)/g)].map(m =>
    m[1]
      .replace(/\s+#.*$/, '')
      .trim()
      .replace(/^(['"])(.*)\1$/, '$2'),
  )
}

/** How many steps in a workflow set up Node. */
function setupNodeSteps(workflow: string): number {
  return [...workflow.matchAll(/uses:\s*['"]?actions\/setup-node@/g)].length
}

const ciNodes = nodeVersions(ciWorkflow)

type Version = [number, number, number]

function compare(a: Version, b: Version): number {
  return a[0] - b[0] || a[1] - b[1] || a[2] - b[2]
}

/**
 * One comparator of a semver range: `>=1.2`, `>1`, `<2`, `<=1.2.3`, `^1.2.3`, `~1.2`, `14`, `20.x`, `*`.
 * A partial version stands for the versions it names: `>18` is `>=19.0.0` and `<=1.2` is `<1.3.0`.
 */
function meets(version: Version, comparator: string): boolean {
  if (comparator === '*' || comparator === 'x') return true
  const m = /^(>=|<=|>|<|\^|~)?v?(\d+)(?:\.(\d+|x|\*))?(?:\.(\d+|x|\*))?$/.exec(comparator)
  if (!m) throw new Error(`unread range: ${comparator}`)
  const [, op, major, rawMinor, rawPatch] = m
  const minor = rawMinor === undefined || /^[x*]$/.test(rawMinor) ? undefined : rawMinor
  const patch = minor === undefined || rawPatch === undefined || /^[x*]$/.test(rawPatch) ? undefined : rawPatch
  const low: Version = [Number(major), Number(minor ?? 0), Number(patch ?? 0)]
  // The first version after the ones the comparator's version (with its caret or tilde) names.
  let high: Version
  if (op === '^') {
    if (low[0] === 0) throw new Error(`unread range: ${comparator}`)
    high = [low[0] + 1, 0, 0]
  } else if (minor === undefined) {
    high = [low[0] + 1, 0, 0]
  } else if (patch === undefined || op === '~') {
    high = [low[0], low[1] + 1, 0]
  } else {
    high = [low[0], low[1], low[2] + 1]
  }
  switch (op) {
    case '>=':
      return compare(version, low) >= 0
    case '>':
      return compare(version, high) >= 0
    case '<':
      return compare(version, low) < 0
    case '<=':
      return compare(version, high) < 0
    default:
      return compare(version, low) >= 0 && compare(version, high) < 0
  }
}

function satisfies(version: string, range: string): boolean {
  const [major = 0, minor = 0, patch = 0] = version.split('.').map(Number)
  const v: Version = [major, minor, patch]
  return range.split('||').some(alternative =>
    alternative
      .trim()
      .replace(/(>=|<=|>|<|\^|~)\s+/g, '$1')
      .split(/\s+/)
      .filter(Boolean)
      .every(comparator => meets(v, comparator)),
  )
}

describe('the Node release the frontend builds on', () => {
  it('the web image names it by its full version, pinned by digest', () => {
    expect(imageNode).toMatch(/^\d+\.\d+\.\d+$/)
    expect(image?.[2]).toBeDefined()
  })

  it('every CI job sets up the same version as the web image', () => {
    expect(ciNodes.length).toBeGreaterThanOrEqual(1)
    expect(ciNodes.length).toBe(setupNodeSteps(ciWorkflow))
    for (const node of ciNodes) expect(node).toBe(imageNode)
  })

  it('reads every way a workflow writes the version', () => {
    const workflow = [
      '- uses: actions/setup-node@v4',
      '  with:',
      '    node-version: "20.20.2"',
      "- uses: 'actions/setup-node@v4'",
      '  with:',
      "    node-version: '20'",
      '- uses: actions/setup-node@v4',
      '  with:',
      '    node-version: 20  # the major only',
      '- uses: actions/setup-node@v4',
    ].join('\n')
    expect(nodeVersions(workflow)).toEqual(['20.20.2', '20', '20'])
    expect(setupNodeSteps(workflow)).toBe(4)
  })

  it('every package in package-lock.json accepts it', () => {
    expect(imageNode).toBeDefined()
    const refused = Object.entries(lock.packages)
      .filter(([, pkg]) => pkg.engines?.node !== undefined)
      .filter(([, pkg]) => !satisfies(imageNode ?? '', pkg.engines!.node!))
      .map(([name, pkg]) => `${name} (${pkg.engines!.node})`)
    expect(refused).toEqual([])
  })

  it('reads the ranges the way npm does', () => {
    expect(satisfies('20.11.1', '^20.19.0 || ^22.13.0 || >=24')).toBe(false)
    expect(satisfies('20.19.0', '^20.19.0 || ^22.13.0 || >=24')).toBe(true)
    expect(satisfies('21.0.0', '^20.19.0 || ^22.13.0 || >=24')).toBe(false)
    expect(satisfies('20.20.2', '>=16 || 14 >=14.17')).toBe(true)
    expect(satisfies('14.16.0', '>=16 || 14 >=14.17')).toBe(false)
    expect(satisfies('20.20.2', '>= 0.8')).toBe(true)
    expect(satisfies('20.20.2', '>=v12.22.7')).toBe(true)
    expect(satisfies('20.20.2', '18 || 20 || >=22')).toBe(true)
    expect(satisfies('21.1.0', '18 || 20 || >=22')).toBe(false)
    expect(satisfies('20.20.2', '*')).toBe(true)
    expect(satisfies('20.20.2', '>18')).toBe(true)
    expect(satisfies('18.0.0', '>18')).toBe(false)
    expect(satisfies('20.20.2', '>=18 <21')).toBe(true)
    expect(satisfies('21.0.0', '>=18 <21')).toBe(false)
    expect(satisfies('20.20.2', '<=20.20.2')).toBe(true)
    expect(satisfies('20.20.3', '<=20.20.2')).toBe(false)
    expect(satisfies('20.20.2', '~20.20.1')).toBe(true)
    expect(satisfies('20.21.0', '~20.20.1')).toBe(false)
    expect(satisfies('20.20.2', '20.x')).toBe(true)
    expect(satisfies('21.0.0', '20.x')).toBe(false)
    expect(() => satisfies('18.5.0', '18 - 22')).toThrow('unread range')
  })
})
