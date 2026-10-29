import { useId } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { cn } from '@/lib/utils'
import { groupNav, type SettingsNavEntry } from './sections'

/**
 * The section list: grouped links down the left on a wide screen, one select on a
 * phone (under 640 px) so the content keeps the whole width.
 */
export function SettingsNav({ entries, current }: { entries: SettingsNavEntry[]; current: string }) {
  const navigate = useNavigate()
  const base = useId()
  const groups = groupNav(entries)
  const currentTo = entries.find(e => e.section === current)?.to

  const option = (e: SettingsNavEntry) => <option key={e.to} value={e.to}>{e.label}</option>

  return (
    <>
      <select
        aria-label="Settings section"
        value={currentTo}
        onChange={e => navigate(e.target.value)}
        className="h-control w-full rounded-lg border border-line-strong bg-surface px-2.5 text-[13px] text-text sm:hidden"
      >
        {groups.map(g => g.group
          ? <optgroup key={g.group} label={g.group}>{g.entries.map(option)}</optgroup>
          : g.entries.map(option))}
      </select>

      <nav aria-label="Settings" className="hidden w-48 flex-none sm:sticky sm:top-4 sm:block sm:self-start">
        {groups.map((g, i) => {
          const headingId = `${base}-${i}`
          return (
            <div key={g.group ?? `top-${i}`} className={cn(i > 0 && 'mt-4')}>
              {g.group && (
                <p id={headingId} className="mb-1 px-2.5 text-[11px] font-medium uppercase tracking-wide text-text-3">
                  {g.group}
                </p>
              )}
              <ul aria-labelledby={g.group ? headingId : undefined} className="space-y-0.5">
                {g.entries.map(e => {
                  const selected = e.section === current
                  return (
                    <li key={e.to}>
                      <Link
                        to={e.to}
                        aria-current={selected ? 'page' : undefined}
                        className={cn(
                          'block rounded-md px-2.5 py-1.5 text-[13px] transition-colors',
                          'focus-visible:outline focus-visible:outline-2 focus-visible:-outline-offset-2 focus-visible:outline-accent',
                          selected ? 'bg-accent-soft font-medium text-accent-text' : 'text-text-2 hover:bg-surface-2 hover:text-text',
                        )}
                      >
                        {e.label}
                      </Link>
                    </li>
                  )
                })}
              </ul>
            </div>
          )
        })}
      </nav>
    </>
  )
}
