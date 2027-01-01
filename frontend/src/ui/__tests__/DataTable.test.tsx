import { act, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { ColumnDef } from '@tanstack/react-table'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { DataTable } from '../DataTable'

interface Svc {
  id: string
  name: string
  p99: number
  owner: string
}

const DATA: Svc[] = [
  { id: 'a', name: 'checkout', p99: 120, owner: 'payments' },
  { id: 'b', name: 'search', p99: 45, owner: 'discovery' },
  { id: 'c', name: 'auth', p99: 300, owner: 'identity' },
]

const COLUMNS: ColumnDef<Svc, any>[] = [
  { accessorKey: 'name', header: 'Service', meta: { primary: true } },
  { accessorKey: 'p99', header: 'p99 (ms)', meta: { align: 'right', label: 'p99' } },
  { accessorKey: 'owner', header: 'Owner', enableSorting: false },
]

function renderTable(props: Partial<Parameters<typeof DataTable<Svc>>[0]> = {}) {
  return render(
    <DataTable data={DATA} columns={COLUMNS} getRowId={r => r.id} label="Services" {...props} />,
  )
}

/** Body rows only: the second rowgroup. */
function bodyRows() {
  return within(screen.getAllByRole('rowgroup')[1]!).getAllByRole('row')
}

function firstColumn() {
  return bodyRows().map(r => within(r).getAllByRole('cell')[0]!.textContent)
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('DataTable', () => {
  it('is a labelled table; only sortable headers carry aria-sort', () => {
    renderTable()
    const table = screen.getByRole('table', { name: 'Services' })
    const headers = within(table).getAllByRole('columnheader')
    expect(headers.map(h => h.textContent)).toEqual(['Service', 'p99 (ms)', 'Owner'])
    expect(headers[0]).toHaveAttribute('aria-sort', 'none')
    expect(headers[1]).toHaveAttribute('aria-sort', 'none')
    expect(headers[2]).not.toHaveAttribute('aria-sort')
    expect(within(headers[2]!).queryByRole('button')).toBeNull()
    expect(bodyRows()).toHaveLength(3)
  })

  it('right-aligns number columns with tabular figures', () => {
    renderTable()
    const cell = within(bodyRows()[0]!).getByText('120')
    expect(cell).toHaveClass('text-right', 'tabular-nums')
    expect(screen.getByRole('columnheader', { name: 'p99 (ms)' })).toHaveClass('text-right')
  })

  it('gives a column the width its meta names, on its header, and leaves the others to the table', () => {
    const columns: ColumnDef<Svc, any>[] = [
      { accessorKey: 'name', header: 'Service', meta: { primary: true, width: '1%' } },
      { accessorKey: 'p99', header: 'p99 (ms)', meta: { align: 'right', width: '8rem' } },
      { accessorKey: 'owner', header: 'Owner' },
    ]
    renderTable({ columns })
    expect(screen.getByRole('columnheader', { name: 'Service' }).style.width).toBe('1%')
    expect(screen.getByRole('columnheader', { name: 'p99 (ms)' }).style.width).toBe('8rem')
    expect(screen.getByRole('columnheader', { name: 'Owner' })).not.toHaveAttribute('style')
  })

  it('sorts on a header click: ascending first, then flips', async () => {
    const user = userEvent.setup()
    renderTable()
    const header = screen.getByRole('columnheader', { name: 'Service' })

    await user.click(within(header).getByRole('button', { name: 'Service' }))
    expect(header).toHaveAttribute('aria-sort', 'ascending')
    expect(firstColumn()).toEqual(['auth', 'checkout', 'search'])

    await user.click(within(header).getByRole('button'))
    expect(header).toHaveAttribute('aria-sort', 'descending')
    expect(firstColumn()).toEqual(['search', 'checkout', 'auth'])

    await user.click(within(header).getByRole('button'))
    expect(header).toHaveAttribute('aria-sort', 'ascending')
  })

  it('numbers sort ascending first too, and one column is sorted at a time', async () => {
    const user = userEvent.setup()
    renderTable({ initialSorting: [{ id: 'name', desc: true }] })
    // The arrow is decoration: aria-sort says it, so the header's name stays "Service"
    expect(screen.getByRole('columnheader', { name: 'Service' })).toHaveAttribute('aria-sort', 'descending')

    await user.click(screen.getByRole('button', { name: 'p99 (ms)' }))
    expect(screen.getByRole('columnheader', { name: 'p99 (ms)' })).toHaveAttribute('aria-sort', 'ascending')
    expect(screen.getByRole('columnheader', { name: 'Service' })).toHaveAttribute('aria-sort', 'none')
    expect(firstColumn()).toEqual(['search', 'checkout', 'auth'])
  })

  it('with manualSorting, reports the sort and leaves the rows in the order given', async () => {
    const user = userEvent.setup()
    const onSortingChange = vi.fn()
    renderTable({ sorting: [], onSortingChange, manualSorting: true })
    await user.click(screen.getByRole('button', { name: 'Service' }))
    expect(onSortingChange).toHaveBeenCalledTimes(1)
    const updater = onSortingChange.mock.calls[0]![0] as (old: unknown[]) => unknown
    expect(updater([])).toEqual([{ id: 'name', desc: false }])
    expect(firstColumn()).toEqual(['checkout', 'search', 'auth'])
  })

  it('is one tab stop; j/k and the arrows move focus, Home/End jump, Enter opens', async () => {
    const user = userEvent.setup()
    const onOpen = vi.fn()
    renderTable({ onOpen })
    const rows = bodyRows()
    expect(rows.map(r => r.getAttribute('tabindex'))).toEqual(['0', '-1', '-1'])

    await user.tab() // Service header
    await user.tab() // p99 header
    await user.tab()
    expect(rows[0]).toHaveFocus()

    await user.keyboard('j')
    expect(rows[1]).toHaveFocus()
    await user.keyboard('{ArrowDown}')
    expect(rows[2]).toHaveFocus()
    await user.keyboard('j')
    expect(rows[2]).toHaveFocus()
    await user.keyboard('k')
    expect(rows[1]).toHaveFocus()
    await user.keyboard('{ArrowUp}')
    expect(rows[0]).toHaveFocus()
    await user.keyboard('{End}')
    expect(rows[2]).toHaveFocus()
    await user.keyboard('{Home}')
    expect(rows[0]).toHaveFocus()
    await user.keyboard('j')
    expect(rows.map(r => r.getAttribute('tabindex'))).toEqual(['-1', '0', '-1'])

    await user.keyboard('{Enter}')
    expect(onOpen).toHaveBeenCalledTimes(1)
    expect(onOpen).toHaveBeenCalledWith(DATA[1])

    // Leaving and coming back lands on the same row
    await user.tab()
    expect(document.body).toHaveFocus()
    await user.tab({ shift: true })
    expect(rows[1]).toHaveFocus()
  })

  it('leaves keys typed into a field inside a cell alone', async () => {
    const user = userEvent.setup()
    const onOpen = vi.fn()
    const columns: ColumnDef<Svc, any>[] = [
      ...COLUMNS,
      { id: 'note', header: 'Note', cell: () => <input aria-label="note" /> },
    ]
    renderTable({ columns, onOpen })
    const input = within(bodyRows()[0]!).getByRole('textbox', { name: 'note' })
    await user.click(input)
    onOpen.mockClear()
    await user.keyboard('jk{Enter}')
    expect(input).toHaveFocus()
    expect(input).toHaveValue('jk')
    expect(onOpen).not.toHaveBeenCalled()
  })

  it('opens a row on click, but not when a control inside it is clicked', async () => {
    const user = userEvent.setup()
    const onOpen = vi.fn()
    const onMute = vi.fn()
    const columns: ColumnDef<Svc, any>[] = [
      ...COLUMNS,
      { id: 'mute', header: '', cell: () => <button onClick={onMute}>Mute</button> },
    ]
    renderTable({ columns, onOpen })
    await user.click(within(bodyRows()[2]!).getByText('auth'))
    expect(onOpen).toHaveBeenCalledWith(DATA[2])

    onOpen.mockClear()
    await user.click(within(bodyRows()[0]!).getByRole('button', { name: 'Mute' }))
    expect(onMute).toHaveBeenCalledTimes(1)
    expect(onOpen).not.toHaveBeenCalled()
  })

  it("rows aren't interactive without onOpen", () => {
    renderTable()
    for (const row of bodyRows()) expect(row).not.toHaveAttribute('tabindex')
  })

  it('shows the empty state when there are no rows', () => {
    renderTable({ data: [], empty: 'No services reporting yet' })
    expect(screen.getByRole('table', { name: 'Services' })).toBeInTheDocument()
    expect(screen.getByText('No services reporting yet')).toBeInTheDocument()
    expect(bodyRows()).toHaveLength(1)
  })

  describe('under 560 px', () => {
    function stubWidth(width: number) {
      class FixedWidthObserver {
        constructor(private readonly callback: ResizeObserverCallback) {}
        observe(target: Element) {
          const entry = { target, contentRect: { width } } as unknown as ResizeObserverEntry
          this.callback([entry], this as unknown as ResizeObserver)
        }
        unobserve() {}
        disconnect() {}
      }
      vi.stubGlobal('ResizeObserver', FixedWidthObserver)
    }

    it('renders a labelled list of cards, each value with its label', () => {
      stubWidth(400)
      renderTable()
      expect(screen.queryByRole('table')).toBeNull()
      const list = screen.getByRole('list', { name: 'Services' })
      const cards = within(list).getAllByRole('listitem')
      expect(cards).toHaveLength(3)
      const first = cards[0]!
      expect(within(first).getByText('checkout')).toHaveClass('col-span-full')
      expect(within(first).getByText('p99')).toBeInTheDocument()
      expect(within(first).getByText('Owner')).toBeInTheDocument()
      // The primary value heads the card without a label
      expect(within(first).queryByText('Service')).toBeNull()
    })

    it('gives a full-row cell (a row\'s actions) a line of its own, without a label', () => {
      stubWidth(400)
      const columns: ColumnDef<Svc, any>[] = [
        ...COLUMNS,
        { id: 'actions', header: 'Actions', meta: { align: 'right', fullRow: true }, cell: () => <button type="button">Send test</button> },
      ]
      renderTable({ columns })
      const first = screen.getAllByRole('listitem')[0]!
      const cell = within(first).getByRole('button', { name: 'Send test' }).parentElement!
      expect(cell).toHaveClass('col-span-full', 'justify-end')
      expect(within(first).queryByText('Actions')).toBeNull()
    })

    it('gives a wide value its own row in a card, under its label', () => {
      stubWidth(400)
      const columns: ColumnDef<Svc, any>[] = [
        ...COLUMNS,
        { id: 'note', header: 'Last test', meta: { wide: true }, cell: () => <span>A long sentence from the server that has to wrap</span> },
      ]
      renderTable({ columns })
      const first = screen.getAllByRole('listitem')[0]!
      const cell = within(first).getByText('Last test').parentElement!
      expect(cell).toHaveClass('col-span-full')
      expect(cell).not.toHaveClass('whitespace-nowrap')
      expect(within(cell).getByText(/has to wrap/)).toBeInTheDocument()
    })

    it('leaves a column\'s width out of its cards', () => {
      stubWidth(400)
      const columns: ColumnDef<Svc, any>[] = [
        { accessorKey: 'name', header: 'Service', meta: { primary: true, width: '1%' } },
        { accessorKey: 'owner', header: 'Owner', meta: { wide: true, width: '8rem' } },
      ]
      const { container } = renderTable({ columns })
      expect(screen.getByRole('list', { name: 'Services' })).toBeInTheDocument()
      expect(container.querySelector('[style*="width"]')).toBeNull()
    })

    it('cards open on click and on Enter, and j/k move between them', async () => {
      stubWidth(400)
      const user = userEvent.setup()
      const onOpen = vi.fn()
      renderTable({ onOpen })
      const cards = screen.getAllByRole('listitem')
      await user.click(cards[1]!)
      expect(onOpen).toHaveBeenLastCalledWith(DATA[1])
      expect(cards[1]).toHaveFocus()

      await user.keyboard('j')
      expect(cards[2]).toHaveFocus()
      await user.keyboard('k{Enter}')
      expect(onOpen).toHaveBeenLastCalledWith(DATA[1])
    })

    it('stays a table at 560 px and wider', () => {
      stubWidth(800)
      renderTable()
      expect(screen.getByRole('table', { name: 'Services' })).toBeInTheDocument()
    })
  })

  describe('past 200 rows', () => {
    const many: Svc[] = Array.from({ length: 1000 }, (_, i) => ({
      id: `s${i}`,
      name: `service-${String(i).padStart(4, '0')}`,
      p99: i,
      owner: 'team',
    }))

    // jsdom lays nothing out: give the scroll container a height and a content height, and let scrollTo move it
    const own = (name: string) => Object.getOwnPropertyDescriptor(HTMLElement.prototype, name)
    const saved = { clientHeight: own('clientHeight'), scrollHeight: own('scrollHeight') }
    function stubLayout() {
      Object.defineProperty(HTMLElement.prototype, 'clientHeight', { configurable: true, get: () => 340 })
      Object.defineProperty(HTMLElement.prototype, 'scrollHeight', { configurable: true, get: () => 1000 * 39 })
      HTMLElement.prototype.scrollTo = function scrollTo(this: HTMLElement, options?: ScrollToOptions | number) {
        const top = typeof options === 'number' ? 0 : options?.top ?? 0
        if (top === this.scrollTop) return
        Object.defineProperty(this, 'scrollTop', { configurable: true, writable: true, value: top })
        // Like a browser: the scroll event comes later, and only when the position moved
        setTimeout(() => this.dispatchEvent(new Event('scroll')), 0)
      } as typeof HTMLElement.prototype.scrollTo
    }
    afterEach(() => {
      for (const [name, descriptor] of Object.entries(saved)) {
        if (descriptor) Object.defineProperty(HTMLElement.prototype, name, descriptor)
        else delete (HTMLElement.prototype as unknown as Record<string, unknown>)[name]
      }
      delete (HTMLElement.prototype as { scrollTo?: unknown }).scrollTo
    })

    it('renders only a window of the rows, and says how many there are', () => {
      stubLayout()
      const { container } = renderTable({ data: many })
      const rendered = container.querySelectorAll('tbody tr[data-index]')
      expect(rendered.length).toBeGreaterThan(0)
      expect(rendered.length).toBeLessThan(60)
      const table = screen.getByRole('table', { name: 'Services' })
      expect(table).toHaveAttribute('aria-rowcount', '1001')
      expect(rendered[0]).toHaveAttribute('aria-rowindex', '2')
      // Spacers keep the scroll height of the whole list, hidden from screen readers
      const spacer = container.querySelector('tbody tr[aria-hidden="true"] td') as HTMLElement
      expect(parseFloat(spacer.style.height)).toBeGreaterThan(30000)
    })

    it('End reaches the last row, rendering it first', async () => {
      stubLayout()
      const user = userEvent.setup()
      const onOpen = vi.fn()
      const { container } = renderTable({ data: many, onOpen })
      const first = container.querySelector<HTMLElement>('tbody tr[data-index="0"]')!
      act(() => first.focus())
      await user.keyboard('{End}')
      await waitFor(() => expect(container.querySelector('tbody tr[data-index="999"]')).toHaveFocus())
      expect(container.querySelectorAll('tbody tr[data-index]').length).toBeLessThan(60)
      await user.keyboard('{Enter}')
      expect(onOpen).toHaveBeenCalledWith(many[999])
    })

    it("doesn't virtualise 200 rows or fewer", () => {
      const { container } = renderTable({ data: many.slice(0, 200) })
      expect(container.querySelectorAll('tbody tr[data-index]')).toHaveLength(200)
    })
  })
})
