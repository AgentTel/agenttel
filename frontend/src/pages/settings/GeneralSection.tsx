import type { ReactNode } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Link } from 'react-router-dom'
import { api, type HealthDetail } from '@/api/client'
import { useLLMStatus } from '@/contexts/LLMStatusContext'
import { usePreferences } from '@/contexts/PreferencesContext'
import { useTheme, type Theme } from '@/contexts/ThemeContext'
import { useAgents } from '@/hooks/useAgents'
import { formatDataSpan, formatHistorySpan, formatWhen } from '@/lib/format'
import { isHidden } from '@/lib/hidden-features'
import { Card, Segmented } from '@/ui'
import { TenantInfoSection } from './TenantInfoSection'

const THEMES: { value: Theme; label: string }[] = [
  { value: 'system', label: 'System' },
  { value: 'light', label: 'Light' },
  { value: 'dark', label: 'Dark' },
]

const STORE_NAMES: Record<string, string> = { postgres: 'PostgreSQL', clickhouse: 'ClickHouse', memory: 'In-memory' }

/** "PostgreSQL + ClickHouse": the control-plane database, then the telemetry store when it differs. */
export function storageLabel(detail: Pick<HealthDetail, 'database' | 'telemetry_store'>): string {
  const name = (backend: string) => STORE_NAMES[backend] ?? backend
  const db = name(detail.database.backend)
  const telemetry = name(detail.telemetry_store.backend)
  return telemetry === db ? db : `${db} + ${telemetry}`
}

/**
 * How much telemetry this tenant has. The server sends null both when there's none
 * and when the store couldn't answer, so "No data" claims neither.
 */
function telemetryHistory(detail: Pick<HealthDetail, 'history_from' | 'telemetry_store'>): ReactNode {
  if (detail.telemetry_store.status !== 'connected') return <span className="text-text-3">Unavailable</span>
  return formatHistorySpan(detail.history_from) ?? <span className="text-text-3">No data</span>
}

/**
 * GET /health: how long this server has been up. It answers 503 while its database or Redis
 * doesn't, still with its uptime: the server is up, so that one reads as up too.
 */
async function fetchUptime(): Promise<number | null> {
  const res = await fetch('/health')
  if (!res.ok && res.status !== 503) throw new Error(`health: ${res.status}`)
  const body = (await res.json()) as { uptime_seconds?: number }
  if (!res.ok && typeof body.uptime_seconds !== 'number') throw new Error(`health: ${res.status}`)
  return body.uptime_seconds ?? null
}

/**
 * Settings → General: the theme, saved in this browser, and what this
 * server runs. Date format, timezone and the Tenant card are hidden.
 */
export function GeneralSection() {
  const { theme, setTheme } = useTheme()

  return (
    <div className="space-y-4">
      <p className="text-[13px] text-text-2">How AgentTel looks for you, and what this server is running.</p>

      <Card padding="none">
        <CardHead title="Theme" note="saved in this browser" />
        <div className="p-4">
          <Segmented label="Theme" options={THEMES} value={theme} onChange={setTheme} />
        </div>
      </Card>

      <PlatformCard />
      {!isHidden('displayPreferences') && <DisplayPreferences />}
      {!isHidden('tenantCard') && <TenantInfoSection />}
    </div>
  )
}

function CardHead({ title, note }: { title: string; note?: string }) {
  return (
    <div className="flex flex-wrap items-baseline justify-between gap-2 border-b border-line px-4 py-2.5">
      <h2 className="text-sm font-semibold text-text">{title}</h2>
      {note && <span className="text-xs text-text-3">{note}</span>}
    </div>
  )
}

/** A fact the server couldn't give reads "Unavailable", never a made-up value. */
function fact<T>(query: { data?: T; isPending: boolean; isError: boolean }, show: (value: NonNullable<T>) => ReactNode): ReactNode {
  if (query.isPending) return <span className="text-text-3">…</span>
  if (query.isError || query.data == null) return <span className="text-text-3">Unavailable</span>
  return show(query.data as NonNullable<T>)
}

