import { createRef } from 'react'
import { describe, expect, it } from 'vitest'
import type { CorrectionWindowInfo, SloInfo } from '@/api/client'
import { Modal } from '@/components/Modal'
import { RemoveCorrectionDialog } from '@/components/slo/CorrectionDialogs'
import { RemoveSloDialog } from '@/components/slo/RemoveSloDialog'
import { render, screen } from '@/test/utils'

/**
 * Radix keeps an element that is closing on the page until its closing animation ends (Presence waits for
 * animationend). Under reduced motion index.css cuts every animation to 0.01 ms, and WebKit can fire that
 * animation's events late: a dialog closed with Escape stayed on screen for most of a second in one run. So an
 * element that fades out on close has no closing animation under reduced motion, and Presence takes it out at once.
 * Anywhere else, index.css's 0.01 ms stays: anything waiting on animationend still gets it.
 *
 * The scan below reads each string in src's .ts and .tsx files, tests left out, one string at a time: classes split
 * across strings, and styles in .css files, aren't checked.
 */
const OFF = 'motion-reduce:data-[state=closed]:animate-none'

const sources = import.meta.glob('../../**/*.{ts,tsx}', { query: '?raw', import: 'default', eager: true }) as Record<string, string>
const isTest = (path: string) => /__tests__|\.test\.|\/test\//.test(path)
/**
 * A file's strings and comments: whichever starts first is taken whole, so a quote in a comment doesn't start a
 * string, and two slashes in a string don't start a comment
 */
