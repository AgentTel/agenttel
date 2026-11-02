import { createColumnHelper } from '@tanstack/react-table'
import { useState } from 'react'
import type { SloStatusCode } from '@/api/client'
import { formatMs, formatObjective } from '@/lib/format'
import { BudgetCell } from '../../BudgetCell'
import { Kbd } from '../../Chip'
import { DataTable } from '../../DataTable'
import { StatusPill } from '../../Pill'
import { STATUS_RANK } from '../../status'
import { Demo } from '../Demo'

interface SloRow {
  id: string
  name: string
  service: string
  type: 'availability' | 'latency'
  status: SloStatusCode
  target: number
  budget: number | null
  windowDays: number
  burn1h: number | null
  warmingUpHours?: number
}

const SLOS: SloRow[] = [
  { id: 'checkout-availability', name: 'Checkout availability', service: 'checkout', type: 'availability', status: 'healthy', target: 0.999, budget: 0.749, windowDays: 30, burn1h: 0.17 },
  { id: 'payments-latency', name: 'Payment latency', service: 'payments', type: 'latency', status: 'at_risk', target: 300, budget: 0.142, windowDays: 30, burn1h: 2.4 },
  { id: 'cart-availability', name: 'Cart availability', service: 'cart', type: 'availability', status: 'breached', target: 0.995, budget: -0.08, windowDays: 30, burn1h: 6.1 },
  { id: 'search-latency', name: 'Search latency', service: 'search', type: 'latency', status: 'healthy', target: 250, budget: 0.912, windowDays: 30, burn1h: 0.05 },
  { id: 'login-availability', name: 'Login availability', service: 'auth', type: 'availability', status: 'healthy', target: 0.9995, budget: 0.583, windowDays: 28, burn1h: 0.6 },
  { id: 'inventory-availability', name: 'Inventory availability', service: 'inventory', type: 'availability', status: 'warming_up', target: 0.999, budget: 0.96, windowDays: 30, burn1h: 0.1, warmingUpHours: 9.4 },
  { id: 'orders-latency', name: 'Order latency', service: 'orders', type: 'latency', status: 'healthy', target: 800, budget: 0.387, windowDays: 30, burn1h: 1.1 },
  { id: 'notify-latency', name: 'Notification latency', service: 'notifications', type: 'latency', status: 'no_data', target: 1500, budget: null, windowDays: 7, burn1h: null },
]

const slo = createColumnHelper<SloRow>()

const SLO_COLUMNS = [
  slo.accessor('name', {
    header: 'SLO',
    meta: { primary: true },
    cell: ({ row }) => (
      <span className="inline-flex items-baseline gap-2">
        <span className="font-medium">{row.original.name}</span>
        <span className="text-xs text-text-3">{row.original.service}</span>
      </span>
    ),
  }),
  slo.accessor('status', {
    header: 'Status',
    sortingFn: (a, b, id) => STATUS_RANK[a.getValue<SloStatusCode>(id)] - STATUS_RANK[b.getValue<SloStatusCode>(id)],
    cell: ({ getValue }) => <StatusPill status={getValue()} />,
  }),
  // "99.9%" and "99% under 725 ms" don't sort against each other
  slo.accessor('target', {
    header: 'Target',
    enableSorting: false,
    meta: { align: 'right' },
    cell: ({ row }) => (row.original.type === 'latency' ? `99% under ${row.original.target} ms` : formatObjective(row.original.target)),
  }),
  // No data has no budget to rank: it stays last either way
  slo.accessor(r => r.budget ?? undefined, {
    id: 'budget',
    header: 'Budget left',
    sortUndefined: 'last',
    cell: ({ row }) => (
      <BudgetCell
        status={row.original.status}
        remaining={row.original.budget}
        windowDays={row.original.windowDays}
        warmingUpHours={row.original.warmingUpHours}
      />
    ),
  }),
  slo.accessor(r => r.burn1h ?? undefined, {
    id: 'burn1h',
    header: 'Burn 1 h',
    sortUndefined: 'last',
    meta: { align: 'right' },
    cell: ({ getValue }) => {
      const burn = getValue()
      return burn == null ? <span className="text-text-3">—</span> : `${burn.toFixed(2)}×`
    },
  }),
]

