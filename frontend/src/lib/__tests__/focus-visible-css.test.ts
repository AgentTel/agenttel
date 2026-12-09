import { describe, expect, it } from 'vitest'
import postcss from 'postcss'
import tailwindcss from 'tailwindcss'
import config, { focusVisibleAttribute } from '../../../postcss.config.js'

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
