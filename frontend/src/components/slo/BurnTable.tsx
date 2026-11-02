import { useMemo } from 'react'
import { createColumnHelper } from '@tanstack/react-table'
import type { BurnWindow, SloInfo } from '@/api/client'
import { formatBurn } from '@/lib/format'
import { DataTable, Pill } from '@/ui'
import { burnRowQuiet, windowText } from './sloText'

const col = createColumnHelper<BurnWindow>()

/** "1 h · 0.31×": red only on a firing row, as a rate over its threshold doesn't make a row fire. */
function WindowRate({ length, rate, firing }: { length: string; rate: number | null; firing: boolean }) {
  return (
    <span className="whitespace-nowrap tabular-nums">
      {length} ·{' '}
      {rate == null ? (
        <span className="text-text-3">No data</span>
      ) : (
        <span className={firing ? 'font-semibold text-bad-text' : undefined}>{formatBurn(rate)}</span>
      )}
    </span>
  )
}

const columns = (slo: Pick<SloInfo, 'slo_type' | 'bad_noun'>) => [
  col.accessor('severity', {
    header: 'Severity',
    enableSorting: false,
    meta: { primary: true },
    cell: c => <span className="capitalize">{c.getValue()}</span>,
  }),
  col.display({
    id: 'long',
    header: 'Long window',
    cell: ({ row: { original: r } }) => <WindowRate length={windowText(r.long_window_hours)} rate={r.long_burn_rate} firing={r.firing} />,
  }),
  col.display({
    id: 'short',
    header: 'Short window',
    cell: ({ row: { original: r } }) => (
      <WindowRate length={windowText(r.short_window_minutes / 60)} rate={r.short_burn_rate} firing={r.firing} />
    ),
  }),
  col.accessor('threshold', {
    header: 'Threshold',
    enableSorting: false,
    cell: c => <span className="tabular-nums">{c.getValue()}×</span>,
  }),
  col.accessor('budget_consumed_pct', {
    header: 'Spends if it fires',
    enableSorting: false,
    cell: c => <span className="tabular-nums">{c.getValue()}%</span>,
  }),
  col.display({
    id: 'firing',
    header: 'Firing',
    // Firing means it's burning now. Whether anyone was told is in the notifications and the audit log.
    cell: ({ row: { original: r } }) =>
      r.firing ? <Pill tone="bad">Firing</Pill> : <span className="text-text-3">{burnRowQuiet(r, slo)}</span>,
  }),
]

/** The rows the agent alerts on (mock 3). Keyed by the long window: two rows share a severity. */
export function BurnTable({ rows, slo }: { rows: BurnWindow[]; slo: Pick<SloInfo, 'slo_type' | 'bad_noun'> }) {
  const cols = useMemo(() => columns(slo), [slo])
  return <DataTable data={rows} columns={cols} getRowId={r => String(r.long_window_hours)} label="Burn-rate alerts" />
}
