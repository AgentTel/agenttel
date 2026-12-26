import { createColumnHelper } from '@tanstack/react-table'
import { useSearchParams } from 'react-router-dom'
import { isProposalWait, type AuditActorKind, type AuditEntryInfo } from '../api/client'
import { useAuditLog } from '../hooks/useAudit'
import { formatCount, formatWhen } from '../lib/format'
import { spanLabel } from './report/words'
import { cn } from '../lib/utils'
import { Button, DataTable, EmptyState, FilterChips, Pill, Tag } from '../ui'

/** Entries per page; the server allows up to 200. */
const PAGE_SIZE = 50

type ActorFilter = 'all' | AuditActorKind

const ACTOR_OPTIONS: { value: ActorFilter; label: string }[] = [
  { value: 'all', label: 'All' },
  { value: 'agent', label: 'Agents' },
  { value: 'person', label: 'People' },
]

/** Keyed by string: "skipped" arrives with the record-only policy ("Off: record only"), a latency wait's too. */
const OUTCOME_WORD: Record<string, string> = {
  executed: 'Done',
  pending: 'Asked you',
  denied: 'Denied',
  failed: 'Failed',
  skipped: 'Recorded only',
}

/** Outcomes that need a look stand out by weight: colour means SLO state only. */
const NOTABLE = new Set(['pending', 'failed'])

/**
 * The outcome in words: the server's detail when it has one ("Rejected by sam"), else the outcome. A latency wait
 * isn't gated by policy, so one only recorded under record-only reads Done, as it does under a policy that acts:
 * "Recorded only" says nothing was done, and the agent did wait.
 */
function outcomeText(entry: AuditEntryInfo): string {
  if (entry.routine) return 'Routine'
  if (entry.outcome_detail) return entry.outcome_detail
  const outcome = entry.outcome === 'skipped' && isProposalWait(entry) ? 'executed' : entry.outcome
  return (outcome && OUTCOME_WORD[outcome]) || entry.status
}

const col = createColumnHelper<AuditEntryInfo>()

// The server sends the entries newest first, and pages in that order: no column re-sorts them.
// What, Where and Outcome wrap, so the five columns fit beside the Settings list.
const COLUMNS = [
  col.accessor('timestamp', {
    header: 'When',
    enableSorting: false,
    cell: ({ getValue }) => <span className="tabular-nums text-text-2">{formatWhen(getValue())}</span>,
  }),
  col.display({
    id: 'who',
    header: 'Who',
    enableSorting: false,
    cell: ({ row }) => {
      const e = row.original
      const name = e.actor_label ?? e.actor ?? e.agent_id
      return e.actor_kind === 'person'
        ? <Pill tone="nodata" dot="none" className="text-text-2">{name}</Pill>
        : <Tag>{name}</Tag>
    },
  }),
  col.display({
    id: 'what',
    header: 'What',
    enableSorting: false,
    meta: { primary: true },
    cell: ({ row }) => (
      <span className="block min-w-36 whitespace-normal py-1 font-medium leading-snug">
        {row.original.action_label ?? row.original.action_type}
      </span>
    ),
  }),
  col.display({
    id: 'where',
    header: 'Where',
    enableSorting: false,
    cell: ({ row }) => {
      const { service, operation } = row.original
      if (!service && !operation) return <span className="text-text-3">—</span>
      return <span className="block min-w-32 whitespace-normal py-1 leading-snug">{[service, operation].filter(Boolean).join(' · ')}</span>
    },
  }),
  col.display({
    id: 'outcome',
    header: 'Outcome',
    enableSorting: false,
    cell: ({ row }) => {
      const e = row.original
      return (
        <span
          className={cn(
            'block min-w-24 whitespace-normal py-1 text-xs leading-snug',
            !e.routine && e.outcome && NOTABLE.has(e.outcome) ? 'font-medium text-text' : 'text-text-3',
          )}
        >
          {outcomeText(e)}
        </span>
      )
    },
  }),
]