interface SpanRow {
  id: string
  operation: string
  service: string
  durationMs: number
  error: boolean
}

const OPERATIONS: [string, string][] = [
  ['GET /api/cart', 'cart'],
  ['POST /api/checkout', 'checkout'],
  ['POST /api/payments/authorize', 'payments'],
  ['GET /api/search', 'search'],
  ['SELECT orders', 'orders'],
  ['cache.get session', 'auth'],
  ['GET /api/inventory/:sku', 'inventory'],
  ['kafka.publish order.created', 'orders'],
]

/** Seeded, so the screenshot tests see the same 1,000 spans every run. */
function makeSpans(count: number): SpanRow[] {
  let seed = 20261029
  const random = () => {
    seed = (seed + 0x6d2b79f5) | 0
    let t = Math.imul(seed ^ (seed >>> 15), 1 | seed)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
  return Array.from({ length: count }, (_, i) => {
    const [operation, service] = OPERATIONS[Math.floor(random() * OPERATIONS.length)]!
    return {
      id: `span-${i}`,
      operation,
      service,
      durationMs: Math.exp(0.5 + random() * 6.5),
      error: random() < 0.04,
    }
  })
}

const SPANS = makeSpans(1000)

const span = createColumnHelper<SpanRow>()

const SPAN_COLUMNS = [
  span.accessor('operation', { header: 'Operation', meta: { primary: true } }),
  span.accessor('service', { header: 'Service' }),
  span.accessor('durationMs', { header: 'Duration', meta: { align: 'right' }, cell: ({ getValue }) => formatMs(getValue()) }),
  // Green, amber and red mean SLO state only (DS1): a failed span says so in words
  span.accessor('error', {
    header: 'Status',
    cell: ({ getValue }) =>
      getValue() ? <span className="font-medium text-text">Error</span> : <span className="text-text-3">OK</span>,
  }),
]

function Opened({ name }: { name: string | null }) {
  return (
    <p aria-live="polite" className="mt-2.5 text-xs text-text-3">
      {name ? (
        <>
          Opened <span className="font-medium text-text">{name}</span>
        </>
      ) : (
        <>
          Click a row, or focus the table: <Kbd>j</Kbd> <Kbd>k</Kbd> move · <Kbd>Enter</Kbd> opens
        </>
      )}
    </p>
  )
}

export function TableSection() {
  const [openedSlo, setOpenedSlo] = useState<string | null>(null)
  const [openedCard, setOpenedCard] = useState<string | null>(null)
  const [openedSpan, setOpenedSpan] = useState<string | null>(null)

  return (
    <>
      <Demo label="Data table · SLOs, by budget left">
        <DataTable
          data={SLOS}
          columns={SLO_COLUMNS}
          getRowId={r => r.id}
          label="SLOs"
          initialSorting={[{ id: 'budget', desc: true }]}
          onOpen={r => setOpenedSlo(r.name)}
        />
        <Opened name={openedSlo} />
      </Demo>
      <Demo label="Under 560 px · a list of cards">
        <div className="max-w-[380px]">
          <DataTable
            data={SLOS}
            columns={SLO_COLUMNS}
            getRowId={r => r.id}
            label="SLOs"
            initialSorting={[{ id: 'budget', desc: true }]}
            onOpen={r => setOpenedCard(r.name)}
          />
        </div>
        <Opened name={openedCard} />
      </Demo>
      <Demo label="1,000 spans · only the rows in view are rendered">
        <DataTable
          data={SPANS}
          columns={SPAN_COLUMNS}
          getRowId={r => r.id}
          label="Spans"
          onOpen={r => setOpenedSpan(`${r.operation} · ${formatMs(r.durationMs)}`)}
        />
        <Opened name={openedSpan} />
      </Demo>
    </>
  )
}
