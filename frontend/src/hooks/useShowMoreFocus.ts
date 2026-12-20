import { useEffect, useState } from 'react'
import { onMovingOn } from '@/lib/focus'

export interface ShowMoreFocus {
  /** At the button's click: from here on, the person's input means they've moved on. */
  press: (button: HTMLElement) => void
  /**
   * Once the rows are in, before paint: focuses the row, unless the person has moved on. Once a press. With no row to
   * go to, as when the read failed and took the list with it, `otherwise` takes focus the button had as it went.
   */
  land: (row: HTMLElement | null | undefined, otherwise?: HTMLElement | null) => void
  /** The press brings no rows here: a read that failed, or another list in this one's place. */
  drop: () => void
}

/**
 * Focus for a list's Show more: it stays on the button while the rows load, then goes to the first row the press
 * added, scrolled into view, so a reader goes on where they were. That move waits for a read, so any input from the
 * person meanwhile (onMovingOn: a pointer pressed, the wheel, a touch, a key, a second press on the button too) means
 * it isn't made, and the page stays where they left it. One exception: the button had focus, and goes as the rows come
 * in. Focus would be lost to the page, so the first new row takes it, and nothing scrolls. Focus that has gone
 * elsewhere stays there, however it went: a screen reader can move it with no input the page hears of.
 *
 * It listens from the button's click, so the press's own pointer or key isn't heard, and stops at land, at drop and as
 * the list unmounts.
 */
export function useShowMoreFocus(): ShowMoreFocus {
  const [focus] = useState(createShowMoreFocus)
  useEffect(() => focus.drop, [focus])
  return focus
}

function createShowMoreFocus(): ShowMoreFocus {
  let waiting: { movedOn: boolean; from: Element | null; lostFocus: () => boolean; stop: () => void } | null = null
  const drop = () => {
    waiting?.stop()
    waiting = null
  }
  return {
    press: button => {
      drop()
      const focused = watchFocus(button)
      const press = { movedOn: false, from: document.activeElement, lostFocus: focused.lost, stop: () => {} }
      const stopListening = onMovingOn(() => (press.movedOn = true))
      press.stop = () => {
        stopListening()
        focused.stop()
      }
      waiting = press
    },
    land: (row, otherwise) => {
      const press = waiting
      // Read before drop, which stops the watch
      const lost = press?.lostFocus() ?? false
      drop()
      if (!press) return
      // Still where the press left it (a browser can leave a clicked button without focus), or on the page itself
      const at = document.activeElement
      const stayed = at == null || at === document.body || at === press.from
      if (row && stayed && !press.movedOn) row.focus()
      else if (lost) (row ?? otherwise)?.focus({ preventScroll: true })
    },
    drop,
  }
}

/**
 * Whether the button had focus and went with it, leaving focus on the page. Some browsers fire blur as a focused
 * element is taken out and some don't, so focus is read again a moment after a blur, with the button still there: in
 * the same commit that takes it out, it still counts as focused.
 */
function watchFocus(button: HTMLElement): { lost: () => boolean; stop: () => void } {
  let focused = document.activeElement === button
  const read = () =>
    queueMicrotask(() => {
      if (button.isConnected) focused = document.activeElement === button
    })
  button.addEventListener('focus', read)
  button.addEventListener('blur', read)
  return {
    lost: () => focused && !button.isConnected && (document.activeElement == null || document.activeElement === document.body),
    stop: () => {
      button.removeEventListener('focus', read)
      button.removeEventListener('blur', read)
    },
  }
}
