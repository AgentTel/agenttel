import { within } from '@testing-library/react'

/** The levels of the headings in `root` (the whole page, unless given), in the order a screen reader lists them. */
export function headingLevels(root: HTMLElement = document.body): number[] {
  return within(root)
    .getAllByRole('heading')
    .map(h => Number(h.getAttribute('aria-level') ?? h.tagName.slice(1)))
}

/** Where a heading is more than one level below the one before it, as [from, to] levels: none when they go in order. */
export function headingJumps(levels: number[]): [number, number][] {
  return levels.flatMap((level, i) => {
    const before = i === 0 ? 0 : levels[i - 1]!
    return level > before + 1 ? [[before, level] as [number, number]] : []
  })
}
