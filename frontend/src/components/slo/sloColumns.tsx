import { useMemo } from 'react'
import type { ColumnDef } from '@tanstack/react-table'
import type { SloInfo, SloStatusCode } from '@/api/client'
import { formatBurn, formatSince } from '@/lib/format'
import { BudgetCell, STATUS_RANK, StatusPill } from '@/ui'
import { noDataText, sloTitle } from './sloText'

export function statusOf(slo: SloInfo): SloStatusCode {
  return slo.budget_status ?? 'no_data'
}

/**
 * The SLO table's columns, the same on the SLO list and a service's SLOs tab, so the
 * two can't disagree.
 */
export function useSloColumns(): ColumnDef<SloInfo, unknown>[] {
  // The design system's SLO table (gallery: Tables): wide values in the left column of a phone card
  return useMemo<ColumnDef<SloInfo, unknown>[]>(
    () => [
      {
        id: 'slo',
        header: 'SLO',
        accessorFn: sloTitle,
        meta: { primary: true },
        cell: ({ row }) => (
          <span className="inline-flex max-w-[26rem] items-baseline gap-2 truncate">
            <span className="truncate font-medium text-text">{sloTitle(row.original)}</span>
            <span className="text-xs text-text-3">{row.original.service_name}</span>
          </span>
        ),
      },
      {
        id: 'status',
        header: 'Status',
        accessorFn: s => STATUS_RANK[statusOf(s)],
        sortDescFirst: true,
        cell: ({ row }) => {
          const since = row.original.budget_status_since
          return (
            <span className="inline-flex flex-wrap items-center gap-x-2 gap-y-0.5">
              <StatusPill status={statusOf(row.original)} />
              {since && <span className="text-xs text-text-3">{formatSince(since)}</span>}
            </span>
          )
        },
      },
      // "99.9%" and "99% under 725 ms" don't sort against each other
      {
        id: 'target',
        header: 'Target',
        enableSorting: false,
        meta: { align: 'right' },
        cell: ({ row }) => {
          const slo = row.original
          return (
            <span>
              {slo.statement_short}
              <span className="text-text-3"> · {slo.window_days} d</span>
            </span>
          )
        },
      },
      {
        id: 'budget',
        header: 'Budget left',
        // No-data rows have no budget to rank: they stay last either way
        accessorFn: s => (statusOf(s) === 'no_data' ? undefined : (s.budget_remaining ?? undefined)),
        sortUndefined: 'last',
        cell: ({ row }) => {
          const slo = row.original
          const status = statusOf(slo)
          return (
            <BudgetCell
              status={status}
              remaining={status === 'no_data' ? null : slo.budget_remaining}
              windowDays={slo.window_days}
              noDataText={noDataText(slo)}
              coveredFrom={slo.budget_covered_from}
              spanInTabOrder={false}
            />
          )
        },
      },
      {
        id: 'burn',
        header: 'Burn 1 h',
        meta: { align: 'right' },
        accessorFn: s => (statusOf(s) === 'no_data' ? undefined : (s.burn_rate ?? undefined)),
        sortUndefined: 'last',
        sortDescFirst: true,
        cell: ({ getValue }) => {
          const burn = getValue() as number | undefined
          return burn == null ? <span className="text-text-3">—</span> : formatBurn(burn)
        },
      },
    ],
    [],
  )
}
