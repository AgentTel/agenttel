import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { createColumnHelper } from '@tanstack/react-table'
import { api } from '@/api/client'
import { agentLabel, getAgentMeta } from '@/agents/meta'
import { useLlmUsageByAgent, useLlmUsageSummary, type LlmUsageByAgent } from '@/hooks/useLlmUsage'
import { asSentence, formatWhen } from '@/lib/format'
import { Button, Card, DataTable, EmptyState } from '@/ui'
import { BudgetConfigCard, CostAlertBanner, useLlmBudget } from './settings/LlmBudget'

/** The 1st of this month, 00:00 UTC: what the server counts month to date from. */
export function monthStart(now: Date = new Date()): string {
  return new Date(Date.UTC(now.getUTCFullYear(), now.getUTCMonth(), 1)).toISOString()
}

/** "1–27 Oct", in UTC as the server counts; "1 Oct" on the first. */
export function monthSoFar(now: Date = new Date()): string {
  const month = now.toLocaleString('en-GB', { month: 'short', timeZone: 'UTC' })
  const day = now.getUTCDate()
  return day === 1 ? `1 ${month}` : `1–${day} ${month}`
}

function money(usd: number): string {
  return usd > 0 && usd < 0.01 ? '<$0.01' : `$${usd.toFixed(2)}`
}

/** "2.1 M", "340 k" */
function tokens(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(1)} M`
  if (n >= 1_000) return `${Math.round(n / 1_000)} k`
  return String(n)
}

/** "1,284": calls are counted to the last one here. */
function whole(n: number): string {
  return n.toLocaleString('en-GB')
}

function usedBy(agentId: string): string {
  if (agentId === 'chat') return 'Chat'
  return getAgentMeta(agentId)?.policy?.label ?? agentLabel(agentId)
}

const col = createColumnHelper<LlmUsageByAgent>()
const COLUMNS = [
  col.display({
    id: 'name',
    header: 'Used by',
    meta: { primary: true },
    cell: ({ row }) => <b className="font-semibold">{usedBy(row.original.agent_id)}</b>,
  }),
  col.display({ id: 'calls', header: 'Calls', meta: { align: 'right', label: 'Calls' }, cell: ({ row }) => whole(row.original.call_count) }),
  col.display({ id: 'tokens', header: 'Tokens', meta: { align: 'right', label: 'Tokens' }, cell: ({ row }) => tokens(row.original.total_tokens) }),
  col.display({ id: 'spend', header: 'Spend', meta: { align: 'right', label: 'Spend' }, cell: ({ row }) => money(row.original.total_cost_usd) }),
]

function Metric({ label, value, note }: { label: string; value: string; note: string }) {
  return (
    <Card className="min-w-0 px-3.5 py-3">
      <div className="text-xs text-text-3">{label}</div>
      <div className="mt-0.5 text-xl font-semibold tabular-nums text-text">{value}</div>
      <div className="text-xs text-text-3">{note}</div>
    </Card>
  )
}

/**
 * Settings → LLM usage (mock 6): what the agents and chat spent this month, not the
 * all-time total. No calls is one sentence saying why, never a row of zero cards.
 */
export function LlmUsage() {
  const since = useMemo(() => monthStart(), [])
  const summary = useLlmUsageSummary(since)
  const byAgent = useLlmUsageByAgent(since)
  const llm = useQuery({ queryKey: ['settings', 'llm'], queryFn: api.getLLMConfig })
  const budget = useLlmBudget()

  const status = llm.data?.status
  const rows = useMemo(
    () => [...(byAgent.data ?? [])].sort((a, b) => b.total_cost_usd - a.total_cost_usd || b.call_count - a.call_count),
    [byAgent.data],
  )

  const intro = <p className="text-[13px] text-text-2">What the agents and chat spent on the LLM this month.</p>

  if (summary.isPending) {
    return <div className="space-y-4">{intro}<p role="status" className="py-6 text-center text-[13px] text-text-3">Loading the usage…</p></div>
  }
  if (summary.isError) {
    return (
      <div className="space-y-4">
        {intro}
        <EmptyState title="The usage didn’t load" action={<Button onClick={() => void summary.refetch()}>Try again</Button>} />
      </div>
    )
  }

  const s = summary.data
  const spend = s.month_to_date_cost_usd ?? s.total_cost_usd
  // What's stopping the calls, with or without calls this month
  const pausedBanner = status?.mode === 'paused' && (
    <p className="rounded-lg border border-line bg-warn-soft px-3.5 py-2.5 text-[13px] text-text">
      <b className="font-semibold">Paused{status.first_failed_at ? ` since ${formatWhen(status.first_failed_at)}` : ''}.</b>{' '}
      No calls since then.{status.message ? ` ${asSentence(status.message)}` : ''}{' '}
      <Link to="/settings/llm" className="text-accent-text hover:underline">Fix it in LLM</Link>
    </p>
  )

  if (s.total_calls === 0) {
    return (
      <div className="space-y-4">
        {intro}
        {pausedBanner}
        {status?.mode === 'rules' ? (
          <EmptyState title="No LLM calls: agents are running on rules">
            Add a key in <Link to="/settings/llm" className="text-accent-text hover:underline">LLM</Link> to let them explain their reasoning and answer questions in chat. Calls and spend appear here from the first one.
          </EmptyState>
        ) : (
          <EmptyState title="No LLM calls this month">Calls and spend appear here from the first one.</EmptyState>
        )}
      </div>
    )
  }

  return (
    <div className="space-y-4">
      {intro}

      {pausedBanner}
      {budget.data && <CostAlertBanner currentSpend={spend} budget={budget.data} />}

      <div className="grid grid-cols-2 gap-2.5 lg:grid-cols-4">
        <Metric label="Calls" value={whole(s.total_calls)} note={monthSoFar()} />
        <Metric label="Spend" value={money(spend)} note="month to date" />
        <Metric
          label="Succeeded"
          value={s.success_rate != null ? `${s.success_rate.toFixed(1)}%` : '—'}
          note={`${whole(s.successful_calls)} of ${whole(s.total_calls)}`}
        />
        <Metric label="Tokens" value={tokens(s.total_tokens)} note="in and out" />
      </div>

      {byAgent.isError ? (
        <EmptyState title="The breakdown didn’t load" action={<Button onClick={() => void byAgent.refetch()}>Try again</Button>} />
      ) : (
        <DataTable data={rows} columns={COLUMNS} getRowId={r => r.agent_id} label="LLM usage by agent" />
      )}

      {budget.data && <BudgetConfigCard budget={budget.data} currentSpend={spend} />}
    </div>
  )
}
