import { useState, type RefObject } from 'react'
import { afterEach, describe, it, expect, onTestFinished, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { modelFocusVisible } from '../../test/focusVisible'
import { Modal } from '../Modal'

// Where focus goes when the app's Modal closes. WAI-ARIA APG's dialog pattern: it goes back to the element that
// opened the dialog. In order: returnFocus, when set, still on the page and it takes focus; else the element that
// had focus as the dialog opened, by the same test; else nowhere, as Radix leaves it with no trigger. Nowhere, too, for
// a close that leaves the page (restoreFocus false).

function Page({ returnFocus, field }: { returnFocus?: RefObject<HTMLElement>; field?: boolean }) {
  const [open, setOpen] = useState(false)
  return (
    <>
      <button onClick={() => setOpen(true)}>Open</button>
      <Modal open={open} onClose={() => setOpen(false)} title="A dialog" description="What it asks." returnFocus={returnFocus}>
        {/* A field that takes focus as it mounts, before Radix's own focus move */}
        {field ? <input aria-label="A field" autoFocus /> : <p>Its words</p>}
      </Modal>
    </>
  )
}

/** An element outside React, so a test can take it off the page or disable it while the dialog is open. */
function outsideButton(name: string) {
  const el = document.createElement('button')
  el.textContent = name
  document.body.append(el)
  return el
}

async function openAndClose() {
  const opener = screen.getByRole('button', { name: 'Open' })
  await userEvent.click(opener)
  expect(screen.getByRole('dialog', { name: 'A dialog' })).toBeInTheDocument()
  return {
    opener,
    close: async () => {
      await userEvent.keyboard('{Escape}')
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
      // Radix moves focus on close after a 0 ms timer: let it run before reading where focus is
      await act(() => new Promise(resolve => setTimeout(resolve, 10)))
    },
  }
}

describe('Modal, closed', () => {
  it('puts focus on returnFocus, when it is set and still on the page', async () => {
    const target = outsideButton('Return here')
    render(<Page returnFocus={{ current: target }} />)
    const { close } = await openAndClose()
    await close()
    expect(target).toHaveFocus()
    target.remove()
  })

  it('puts focus back on the element it opened from, when returnFocus has gone from the page', async () => {
    const target = outsideButton('Return here')
    render(<Page returnFocus={{ current: target }} />)
    const { opener, close } = await openAndClose()
    target.remove()
    await close()
    expect(opener).toHaveFocus()
  })

  it("tries the element it opened from when returnFocus doesn't take focus", async () => {
    const target = outsideButton('Return here')
    target.disabled = true
    render(<Page returnFocus={{ current: target }} />)
    const { opener, close } = await openAndClose()
    await close()
    expect(target).not.toHaveFocus()
    expect(opener).toHaveFocus()
    target.remove()
  })

  it.each([
    ['has gone from the page', (opener: HTMLElement) => opener.remove()],
    ["doesn't take focus", (opener: HTMLElement) => ((opener as HTMLButtonElement).disabled = true)],
  ])('puts focus nowhere, as Radix leaves it, when the element it opened from %s', async (_how, spoil) => {
    // An opener outside React, so taking it off the page doesn't unmount the dialog with it
    const opener = outsideButton('Opener')
    function Outside() {
      const [open, setOpen] = useState(false)
      opener.onclick = () => setOpen(true)
      return (
        <Modal open={open} onClose={() => setOpen(false)} title="A dialog" description="What it asks.">
          <p>Its words</p>
        </Modal>
      )
    }
    render(<Outside />)
    opener.focus()
    await userEvent.click(opener)
    expect(await screen.findByRole('dialog', { name: 'A dialog' })).toBeInTheDocument()
    spoil(opener)
    await userEvent.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await act(() => new Promise(resolve => setTimeout(resolve, 10)))
    expect(document.activeElement).toBe(document.body)
    opener.remove()
  })

  // A close that leaves the page, as Create SLO's save does: restoreFocus turns false in the same render as open does,
  // while returnFocus and the element it opened from are both still on the page
  it('puts focus nowhere when it closes with restoreFocus false, though returnFocus and its opener are on the page', async () => {
    const target = outsideButton('Return here')
    function Leaving() {
      const [open, setOpen] = useState(false)
      const [leaving, setLeaving] = useState(false)
      return (
        <>
          <button onClick={() => setOpen(true)}>Open</button>
          <Modal
            open={open}
            onClose={() => setOpen(false)}
            title="A dialog"
            description="What it asks."
            returnFocus={{ current: target }}
            restoreFocus={!leaving}
          >
            <button
              onClick={() => {
                setLeaving(true)
                setOpen(false)
              }}
            >
              Save and leave
            </button>
          </Modal>
        </>
      )
    }
    render(<Leaving />)
    const opener = screen.getByRole('button', { name: 'Open' })
    await userEvent.click(opener)
    await userEvent.click(screen.getByRole('button', { name: 'Save and leave' }))
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await act(() => new Promise(resolve => setTimeout(resolve, 10)))
    expect(target.isConnected && opener.isConnected).toBe(true)
    expect(document.activeElement).toBe(document.body)
    target.remove()
  })

  it('knows the element it opened from even when a field in it takes focus as it mounts', async () => {
    render(<Page field />)
    const opener = screen.getByRole('button', { name: 'Open' })
    await userEvent.click(opener)
    expect(screen.getByRole('textbox', { name: 'A field' })).toHaveFocus()
    await userEvent.keyboard('{Escape}')
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await waitFor(() => expect(opener).toHaveFocus())
  })
})

// The ring on the focus given back follows how the dialog was closed, in every engine (UX's Y2, one rule everywhere): a
// key's close shows it (Escape, Enter or Space on a button in it), a pointer's doesn't (a click on Close, on a button
// in it, or outside it), whatever a browser would draw for a focus a script moves. Modal says which with focus()'s
// focusVisible. The close is the last key or pointer pressed while it was open; with none, the browser decides, and a
// field a person types into keeps its own ring after a pointer's close.
describe('Modal, closed: the focus ring on the element given focus', () => {
  type User = ReturnType<typeof userEvent.setup>
  afterEach(() => vi.restoreAllMocks())

  function Dialog({ opener = 'button' }: { opener?: 'button' | 'field' }) {
    const [open, setOpen] = useState(false)
    return (
      <>
        {opener === 'field' ? (
          // ArrowDown opens it, as a combobox's list: Enter's activation would land on the Close it focuses as it opens
          <input aria-label="Search" onKeyDown={e => { if (e.key === 'ArrowDown') setOpen(true) }} />
        ) : (
          <button onClick={() => setOpen(true)}>Open</button>
        )}
        <Modal open={open} onClose={() => setOpen(false)} title="A dialog" description="What it asks.">
          <button onClick={() => setOpen(false)}>Cancel</button>
        </Modal>
      </>
    )
  }

  /** The options of the last focus() call on `el`, as a list of its arguments. */
  function lastFocusOn(focus: { mock: { calls: unknown[][]; contexts: unknown[] } }, el: Element) {
    return focus.mock.calls.filter((_, i) => focus.mock.contexts[i] === el).slice(-1)[0]
  }

  async function closed() {
    await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
    await act(() => new Promise(resolve => setTimeout(resolve, 10)))
  }

  const opens: [string, (user: User, opener: HTMLElement) => Promise<void>][] = [
    ['a click', (user, opener) => user.click(opener)],
    ['Enter', async (user, opener) => {
      act(() => opener.focus())
      await user.keyboard('{Enter}')
    }],
  ]
  const inDialog = (name: string) => within(screen.getByRole('dialog')).getByRole('button', { name })
  const closes: [string, (user: User) => Promise<void>, boolean][] = [
    ['Escape', user => user.keyboard('{Escape}'), true],
    ['Enter on Close', async user => {
      act(() => inDialog('Close').focus())
      await user.keyboard('{Enter}')
    }, true],
    ['Space on Cancel', async user => {
      act(() => inDialog('Cancel').focus())
      await user.keyboard(' ')
    }, true],
    ['a click on Close', user => user.click(inDialog('Close')), false],
    ['a click on Cancel', user => user.click(inDialog('Cancel')), false],
  ]
  const cases = opens.flatMap(([how, open]) => closes.map(([by, close, ring]) => [how, by, open, close, ring] as const))

  it.each(cases)('opened by %s, closed by %s: focus back on the opener, its ring told', async (_how, _by, open, close, ring) => {
    const user = userEvent.setup()
    render(<Dialog />)
    const opener = screen.getByRole('button', { name: 'Open' })
    await open(user, opener)
    expect(screen.getByRole('dialog', { name: 'A dialog' })).toBeInTheDocument()
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    await close(user)
    await closed()
    expect(opener).toHaveFocus()
    expect(lastFocusOn(focus, opener)).toEqual([{ focusVisible: ring }])
  })

  // As a browser draws it (modelFocusVisible): opened by keyboard, Close has the ring before it's clicked, and a
  // browser would carry it back to the opener
  it.each([
    ['a click on Close', (user: User) => user.click(inDialog('Close')), false],
    ['Escape', (user: User) => user.keyboard('{Escape}'), true],
  ])('opened by keyboard, closed by %s: the opener shows the ring only after a key', async (_by, close, ring) => {
    const user = userEvent.setup()
    modelFocusVisible()
    render(<Dialog />)
    const opener = screen.getByRole('button', { name: 'Open' })
    act(() => opener.focus())
    await user.keyboard('{Enter}')
    expect(inDialog('Close')).toHaveFocus()
    expect(inDialog('Close').matches(':focus-visible')).toBe(true)
    await close(user)
    await closed()
    expect(opener).toHaveFocus()
    expect(opener.matches(':focus-visible')).toBe(ring)
  })

  it('takes a click outside it as a pointer close', async () => {
    const user = userEvent.setup()
    render(<Dialog />)
    const opener = screen.getByRole('button', { name: 'Open' })
    act(() => opener.focus())
    await user.keyboard('{Enter}')
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    const overlay = document.querySelector('[data-state="open"].fixed.inset-0') as HTMLElement
    fireEvent.pointerDown(overlay)
    await closed()
    expect(opener).toHaveFocus()
    expect(lastFocusOn(focus, opener)).toEqual([{ focusVisible: false }])
  })

  it('tells returnFocus the ring the same way', async () => {
    const user = userEvent.setup()
    const target = outsideButton('Return here')
    onTestFinished(() => target.remove())
    function WithReturn() {
      const [open, setOpen] = useState(false)
      return (
        <>
          <button onClick={() => setOpen(true)}>Open</button>
          <Modal open={open} onClose={() => setOpen(false)} title="A dialog" returnFocus={{ current: target }}>
            <button onClick={() => setOpen(false)}>Cancel</button>
          </Modal>
        </>
      )
    }
    render(<WithReturn />)
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    await user.click(screen.getByRole('button', { name: 'Open' }))
    await user.keyboard('{Escape}')
    await closed()
    expect(target).toHaveFocus()
    expect(lastFocusOn(focus, target)).toEqual([{ focusVisible: true }])
    await user.click(screen.getByRole('button', { name: 'Open' }))
    await user.click(inDialog('Cancel'))
    await closed()
    expect(target).toHaveFocus()
    expect(lastFocusOn(focus, target)).toEqual([{ focusVisible: false }])
  })

  // The key that opened it came before it was open, and a key pressed while it was open before counts only for that
  // time: closed by its owner with nothing pressed while it was open, the browser decides
  it('leaves the ring to the browser when nothing was pressed while it was open', async () => {
    const user = userEvent.setup()
    function Controlled({ open }: { open: boolean }) {
      return (
        <>
          <button>Open</button>
          <Modal open={open} onClose={() => {}} title="A dialog">
            <p>Its words</p>
          </Modal>
        </>
      )
    }
    const { rerender } = render(<Controlled open={false} />)
    const opener = screen.getByRole('button', { name: 'Open' })
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    const openThenClose = async (pressWhileOpen: boolean) => {
      act(() => opener.focus())
      await user.keyboard('{Enter}')
      rerender(<Controlled open />)
      expect(await screen.findByRole('dialog', { name: 'A dialog' })).toBeInTheDocument()
      if (pressWhileOpen) await user.keyboard('{Tab}')
      rerender(<Controlled open={false} />)
      await closed()
      expect(opener).toHaveFocus()
      return lastFocusOn(focus, opener)
    }
    expect(await openThenClose(false)).toEqual([{}])
    expect(await openThenClose(true)).toEqual([{ focusVisible: true }])
    expect(await openThenClose(false)).toEqual([{}])
  })

  it('leaves a text field its own ring after a pointer close, and tells it the ring after a key close', async () => {
    const user = userEvent.setup()
    render(<Dialog opener="field" />)
    const field = screen.getByRole('textbox', { name: 'Search' })
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    await user.click(field)
    await user.keyboard('{ArrowDown}')
    await user.click(inDialog('Cancel'))
    await closed()
    expect(field).toHaveFocus()
    expect(lastFocusOn(focus, field)).toEqual([{}])

    await user.keyboard('{ArrowDown}')
    await user.keyboard('{Escape}')
    await closed()
    expect(field).toHaveFocus()
    expect(lastFocusOn(focus, field)).toEqual([{ focusVisible: true }])
  })
})
