import {
  flexRender,
  getCoreRowModel,
  getSortedRowModel,
  useReactTable,
  type Column,
  type ColumnDef,
  type Header,
  type OnChangeFn,
  type Row,
  type RowData,
  type SortingState,
} from '@tanstack/react-table'
import { measureElement as measureDefault, useVirtualizer } from '@tanstack/react-virtual'
import {
  useCallback,
  useLayoutEffect,
  useRef,
  useState,
  type KeyboardEvent,
  type MouseEvent,
  type ReactNode,
  type RefObject,
} from 'react'
import { cn } from '@/lib/utils'

declare module '@tanstack/react-table' {
  interface ColumnMeta<TData extends RowData, TValue> {
    /** Numbers: right-aligned, with tabular figures so the digits line up. */
    align?: 'right'
    /** The value that heads each card under 560 px. Defaults to the first column. */
    primary?: boolean
    /** The card's label for this value; defaults to the header when it's a string. */
    label?: string
    /** In a card, the cell takes a row of its own, aligned to its side: a row's actions. */
    fullRow?: boolean
    /** In a card, a value that can wrap: label and value take a row of their own, and it wraps there. */
    wide?: boolean
    /**
     * The column's width in the table, as CSS: '1%' fits a column that doesn't wrap to its content, so the
     * columns without one take the rest. Cards ignore it.
     */
    width?: string
  }
}

/** Under this width a table becomes a list of cards: the container's width, not the window's. */
const NARROW_PX = 560
/** Past this many rows only the rows in view are rendered (long trace and audit lists). */
const VIRTUALIZE_AFTER = 200
/** Scroll height when virtualising and the caller names none (design system: .tbl-wrap). */
const VIRTUAL_HEIGHT_PX = 340
/** h-row: the cells are border-box, so the rule under a row is inside its 38px. Rows are measured anyway. */
const ROW_PX = 38
const CARD_PX = 96
const CARD_GAP_PX = 8

const ARIA_SORT = { asc: 'ascending', desc: 'descending', none: 'none' } as const
/** A click on one of these inside a row is the control's, not the row's. */
const CONTROLS = 'a, button, input, select, textarea, label, summary, [role="button"], [role="link"]'

export interface DataTableProps<T> {
  data: T[]
  /** Column meta: `align: 'right'` for numbers, `primary` for the card heading, `label` for the card label. */
  columns: ColumnDef<T, any>[]
  getRowId: (row: T) => string
  /** Names the table (or the card list) for screen readers. */
  label: string
  /** Opens the row's page, on click or Enter. Without it rows aren't interactive. */
  onOpen?: (row: T) => void
  initialSorting?: SortingState
  /** Controlled sorting, for a sort kept in the URL or sent to the server. */
  sorting?: SortingState
  onSortingChange?: OnChangeFn<SortingState>
  /** The rows arrive sorted (by the server): the headers still toggle, but the table doesn't reorder rows. */
  manualSorting?: boolean
  /** Shown instead of rows when `data` is empty. */
  empty?: ReactNode
  /** Height the rows scroll within. Defaults to 340px when virtualising, else none. */
  maxHeight?: number | string
  className?: string
}

/**
 * The one table every list screen uses. Sortable headers, right-aligned tabular
 * numbers, and the row opens its page: j/k or the arrows move, Enter opens.
 * Under 560 px it renders a list of cards rather than a squeezed table, and past
 * 200 rows only the rows in view are in the DOM.
 *
 * Headers sort ascending first, then flip between ascending and descending. There
 * is no unsorted state: a click always visibly changes the order. A column can set
 * `sortDescFirst` to start descending.
 */
