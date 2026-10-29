import { useEffect } from 'react'
import { useSearchParams } from 'react-router-dom'
import { useTheme } from '@/contexts/ThemeContext'
import { cn } from '@/lib/utils'
import { SECTIONS } from './sections'

/**
 * Every shared component, live, in the current theme: the design system page
 * rebuilt from the real code. Development builds only (/dev/ui).
 *
 * `?theme=light|dark` picks the theme and `?section=<id>` shows one section,
 * so the screenshot tests can load a stable view.
 */
export function Gallery() {
  const [params, setParams] = useSearchParams()
  const { resolvedTheme, setTheme } = useTheme()
  const theme = params.get('theme')
  const only = params.get('section')

  useEffect(() => {
    if (theme === 'light' || theme === 'dark') setTheme(theme)
  }, [theme, setTheme])

  const sections = only ? SECTIONS.filter(s => s.id === only) : SECTIONS

  const pick = (next: 'light' | 'dark') => {
    setTheme(next)
    setParams(p => {
      p.set('theme', next)
      return p
    }, { replace: true })
  }

  return (
    <div className="min-h-screen bg-bg text-text">
      <header className="sticky top-0 z-10 border-b border-line bg-surface">
        <div className="mx-auto flex max-w-5xl flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3">
          <h1 className="text-[15px] font-semibold">UI gallery</h1>
          <span className="text-xs text-text-3">src/ui · development only</span>
          <div role="group" aria-label="Theme" className="ml-auto inline-flex rounded-lg border border-line-strong p-0.5">
            {(['light', 'dark'] as const).map(t => (
              <button
                key={t}
                type="button"
                aria-pressed={resolvedTheme === t}
                onClick={() => pick(t)}
                className={cn(
                  'h-[26px] rounded-md px-2.5 text-xs capitalize',
                  resolvedTheme === t ? 'bg-accent-soft font-medium text-accent-text' : 'text-text-2 hover:text-text',
                )}
              >
                {t}
              </button>
            ))}
          </div>
        </div>
        {!only && (
          <nav aria-label="Sections" className="mx-auto flex max-w-5xl gap-3 overflow-x-auto px-4 pb-2 text-xs">
            {SECTIONS.map(s => (
              <a key={s.id} href={`#${s.id}`} className="whitespace-nowrap text-text-2 hover:text-accent-text">
                {s.title}
              </a>
            ))}
          </nav>
        )}
      </header>
      <main className="mx-auto max-w-5xl space-y-10 px-4 py-6">
        {sections.map(({ id, title, lede, Component }) => (
          <section key={id} id={id} data-gallery-section={id} aria-labelledby={`${id}-h`} className="scroll-mt-28">
            <h2 id={`${id}-h`} className="text-lg font-semibold">
              {title}
            </h2>
            {lede && <p className="mb-4 mt-1 max-w-3xl text-[13px] text-text-2">{lede}</p>}
            <Component />
          </section>
        ))}
      </main>
    </div>
  )
}
