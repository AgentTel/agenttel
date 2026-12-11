import { beforeAll, describe, expect, it } from 'vitest'
import postcss from 'postcss'
import tailwindcss from 'tailwindcss'
import config, { focusVisibleAttribute } from '../../../postcss.config.js'
import indexCss from '../../styles/index.css?raw'

/**
 * Where a browser doesn't take focus()'s focusVisible, lib/focus.ts's takesFocus marks the element [data-focus-visible]
 * instead: the app's CSS (postcss.config.js) makes every :focus-visible rule select it that way too, so the element
 * draws its own ring.
 */
const run = async (css: string) => (await postcss([focusVisibleAttribute()]).process(css, { from: undefined })).css

describe('the focus-visible attribute in the CSS', () => {
  it('adds a copy of each selector with :focus-visible, the attribute in its place, and leaves the rest', async () => {
    expect(await run('.a:focus-visible { outline: 2px solid } .b:hover { color: red }')).toBe(
      '.a:focus-visible, .a[data-focus-visible] { outline: 2px solid } .b:hover { color: red }',
    )
    expect(await run('.a, .b:focus-visible > td { color: red }')).toBe('.a, .b:focus-visible > td, .b[data-focus-visible] > td { color: red }')
  })

  it("leaves a class name that holds the words alone, as Tailwind's escaped variants do", async () => {
    expect(await run('.focus-visible\\:outline-2:focus-visible { outline-width: 2px }')).toBe(
      '.focus-visible\\:outline-2:focus-visible, .focus-visible\\:outline-2[data-focus-visible] { outline-width: 2px }',
    )
    expect(await run('.x:focus-visible-ish, .y:focus-within { color: red }')).toBe('.x:focus-visible-ish, .y:focus-within { color: red }')
  })

  it('leaves a selector with it inside :not() as it is: its copy would select more', async () => {
    expect(await run('.a:not(:focus-visible) { outline: none }')).toBe('.a:not(:focus-visible) { outline: none }')
  })

  it("covers each way the app's classes write a ring: a variant, an arbitrary one, peer-, group- and has-", async () => {
    const classes = [
      'focus-visible:outline-2',
      '[&:focus-visible>td:first-child]:shadow-[inset_2px_0_0_red]',
      'peer-focus-visible:outline',
      'group-focus-visible:opacity-100',
      'has-[:focus-visible]:outline',
    ]
    const tailwind = tailwindcss({ content: [{ raw: `<div class="${classes.join(' ')}"></div>`, extension: 'html' }], corePlugins: { preflight: false } })
    const css = (await postcss([tailwind, focusVisibleAttribute()]).process('@tailwind utilities;', { from: undefined })).css
    const rules: postcss.Rule[] = []
    postcss.parse(css).walkRules(rule => {
      if (rule.selector.includes('focus-visible')) rules.push(rule)
    })
    expect(rules).toHaveLength(classes.length)
    for (const rule of rules) {
      expect(rule.selectors).toHaveLength(2)
      const [own, copy] = rule.selectors
      expect(own).toMatch(/(?<!\\):focus-visible/)
      expect(copy).not.toMatch(/(?<!\\):focus-visible/)
      expect(copy.replace('[data-focus-visible]', ':focus-visible')).toBe(own)
      // The escaped class name, with the words in it, is untouched
      const escaped = (s: string) => s.match(/\\:focus-visible/g)?.length ?? 0
      expect(escaped(copy)).toBe(escaped(own))
    }
  })

  it("runs in the app's own CSS after Tailwind and before Autoprefixer", () => {
    expect(config.plugins.map((p: { postcssPlugin?: string }) => p.postcssPlugin)).toEqual(['tailwindcss', 'focus-visible-attribute', 'autoprefixer'])
  })
})

/**
 * The ring of a control with none of its own (a plain <button>, as the sidebar's Change password is), in the CSS the app
 * ships: styles/index.css through the app's own PostCSS plugins, Tailwind's preflight and utilities with it.
 */
describe("the app's ring for a control with none of its own", () => {
  let rules: postcss.Rule[] = []
  beforeAll(async () => {
    const css = (await postcss(config.plugins).process(indexCss, { from: 'src/styles/index.css' })).css
    rules = []
    postcss.parse(css).walkRules(rule => {
      rules.push(rule)
    })
  }, 60_000)
  const declarations = (rule: postcss.Rule | undefined) =>
    Object.fromEntries((rule?.nodes ?? []).flatMap(node => (node.type === 'decl' ? [[node.prop, node.value]] : [])))
  /** Rules a class of the app's draws an outline with: Tailwind's utilities, outline-none and each ring of its own. */
  const classOutlines = () =>
    rules.filter(rule => rule.selector.startsWith('.') && Object.keys(declarations(rule)).some(prop => prop.startsWith('outline')))

  it("is the design system's, 2 px of accent 2 px out, on :focus-visible and on the attribute, with no specificity", () => {
    const ring = rules.find(rule => rule.selectors.includes(':where(:focus-visible)'))
    expect(ring?.selectors).toEqual([':where(:focus-visible)', ':where([data-focus-visible])'])
    expect(declarations(ring)).toEqual({ outline: '2px solid var(--accent)', 'outline-offset': '2px' })
    // No browser's ring stands in for it anywhere: the one it took the place of was outline: auto in the browser's colour
    expect(rules.filter(rule => /focus-ring-color/.test(rule.toString()))).toEqual([])
  })

  it("is drawn in Firefox too, over preflight's :-moz-focusring, and before every class's outline, which still wins", () => {
    // Preflight's draws the browser's ring in Firefox with a pseudo-class's specificity, more than the ring's :where();
    // the app's comes after it with the same specificity, and before the utilities
    const firefox = rules.filter(rule => rule.selector === ':-moz-focusring')
    expect(firefox.map(declarations)).toEqual([{ outline: 'auto' }, { outline: '2px solid var(--accent)' }])
    const own = classOutlines()
    expect(own.map(rule => rule.selector)).toEqual(expect.arrayContaining(['.outline-none']))
    const at = (rule: postcss.Rule) => rules.indexOf(rule)
    expect(own.filter(rule => at(rule) < at(firefox[1]!)).map(rule => rule.selector)).toEqual([])
  })
})