export function DataTable<T>({
  data,
  columns,
  getRowId,
  label,
  onOpen,
  initialSorting,
  sorting,
  onSortingChange,
  manualSorting = false,
  empty = 'Nothing to show',
  maxHeight,
  className,
}: DataTableProps<T>) {
  const rootRef = useRef<HTMLDivElement>(null)
  const scrollRef = useRef<HTMLDivElement>(null)
  const theadRef = useRef<HTMLTableSectionElement>(null)
  const narrow = useNarrow(rootRef)

  const [ownSorting, setOwnSorting] = useState<SortingState>(initialSorting ?? [])
  const controlled = sorting !== undefined
  const table = useReactTable({
    data,
    columns,
    getRowId,
    state: { sorting: controlled ? sorting : ownSorting },
    onSortingChange: controlled ? onSortingChange : setOwnSorting,
    manualSorting,
    // One sorted column, so one header carries aria-sort
    enableMultiSort: false,
    enableSortingRemoval: false,
    sortDescFirst: false,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
  })

  const rows = table.getRowModel().rows
  const headerGroups = table.getHeaderGroups()
  const leafColumns = table.getVisibleLeafColumns()
  const virtual = rows.length > VIRTUALIZE_AFTER
  const interactive = onOpen != null
  const height = maxHeight ?? (virtual ? VIRTUAL_HEIGHT_PX : undefined)

  // The sticky header sits over the first rows: scrolling to a row must clear it
  const [measuredHeadPx, setHeadPx] = useState(0)
  useLayoutEffect(() => {
    setHeadPx(theadRef.current?.offsetHeight ?? 0)
  }, [narrow])
  const headPx = narrow ? 0 : measuredHeadPx

  const getItemKey = useCallback(
    (index: number) => `${narrow ? 'card' : 'row'}:${rows[index]?.id ?? index}`,
    [rows, narrow],
  )
  const itemPx = narrow ? CARD_PX : ROW_PX
  const virtualizer = useVirtualizer<HTMLDivElement, HTMLElement>({
    count: rows.length,
    enabled: virtual,
    getScrollElement: () => scrollRef.current,
    estimateSize: () => itemPx,
    // A row measures 0 while it's hidden (or in jsdom): keep the estimate, or every row would "fit"
    measureElement: (el, entry, instance) => measureDefault(el, entry, instance) || itemPx,
    getItemKey,
    overscan: 10,
    gap: narrow ? CARD_GAP_PX : 0,
    scrollMargin: headPx,
    scrollPaddingStart: headPx,
  })

  // The rows in the DOM: all of them, or the virtualizer's window plus spacers for the rest
  let indexes: number[]
  let padTop = 0
  let padBottom = 0
  if (virtual) {
    const items = virtualizer.getVirtualItems()
    const first = items[0]
    const last = items[items.length - 1]
    indexes = items.map(item => item.index)
    padTop = first ? first.start - headPx : 0
    padBottom = virtualizer.getTotalSize() - (last ? last.end - headPx : 0)
  } else {
    indexes = rows.map((_, i) => i)
  }

  // Roving tabindex: the body is one tab stop, on the row last focused
  const [activeId, setActiveId] = useState<string | null>(null)
  const found = activeId == null ? -1 : rows.findIndex(r => r.id === activeId)
  const activeIndex = Math.max(found, 0)
  const firstShown = indexes[0] ?? -1
  const lastShown = indexes[indexes.length - 1] ?? -1
  const tabStop = activeIndex >= firstShown && activeIndex <= lastShown ? activeIndex : firstShown

  const findRow = (index: number) => scrollRef.current?.querySelector<HTMLElement>(`[data-index="${index}"]`) ?? null

  // A row scrolled to but not yet rendered gets focus once the virtualizer renders it
  const pendingFocus = useRef<number | null>(null)
  useLayoutEffect(() => {
    if (pendingFocus.current == null) return
    const el = findRow(pendingFocus.current)
    if (el) {
      pendingFocus.current = null
      el.focus({ preventScroll: true })
    }
  })

  const focusRow = (index: number) => {
    const next = Math.max(0, Math.min(rows.length - 1, index))
    const row = rows[next]
    if (!row) return
    setActiveId(row.id)
    if (virtual) virtualizer.scrollToIndex(next)
    const el = findRow(next)
    // Outside the virtual window the browser can't scroll a row into view: the virtualizer has
    if (el) el.focus({ preventScroll: virtual })
    else pendingFocus.current = next
  }

  const onRowKeyDown = (e: KeyboardEvent<HTMLElement>, index: number, row: Row<T>) => {
    // Keys typed in a field or a control inside a cell are theirs, not the table's
    if (e.target !== e.currentTarget || e.altKey || e.ctrlKey || e.metaKey) return
    let next: number
    switch (e.key) {
      case 'j':
      case 'ArrowDown':
        next = index + 1
        break
      case 'k':
      case 'ArrowUp':
        next = index - 1
        break
      case 'Home':
        next = 0
        break
      case 'End':
        next = rows.length - 1
        break
      case 'Enter':
        e.preventDefault()
        onOpen?.(row.original)
        return
      default:
        return
    }
    e.preventDefault()
    focusRow(next)
  }

  const onRowClick = (e: MouseEvent<HTMLElement>, row: Row<T>) => {
    const control = (e.target as Element).closest(CONTROLS)
    if (control && control !== e.currentTarget && e.currentTarget.contains(control)) return
    onOpen?.(row.original)
  }

  const rowProps = (row: Row<T>, index: number) => ({
    'data-index': index,
    ref: virtual ? virtualizer.measureElement : undefined,
    ...(interactive
      ? {
          tabIndex: index === tabStop ? 0 : -1,
          onClick: (e: MouseEvent<HTMLElement>) => onRowClick(e, row),
          onKeyDown: (e: KeyboardEvent<HTMLElement>) => onRowKeyDown(e, index, row),
          onFocus: () => setActiveId(row.id),
        }
      : {}),
  })

  const isEmpty = rows.length === 0
  let body: ReactNode

  if (narrow) {
    // A list, not restyled table cells, so screen readers hear "list, 8 items"
    const primaryId = leafColumns.find(c => c.columnDef.meta?.primary)?.id ?? leafColumns[0]?.id
    body = isEmpty ? (
      <p className="rounded-lg border border-line bg-surface px-3 py-6 text-center text-[13px] text-text-3">{empty}</p>
    ) : (
      <ul
        aria-label={label}
        className="flex flex-col gap-2"
        style={virtual ? { paddingTop: padTop, paddingBottom: padBottom } : undefined}
      >
        {indexes.map(index => {
          const row = rows[index]
          if (!row) return null
          return (
            <li
              key={row.id}
              {...rowProps(row, index)}
              aria-setsize={virtual ? rows.length : undefined}
              aria-posinset={virtual ? index + 1 : undefined}
              className={cn(
                'grid grid-cols-[minmax(0,1fr)_auto] gap-x-2.5 gap-y-1 rounded-lg border border-line bg-surface px-3 py-2.5 text-[13px] text-text',
                interactive &&
                  'cursor-pointer hover:bg-surface-2 focus-visible:border-accent focus-visible:bg-surface-2 focus-visible:shadow-[inset_2px_0_0_var(--accent)] focus-visible:outline-none',
              )}
            >
              {row.getVisibleCells().map(cell => {
                const content = flexRender(cell.column.columnDef.cell, cell.getContext())
                if (cell.column.id === primaryId) {
                  return (
                    <div key={cell.id} className="col-span-full min-w-0">
                      {content}
                    </div>
                  )
                }
                const right = cell.column.columnDef.meta?.align === 'right'
                if (cell.column.columnDef.meta?.wide) {
                  return (
                    <div key={cell.id} className="col-span-full flex min-w-0 flex-col gap-0.5">
                      <span className="text-xs text-text-3">{columnLabel(cell.column)}</span>
                      <div className="min-w-0 break-words">{content}</div>
                    </div>
                  )
                }
                if (cell.column.columnDef.meta?.fullRow) {
                  return (
                    <div key={cell.id} className={cn('col-span-full flex min-w-0 flex-wrap items-center gap-1.5', right && 'justify-end')}>
                      {content}
                    </div>
                  )
                }
                // Label and value share a line when they fit; a wide value drops under its label whole
                return (
                  <div
                    key={cell.id}
                    className={cn(
                      'flex min-w-0 flex-wrap content-start items-center gap-x-1.5 gap-y-0.5 whitespace-nowrap',
                      right && 'justify-end text-right tabular-nums',
                    )}
                  >
                    <span className="text-xs text-text-3">{columnLabel(cell.column)}</span>
                    {content}
                  </div>
                )
              })}
            </li>
          )
        })}
      </ul>
    )
  } else {
    const headerRows = headerGroups.length
    body = (
      <table
        aria-label={label}
        aria-rowcount={virtual ? rows.length + headerRows : undefined}
        className="w-full border-separate border-spacing-0 text-[13px] text-text"
      >
        <thead ref={theadRef}>
          {headerGroups.map(group => (
            <tr key={group.id} aria-rowindex={virtual ? group.depth + 1 : undefined}>
              {group.headers.map(header => (
                <HeaderCell key={header.id} header={header} />
              ))}
            </tr>
          ))}
        </thead>
        {/* Separate borders keep the header's rule on the sticky header; the last row has none */}
        <tbody className="[&>tr:last-child>td]:border-b-0">
          {isEmpty && (
            <tr>
              <td colSpan={leafColumns.length} className="px-3 py-8 text-center text-text-3">
                {empty}
              </td>
            </tr>
          )}
          {padTop > 0 && <Spacer height={padTop} columns={leafColumns.length} />}
          {indexes.map(index => {
            const row = rows[index]
            if (!row) return null
            return (
              <tr
                key={row.id}
                {...rowProps(row, index)}
                aria-rowindex={virtual ? index + headerRows + 1 : undefined}
                className={cn(
                  interactive &&
                    'cursor-pointer hover:bg-surface-2 focus-visible:bg-surface-2 focus-visible:outline-none [&:focus-visible>td:first-child]:shadow-[inset_2px_0_0_var(--accent)]',
                )}
              >
                {row.getVisibleCells().map(cell => (
                  <td
                    key={cell.id}
                    className={cn(
                      'h-row whitespace-nowrap border-b border-line px-3',
                      cell.column.columnDef.meta?.align === 'right' && 'text-right tabular-nums',
                    )}
                  >
                    {flexRender(cell.column.columnDef.cell, cell.getContext())}
                  </td>
                ))}
              </tr>
            )
          })}
          {padBottom > 0 && <Spacer height={padBottom} columns={leafColumns.length} />}
        </tbody>
      </table>
    )
  }

  return (
    <div ref={rootRef} className={className}>
      <div
        ref={scrollRef}
        className={cn('overflow-auto', !narrow && 'rounded-lg border border-line bg-surface')}
        style={{ maxHeight: height, scrollPaddingTop: headPx || undefined }}
      >
        {body}
      </div>
    </div>
  )
}

