import { useMemo, useState } from 'react'
import { Link } from 'react-router-dom'
import { useInfiniteQuery } from '@tanstack/react-query'
import { api, auditLabel, SERVICE_WIDE_ACTIONS, showsWhy, waitDetail, type AuditEntryInfo } from '../../api/client'
import { formatChartTime, formatDayHeading } from '../../lib/format'
import { Banner } from '@/ui/Banner'
import { Button } from '@/ui/Button'
import { EmptyState } from '@/ui/EmptyState'
import { Segmented } from '@/ui/Segmented'
import { FullAuditLogLink } from '../FullAuditLogLink'

type Range = '24h' | '7d' | '30d'
type Who = 'this' | 'all'

const RANGE_WORDS: Record<Range, string> = { '24h': 'the last 24 hours', '7d': 'the last 7 days', '30d': 'the last 30 days' }
const PAGE = 100

/** Where an entry's evidence is: the SLO it made or changed, else its service (a freeze's, whatever SLO it names). */
function evidenceLink(entry: AuditEntryInfo): { to: string; label: string } | null {
  const sloId = SERVICE_WIDE_ACTIONS.has(entry.action_type) ? undefined : (entry.input_data?.slo_id ?? entry.output_data?.slo_id)
  if (typeof sloId === 'string' && sloId) return { to: `/slos/${encodeURIComponent(sloId)}`, label: 'Open SLO' }
  if (entry.service) return { to: `/services/${encodeURIComponent(entry.service)}`, label: 'Open service' }
  return null
}

function initials(label: string) {
  return label
    .split(/\s+/)
    .filter(w => w && w.toLowerCase() !== 'agent')
    .map(w => w[0]!.toUpperCase())
    .join('')
    .slice(0, 3)
}

/**
 * What changed, not a heartbeat: the agent's actions and people's
 * decisions about it, newest first, grouped by day, each with its evidence.
 * Routine reports are left out by the API. "Every agent" shows them all.
 */
export function AgentActivity({ agentId }: { agentId: string }) {
  const [range, setRange] = useState<Range>('7d')
  const [who, setWho] = useState<Who>('this')

  const audit = useInfiniteQuery({
    queryKey: ['audit', 'activity', who === 'this' ? agentId : 'all', range],
    queryFn: ({ pageParam }) =>
      api.listAuditPage({ agent: who === 'this' ? agentId : undefined, from: `now-${range}`, limit: PAGE, cursor: pageParam }),
    initialPageParam: undefined as string | undefined,
    getNextPageParam: last => last.meta.next_cursor ?? undefined,
    refetchInterval: 60_000,
  })

  const entries = useMemo(() => audit.data?.pages.flatMap(p => p.data) ?? [], [audit.data])
  const total = audit.data?.pages[0]?.meta.total ?? 0
  const days = useMemo(() => {
    const byDay = new Map<string, AuditEntryInfo[]>()
    for (const e of entries) {
      const day = formatDayHeading(e.timestamp)
      byDay.set(day, [...(byDay.get(day) ?? []), e])
    }
    return [...byDay.entries()]
  }, [entries])

  return (
    <div className="grid gap-3">
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <Segmented<Range>
          label="Range"
          value={range}
          onChange={setRange}
          options={[
            { value: '24h', label: '24 h' },
            { value: '7d', label: '7 days' },
            { value: '30d', label: '30 days' },
          ]}
        />
        <Segmented<Who>
          label="Whose changes"
          value={who}
          onChange={setWho}
          options={[
            { value: 'this', label: 'This agent' },
            { value: 'all', label: 'Every agent' },
          ]}
        />
        {audit.isSuccess && (
          <span className="text-xs text-text-3">
            {total ? `${total} change${total === 1 ? '' : 's'} in ${RANGE_WORDS[range]}` : `No changes in ${RANGE_WORDS[range]}`}
          </span>
        )}
        <FullAuditLogLink className="ml-auto text-xs" />
      </div>

      {audit.isLoading ? (
        <div role="status" aria-label="Loading activity" className="h-40 animate-pulse rounded-token bg-surface-2" />
      ) : audit.isError ? (
        <Banner tone="warn" title="Couldn't load the activity." action={<Button size="sm" onClick={() => void audit.refetch()}>Try again</Button>} />
      ) : days.length === 0 ? (
        <EmptyState title="Nothing changed">
          Changes appear here as {who === 'this' ? 'the agent makes them' : 'the agents make them'}, with what people decided. Routine reports
          aren&apos;t listed.
        </EmptyState>
      ) : (
        <div className="grid gap-4">
          {days.map(([day, rows]) => (
            <section key={day} aria-label={day}>
              <h2 className="mb-1.5 text-xs font-semibold uppercase tracking-wider text-text-3">{day}</h2>
              <ol className="m-0 list-none rounded-token border border-line bg-surface p-0">
                {rows.map(e => (
                  <ActivityRow key={e.id} entry={e} />
                ))}
              </ol>
            </section>
          ))}
          {audit.hasNextPage && (
            <Button className="justify-self-start" onClick={() => void audit.fetchNextPage()} disabled={audit.isFetchingNextPage}>
              {audit.isFetchingNextPage ? 'Loading…' : 'Show older changes'}
            </Button>
          )}
        </div>
      )}
    </div>
  )
}

