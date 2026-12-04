import { useState, type RefObject } from 'react'
import { describe, it, expect } from 'vitest'
import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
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