/**
 * Settings → Audit log: what the agents and people did, newest first,
 * read-only. Routine bookkeeping (hourly reports, proposal re-checks) is hidden
 * unless asked for. The filters live in the URL: ?actor=agent&routine=1, and a range
 * (?from=…&to=…, as the Report links here) narrows the log to it.
 */
export function AuditLog() {
  const [params, setParams] = useSearchParams()
  const actorParam = params.get('actor')
  const actor: ActorFilter = actorParam === 'agent' || actorParam === 'person' ? actorParam : 'all'
  const includeRoutine = params.get('routine') === '1'
  const from = params.get('from') ?? undefined
  const to = params.get('to') ?? undefined

  const log = useAuditLog({
    actor: actor === 'all' ? undefined : actor,
    include_routine: includeRoutine || undefined,
    from,
    to,
    limit: PAGE_SIZE,
  })
  const entries = log.data?.pages.flatMap(p => p.data) ?? []
  const total = log.data?.pages[0]?.meta.total

  const setParam = (key: string, value: string | null) => {
    setParams(prev => {
      const next = new URLSearchParams(prev)
      if (value == null) next.delete(key)
      else next.set(key, value)
      return next
    }, { replace: true })
  }

  const filtered = actor !== 'all' || includeRoutine || !!from
  const clearRange = () => setParams(prev => {
    const next = new URLSearchParams(prev)
    next.delete('from')
    next.delete('to')
    return next
  }, { replace: true })

  return (
    <div className="space-y-3">
      <p className="text-[13px] text-text-2">Everything the agents and people did, newest first. Read-only.</p>
      {from && (
        <p className="text-xs text-text-2">
          In the range {to ? spanLabel(from, to) : `since ${spanLabel(from, new Date().toISOString())}`} (UTC) ·{' '}
          <button type="button" onClick={clearRange} className="text-accent-text hover:underline">Show all entries</button>
        </p>
      )}

      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <FilterChips
          label="Who acted"
          options={ACTOR_OPTIONS}
          value={actor}
          onChange={v => setParam('actor', v === 'all' ? null : v)}
        />
        <label className="ml-auto inline-flex cursor-pointer items-center gap-1.5 text-xs text-text-2">
          <input
            type="checkbox"
            checked={includeRoutine}
            onChange={e => setParam('routine', e.target.checked ? '1' : null)}
            className="h-3.5 w-3.5 accent-accent"
          />
          Show routine entries
        </label>
      </div>

      {log.isPending ? (
        <p role="status" className="py-8 text-center text-[13px] text-text-3">Loading the audit log…</p>
      ) : log.isError ? (
        <EmptyState
          title="The audit log didn't load"
          action={<Button onClick={() => void log.refetch()}>Try again</Button>}
        >
          {log.error instanceof Error ? log.error.message : 'The server didn’t answer.'}
        </EmptyState>
      ) : entries.length === 0 ? (
        <EmptyState title={filtered ? 'Nothing matches these filters' : 'Nothing recorded yet'}>
          {filtered
            ? 'Try All, or show routine entries.'
            : 'Agents record each proposal, alert and change here as they make it, and so do people.'}
        </EmptyState>
      ) : (
        <>
          <DataTable data={entries} columns={COLUMNS} getRowId={e => e.id} label="Audit log" />
          <div className="flex flex-wrap items-center gap-3 text-xs text-text-3">
            <span role="status">
              Showing {formatCount(entries.length)}{total != null ? ` of ${formatCount(total)}` : ''}
              {includeRoutine ? '' : ', routine entries hidden'}
            </span>
            {log.hasNextPage && (
              <Button size="sm" onClick={() => void log.fetchNextPage()} disabled={log.isFetchingNextPage}>
                {log.isFetchingNextPage ? 'Loading…' : `Show ${PAGE_SIZE} more`}
              </Button>
            )}
          </div>
        </>
      )}
    </div>
  )
}
