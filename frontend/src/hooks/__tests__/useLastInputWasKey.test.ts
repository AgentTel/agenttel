import { describe, it, expect } from 'vitest'
import { renderHook } from '@testing-library/react'
import { useLastInputWasKey } from '../useLastInputWasKey'

describe('useLastInputWasKey', () => {
  // Read on the way in, the capture phase on the document: in a browser React handles an event at its root, below the
  // document, and commits what that sets (the chat closed by Escape in its box) in a microtask before the event bubbles
  // on up, so a reading as it reached the document would still be the input before
  it('knows each input before the element it reaches acts on it: a key, a pointer, a key', () => {
    const { result, unmount } = renderHook(() => useLastInputWasKey())
    const el = document.body.appendChild(document.createElement('button'))
    const read: boolean[] = []
    el.addEventListener('keydown', () => read.push(result.current.current))
    el.addEventListener('pointerdown', () => read.push(result.current.current))
    el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    el.dispatchEvent(new Event('pointerdown', { bubbles: true }))
    el.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
    expect(read).toEqual([true, false, true])
    unmount()
    el.remove()
  })
})