function HeaderCell<T>({ header }: { header: Header<T, unknown> }) {
  const { column } = header
  const right = column.columnDef.meta?.align === 'right'
  const canSort = column.getCanSort() && !header.isPlaceholder
  const sorted = column.getIsSorted()
  const content = header.isPlaceholder ? null : flexRender(column.columnDef.header, header.getContext())
  const width = column.columnDef.meta?.width
  return (
    <th
      scope="col"
      colSpan={header.colSpan > 1 ? header.colSpan : undefined}
      style={width ? { width } : undefined}
      aria-sort={canSort ? ARIA_SORT[sorted || 'none'] : undefined}
      className={cn(
        'sticky top-0 z-[1] whitespace-nowrap border-b border-line bg-surface-2 px-3 py-2 text-left text-xs font-medium text-text-3',
        right && 'text-right',
      )}
    >
      {canSort ? (
        <button
          type="button"
          onClick={column.getToggleSortingHandler()}
          className="inline-flex cursor-pointer items-center gap-1 rounded-[3px] hover:text-text focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
        >
          {content}
          {sorted && (
            <span aria-hidden="true" className="text-accent-text">
              {sorted === 'asc' ? '↑' : '↓'}
            </span>
          )}
        </button>
      ) : (
        content
      )}
    </th>
  )
}

/** Stands in for the rows outside the virtual window, so the scrollbar is the full list's. */
function Spacer({ height, columns }: { height: number; columns: number }) {
  return (
    <tr aria-hidden="true">
      <td colSpan={columns} className="border-0 p-0" style={{ height }} />
    </tr>
  )
}

function columnLabel<T>(column: Column<T, unknown>): string {
  const { header, meta } = column.columnDef
  return meta?.label ?? (typeof header === 'string' ? header : column.id)
}

/** True when the container is under 560 px. Without ResizeObserver (jsdom), always wide. */
function useNarrow(ref: RefObject<HTMLElement>): boolean {
  const [narrow, setNarrow] = useState(false)
  useLayoutEffect(() => {
    const el = ref.current
    if (!el || typeof ResizeObserver === 'undefined') return
    // A hidden container measures 0: keep the layout it had rather than flip to cards
    const apply = (width: number) => {
      if (width > 0) setNarrow(width < NARROW_PX)
    }
    apply(el.getBoundingClientRect().width)
    const observer = new ResizeObserver(entries => apply(entries[0]?.contentRect.width ?? 0))
    observer.observe(el)
    return () => observer.disconnect()
  }, [ref])
  return narrow
}