const STRINGS_AND_COMMENTS = /\/\/[^\n]*|\/\*[\s\S]*?\*\/|'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\[\s\S]|[^`\\])*`/g
/** A file's strings: class lists are written in one */
const strings = (code: string) => (code.match(STRINGS_AND_COMMENTS) ?? []).filter(s => !s.startsWith('/'))
const classesOf = (s: string) => s.split(/[\s'"`]+/)

/** A class's variants (each part before a colon outside brackets) and its utility, without a leading ! */
function splitClass(cls: string): { variants: string[]; utility: string } {
  const variants: string[] = []
  let depth = 0
  let from = 0
  for (let i = 0; i < cls.length; i++) {
    if (cls[i] === '[') depth++
    else if (cls[i] === ']') depth--
    else if (cls[i] === ':' && depth === 0) {
      variants.push(cls.slice(from, i))
      from = i + 1
    }
  }
  return { variants, utility: cls.slice(from).replace(/^!/, '') }
}

/**
 * The animation a class string starts on its element when Radix marks it closed, or null if it starts none: the one
 * it runs closed (data-[state=closed]:animate-…, by name or by [value], else a plain animate-…), when that isn't none
 * and isn't the one it runs open (another state's animate-…, else the plain one). Presence then waits for its
 * animationend. Classes for another element's state (group-…, peer-…) or for one motion setting (motion-safe:…,
 * motion-reduce:…) aren't counted.
 */
function closingAnimation(list: string): string | null {
  let closed: string | undefined
  let plain: string | undefined
  const open: string[] = []
  for (const cls of classesOf(list)) {
    const { variants, utility } = splitClass(cls)
    const name = /^animate-(.+)$/.exec(utility)?.[1]
    if (name === undefined || variants.some(v => /^(group|peer)-|^motion-(safe|reduce)$/.test(v))) continue
    const state = variants.map(v => /^data-\[state=(["']?)([\w-]+)\1\]$/.exec(v)?.[2]).find(s => s !== undefined)
    if (state === 'closed') closed = name
    else if (state !== undefined) open.push(name)
    else plain = name
  }
  const onClose = closed ?? plain
  if (onClose === undefined || onClose === 'none') return null
  return (open.length > 0 ? open : [plain ?? 'none']).some(name => name !== onClose) ? onClose : null
}

const slo: SloInfo = {
  id: 'slo-1',
  name: 'checkout-availability',
  service_name: 'checkout',
  operation_name: 'POST /checkout',
  slo_type: 'availability',
  target: 0.995,
  objective: 0.995,
  threshold_ms: null,
  statement: '99.5% availability',
  statement_short: '99.5%',
  bad_noun: 'failed requests',
  window_days: 30,
}
const correction: CorrectionWindowInfo = {
  id: 'cw-1',
  slo_id: slo.id,
  start: '2026-11-30T10:00:00Z',
  end: '2026-11-30T11:00:00Z',
  reason: 'Load test',
  created_by: 'admin',
  created_at: '2026-11-30T12:00:00Z',
}

/** The overlay Radix puts on the page beside the dialog, open */
const overlay = () => document.body.querySelector(':scope > [data-state="open"]:not([role])')

describe('closing animations under reduced motion', () => {
  it('found the sources', () => {
    expect(Object.keys(sources).length).toBeGreaterThan(100)
  })

  it('finds a closing animation however its classes write it', () => {
    // Put together here, so the stylesheet, which reads this file too, gets no rule for these classes
    const closed = 'data-[state=closed]'
    const open = 'data-[state=open]'
    const cls = (name: string, ...variants: string[]) => [...variants, `animate-${name}`].join(':')
    // Out by name or by value, or a plain one that an open state's overrides
    expect(closingAnimation(`${cls('fade-in', open)} ${cls('fade-out', closed)}`)).toBe('fade-out')
    expect(closingAnimation(cls('[fade-out_150ms_ease-in]', closed))).toBe('[fade-out_150ms_ease-in]')
    expect(closingAnimation(`${cls('fade-out')} ${cls('fade-in', open)}`)).toBe('fade-out')
    expect(closingAnimation(cls('fade-out', 'sm', closed))).toBe('fade-out')
    // None: the same one open and closed, one on opening only, none on close, another element's state, one motion setting
    expect(closingAnimation(cls('fade-in'))).toBeNull()
    expect(closingAnimation(cls('scale-in', open))).toBeNull()
    expect(closingAnimation(`${cls('fade-in', open)} ${cls('none', closed)}`)).toBeNull()
    expect(closingAnimation(cls('fade-out', `group-${closed}`))).toBeNull()
    expect(closingAnimation(cls('fade-out', 'motion-safe', closed))).toBeNull()
  })

  it('each string in src whose classes start an animation on close turns it off under reduced motion', () => {
    const found = Object.entries(sources)
      .filter(([path]) => !isTest(path))
      .flatMap(([path, code]) =>
        strings(code).flatMap(s => {
          const name = closingAnimation(s)
          return name === null ? [] : [{ path: path.replace(/^(\.\.\/)+/, ''), s, name }]
        }),
      )
    // The dialogs' and overlays' fades
    expect(found.map(({ path }) => path)).toContain('ui/motion.ts')
    const missing = found.filter(({ s }) => !classesOf(s).includes(OFF)).map(({ path, name }) => `${path}: ${name}`)
    expect(missing, `add ${OFF} beside the closing animation`).toEqual([])
  })

  it("Modal's overlay and dialog", () => {
    render(
      <Modal open onClose={() => {}} title="Modify target">
        <p>Body</p>
      </Modal>,
    )
    expect(screen.getByRole('dialog', { name: 'Modify target' })).toHaveClass(OFF)
    expect(overlay()).toHaveClass(OFF)
  })

  it("Remove SLO's overlay and dialog", () => {
    render(<RemoveSloDialog open onClose={() => {}} slo={slo} frozen={false} returnFocus={createRef<HTMLElement>()} />)
    expect(screen.getByRole('alertdialog')).toHaveClass(OFF)
    expect(overlay()).toHaveClass(OFF)
  })

  it("Remove correction's overlay and dialog", () => {
    render(<RemoveCorrectionDialog correction={correction} onClose={() => {}} slo={slo} returnFocus={() => null} />)
    expect(screen.getByRole('alertdialog', { name: 'Remove this correction?' })).toHaveClass(OFF)
    expect(overlay()).toHaveClass(OFF)
  })
})
