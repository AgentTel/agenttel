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
 * animation's events late: a dialog closed with Escape stayed on screen until something else happened on the
 * page. So an element that fades out on close has no closing animation under reduced motion, and Presence
 * takes it out at once. Anywhere else, index.css's 0.01 ms stays: anything waiting on animationend still gets it.
 */
const OFF = 'motion-reduce:data-[state=closed]:animate-none'

const sources = import.meta.glob('../../**/*.{ts,tsx}', { query: '?raw', import: 'default', eager: true }) as Record<string, string>
const isTest = (path: string) => /__tests__|\.test\.|\/test\//.test(path)
/** A closing animation on the element itself, other than animate-none (group-data-… would be a child's) */
const CLOSING = /(?<![\w-])data-\[state=closed\]:animate-(?!none(?![\w-]))[\w-]+/
/** Every string in a file: class lists are written in one */
const STRINGS = /'[^'\n]*'|"[^"\n]*"|`[^`]*`/g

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

  it('every class list with a closing animation turns it off under reduced motion', () => {
    const lists = Object.entries(sources)
      .filter(([path]) => !isTest(path))
      .flatMap(([path, code]) => (code.match(STRINGS) ?? []).filter(s => CLOSING.test(s)).map(s => ({ path: path.replace(/^(\.\.\/)+/, ''), s })))
    // Modal's and the remove dialogs' fades, wherever they're written
    expect(lists.length).toBeGreaterThan(0)
    const missing = lists.filter(({ s }) => !s.includes(OFF)).map(({ path, s }) => `${path}: ${s.match(CLOSING)?.[0]}`)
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