function ActivityRow({ entry }: { entry: AuditEntryInfo }) {
  const person = entry.actor_kind === 'person'
  const actor = entry.actor_label ?? entry.actor ?? entry.agent_id
  const link = evidenceLink(entry)
  const waitingFor = waitDetail(entry)
  return (
    <li className="grid grid-cols-[44px_minmax(0,1fr)] gap-x-3 gap-y-1 border-b border-line px-3 py-2.5 last:border-b-0 sm:grid-cols-[44px_minmax(0,1fr)_auto]">
      <time dateTime={entry.timestamp} className="pt-px text-xs tabular-nums text-text-3">
        {formatChartTime(entry.timestamp)}
      </time>
      <div className="min-w-0">
        <div className="flex items-center gap-1.5 text-xs text-text-2">
          <span
            aria-hidden="true"
            className={
              person
                ? 'grid h-[18px] min-w-[18px] place-items-center rounded-full border border-line-strong px-1 text-[10px] font-semibold text-text-2'
                : 'grid h-[18px] min-w-[18px] place-items-center rounded-full bg-accent-soft px-1 text-[10px] font-semibold text-accent-text'
            }
          >
            {initials(actor) || '·'}
          </span>
          {actor}
        </div>
        {/* The API's plain verb and what it's about; the agent's own description carries raw numbers */}
        <p className="m-0 mt-0.5 break-words text-[13px] text-text">{auditLabel(entry) || entry.description}</p>
        {entry.action_label && (entry.service || entry.operation) && (
          <p className="m-0 break-words text-xs text-text-2">{[entry.service, entry.operation].filter(Boolean).join(' · ')}</p>
        )}
        {/* What a proposal waits for: the requests or hours it needs */}
        {waitingFor && <p className="m-0 text-xs text-text-3">{waitingFor}</p>}
        {/* Why it wasn't carried out, at the audit log's Outcome weight: a failure stands out, a policy's refusal doesn't; red is for SLO state */}
        {showsWhy(entry) && entry.outcome_detail && (
          <p className={`m-0 text-xs ${entry.outcome === 'failed' ? 'font-medium text-text' : 'text-text-3'}`}>{entry.outcome_detail}</p>
        )}
      </div>
      {link && (
        <Link to={link.to} className="col-start-2 text-[13px] text-accent-text hover:underline sm:col-start-3 sm:self-start">
          {link.label}
        </Link>
      )}
    </li>
  )
}