function PlatformCard() {
  const detail = useQuery({ queryKey: ['health', 'detail'], queryFn: api.getHealthDetail, staleTime: 60_000 })
  const uptime = useQuery({ queryKey: ['health', 'uptime'], queryFn: fetchUptime, staleTime: 60_000 })
  const agents = useAgents()
  const llm = useLLMStatus()

  const mode =
    llm.configured === null ? '…'
      : llm.mode === 'rules' ? 'Rules mode'
        : llm.mode === 'paused' ? `Paused since ${formatWhen(llm.disabledAt)}`
          : 'LLM reasoning on'

  return (
    <Card padding="none">
      <CardHead title="Platform" />
      <dl className="grid grid-cols-[max-content_minmax(0,1fr)] gap-x-[18px] gap-y-1.5 px-4 py-3.5 text-[13px]">
        <dt className="text-text-3">Version</dt>
        <dd className="tabular-nums">{fact(detail, d => d.version)}</dd>
        <dt className="text-text-3">Storage</dt>
        <dd>{fact(detail, d => storageLabel(d))}</dd>
        <dt className="text-text-3">LLM</dt>
        <dd>
          <Link to="/settings/llm" className="text-accent-text hover:underline">{mode}</Link>
        </dd>
        <dt className="text-text-3">Agents</dt>
        <dd>{fact(agents, list => `${list.filter(a => a.status === 'running').length} running`)}</dd>
        <dt className="text-text-3">Up</dt>
        {/* Time elapsed, like a span of data: rounded down, so it never says more */}
        <dd className="tabular-nums">{fact(uptime, s => formatDataSpan(s / 3600))}</dd>
        <dt className="text-text-3">Telemetry history</dt>
        <dd className="tabular-nums">{fact(detail, telemetryHistory)}</dd>
      </dl>
    </Card>
  )
}

const TIMEZONES = [
  'UTC', 'America/New_York', 'America/Chicago', 'America/Denver', 'America/Los_Angeles', 'America/Sao_Paulo',
  'Europe/London', 'Europe/Paris', 'Europe/Berlin', 'Asia/Tokyo', 'Asia/Shanghai', 'Asia/Kolkata',
  'Asia/Singapore', 'Australia/Sydney', 'Pacific/Auckland',
]

const SELECT = 'h-control w-full rounded-lg border border-line-strong bg-surface px-2.5 text-[13px] text-text'

/** Hidden: they're saved, but most screens don't read them yet. */
function DisplayPreferences() {
  const { preferences, setPreference } = usePreferences()
  const zones = TIMEZONES.includes(preferences.timezone) ? TIMEZONES : [...TIMEZONES, preferences.timezone]
  return (
    <Card padding="none">
      <CardHead title="Dates and times" note="saved in this browser" />
      <div className="grid max-w-md gap-3.5 p-4">
        <div>
          <label htmlFor="pref-date-format" className="mb-1 block text-[13px] font-medium">Date format</label>
          <select
            id="pref-date-format"
            value={preferences.dateFormat}
            onChange={e => setPreference('dateFormat', e.target.value as 'relative' | 'absolute' | 'iso')}
            className={SELECT}
          >
            <option value="relative">Relative (5 minutes ago)</option>
            <option value="absolute">Absolute (25 Mar 2026, 15:45)</option>
            <option value="iso">ISO 8601 (2026-03-25T15:45:00Z)</option>
          </select>
        </div>
        <div>
          <label htmlFor="pref-timezone" className="mb-1 block text-[13px] font-medium">Timezone</label>
          <select
            id="pref-timezone"
            value={preferences.timezone}
            onChange={e => setPreference('timezone', e.target.value)}
            className={SELECT}
          >
            {zones.map(tz => <option key={tz} value={tz}>{tz.replace(/_/g, ' ')}</option>)}
          </select>
        </div>
      </div>
    </Card>
  )
}
