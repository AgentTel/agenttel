import tailwindcss from 'tailwindcss'
import autoprefixer from 'autoprefixer'

// A :focus-visible not inside a class name (Tailwind escapes the colon in one: .focus-visible\:outline) and not part of
// a longer name
const FOCUS_VISIBLE = /(?<!\\):focus-visible(?![\w-])/g

/**
 * Each rule in the app's CSS that a :focus-visible selects also selects the same element marked [data-focus-visible]:
 * lib/focus.ts's takesFocus marks it so, for as long as its ring is to show, in a browser that doesn't take focus()'s
 * focusVisible. That way the element draws its own ring, whichever rule draws it (focus-visible:outline-2, an arbitrary
 * [&:focus-visible>td]:..., peer-focus-visible:..., has-[:focus-visible]:...). A copy of the selector is added beside
 * it, with the same specificity, rather than an :is(), so a browser that knows :focus-visible keeps the rule. A selector
 * that has it inside :not() is left as it is: its copy would match more, not the same.
 */
export function focusVisibleAttribute() {
  return {
    postcssPlugin: 'focus-visible-attribute',
    OnceExit(root) {
      root.walkRules(rule => {
        const copies = rule.selectors
          .filter(selector => selector.match(FOCUS_VISIBLE) && !/:not\([^)]*:focus-visible/.test(selector))
          .map(selector => selector.replace(FOCUS_VISIBLE, '[data-focus-visible]'))
        if (copies.length) rule.selectors = [...rule.selectors, ...copies]
      })
    },
  }
}
focusVisibleAttribute.postcss = true

export default {
  plugins: [tailwindcss(), focusVisibleAttribute(), autoprefixer()],
}
