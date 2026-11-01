import { useState, useCallback, useEffect, lazy, Suspense } from 'react'
import { Navigate, useParams } from 'react-router-dom'
import { useSetPageLabel } from '../components/layout/PageTitleContext'
import { StatusBadge } from '../components/StatusBadge'
import { SmallSpinner } from '../components/Spinner'
import { toast } from 'sonner'
import {
  api,
  type NotificationChannel,
  type BusinessValueSettings,
  type DigestPreview,
} from '../api/client'
import { Trash2, AlertTriangle, DollarSign, Mail } from 'lucide-react'
import { extensions } from '@extensions'
import { useAuth } from '../auth/useAuth'
import { TeamSettings } from '../components/TeamSettings'
import { settingsNav, settingsSections } from './settings/sections'
import { SettingsNav } from './settings/SettingsNav'
import { GeneralSection } from './settings/GeneralSection'
import { LlmSection } from './settings/LlmSection'
import { PoliciesSection } from './settings/PoliciesSection'

// Their own chunks: Settings opens on General, not on the usage charts.
const ConnectApp = lazy(() => import('./settings/ConnectApp').then(m => ({ default: m.ConnectApp })))
const LlmUsage = lazy(() => import('./LlmUsage').then(m => ({ default: m.LlmUsage })))
const AuditLog = lazy(() => import('./AuditLog').then(m => ({ default: m.AuditLog })))

const CHANNEL_TYPE_OPTIONS = [
  { value: 'in_app', label: 'In-App Notifications' },
  { value: 'slack', label: 'Slack' },
  { value: 'webhook', label: 'Custom Webhook' },
  { value: 'email', label: 'Email' },
]

const CHANNEL_META: Record<string, { label: string; description: string; configFields: { key: string; label: string; placeholder: string }[] }> = {
  in_app: {
    label: 'In-App Notifications',
    description: 'View notifications in the platform notification log',
    configFields: [],
  },
  slack: {
    label: 'Slack',
    description: 'Send alerts to a Slack channel via webhook',
    configFields: [{ key: 'url', label: 'Webhook URL', placeholder: 'https://hooks.slack.com/services/...' }],
  },
  webhook: {
    label: 'Custom Webhook',
    description: 'POST JSON payloads to a custom HTTP endpoint',
    configFields: [{ key: 'url', label: 'Endpoint URL', placeholder: 'https://your-endpoint.com/webhook' }],
  },
  email: {
    label: 'Email',
    description: 'Send email notifications (requires SMTP config)',
    configFields: [{ key: 'address', label: 'Email address', placeholder: 'team@example.com' }],
  },
}

// ---------------------------------------------------------------------------
// Main Settings page
// ---------------------------------------------------------------------------

/**
 * One page with a URL per section, /settings/<section> (mock 6). An unknown
 * section, or one this viewer can't open, goes to General.
 */
export function Settings() {
  const { section: requested } = useParams<{ section: string }>()
  const { authEnabled, user } = useAuth()
  const sections = settingsSections({
    isAdmin: authEnabled === true && user?.role === 'admin',
    extensionTabs: extensions.settingsTabs,
  })
  const current = sections.find(s => s.id === requested)
  useSetPageLabel(current?.label ?? 'General')

  if (!current) return <Navigate to="/settings/general" replace />

  const content = () => {
    switch (current.id) {
      case 'general': return <GeneralSection />
      case 'team': return <TeamSettings />
      case 'connect': return <ConnectApp />
      case 'policies': return <PoliciesSection />
      case 'llm': return <LlmSection />
      case 'usage': return <LlmUsage embedded />
      case 'business-value': return <BusinessValueTab />
      case 'notifications': return <NotificationChannelsSection />
      case 'audit': return <AuditLog />
      case 'digest': return <DigestTab />
    }
    const Tab = extensions.settingsTabs.find(t => t.id === current.id)?.Component
    return Tab ? <Tab /> : null
  }

  return (
    <div className="flex flex-col gap-4 sm:flex-row sm:gap-8">
      <SettingsNav entries={settingsNav(sections, extensions.navItems)} current={current.id} />
      <div className="min-w-0 flex-1 space-y-4">
        <h1 className="text-lg font-semibold text-text">{current.label}</h1>
        <Suspense fallback={<SmallSpinner />}>{content()}</Suspense>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Notification Channels Section
// ---------------------------------------------------------------------------

/** The config to show: config_display (secrets masked), or config from an older server. */
function shownConfig(ch: NotificationChannel): Record<string, unknown> {
  return ch.config_display ?? ch.config ?? {}
}

/** Headers and lists come as JSON values; masked secrets are already strings. */
function configValue(value: unknown): string {
  return typeof value === 'string' ? value : JSON.stringify(value)
}

function NotificationChannelsSection() {
  const [channels, setChannels] = useState<NotificationChannel[]>([])
  const [loading, setLoading] = useState(true)
  const [showAddForm, setShowAddForm] = useState(false)
  const [deletingId, setDeletingId] = useState<string | null>(null)
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null)

  // Load channels from backend
  const loadChannels = useCallback(async () => {
    try {
      const data = await api.listChannels()
      setChannels(data)
    } catch {
      // Silently fall back to empty — backend may not have channels yet
      setChannels([])
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => {
    loadChannels()
  }, [loadChannels])

  const handleDelete = async (id: string) => {
    setDeletingId(id)
    try {
      await api.deleteChannel(id)
      setChannels(prev => prev.filter(c => c.id !== id))
      toast.success( 'Channel deleted')
    } catch (err) {
      toast.error( `Failed to delete: ${err instanceof Error ? err.message : 'Unknown error'}`)
    } finally {
      setDeletingId(null)
      setConfirmDeleteId(null)
    }
  }

  const handleChannelCreated = (channel: NotificationChannel) => {
    setChannels(prev => [...prev, channel])
    setShowAddForm(false)
    toast.success( 'Channel created')
  }

  return (
    <section className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-6">
      <div className="flex items-center justify-between mb-4">
        <div>
          <h2 className="text-lg font-medium">Notification Channels</h2>
          <p className="text-sm text-surface-600 mt-1">
            Configure where agents send alerts for incidents, budget violations, and approvals.
          </p>
        </div>
        <button
          onClick={() => setShowAddForm(!showAddForm)}
          className="px-4 py-1.5 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500 transition-colors"
        >
          {showAddForm ? 'Cancel' : 'Add Channel'}
        </button>
      </div>

      {/* Add channel form */}
      {showAddForm && (
        <AddChannelForm onCreated={handleChannelCreated} onCancel={() => setShowAddForm(false)} />
      )}

      {/* Channels list */}
      {loading ? (
        <div className="flex items-center gap-2 text-sm text-surface-500 py-4">
          <SmallSpinner /> Loading channels...
        </div>
      ) : channels.length === 0 && !showAddForm ? (
        <div className="text-sm text-surface-500 py-4">
          No notification channels configured. Click "Add Channel" to set one up.
        </div>
      ) : (
        <div className="space-y-3">
          {channels.map(ch => {
            const meta = CHANNEL_META[ch.channel_type]
            return (
              <div
                key={ch.id}
                className={`rounded-lg border p-4 transition-colors ${
                  ch.enabled
                    ? 'border-primary-300 bg-primary-50/50'
                    : 'border-surface-200'
                }`}
              >
                <div className="flex items-center justify-between">
                  <div className="flex items-center gap-3">
                    <span
                      className={`inline-block w-2 h-2 rounded-full ${
                        ch.enabled ? 'bg-green-500' : 'bg-surface-400'
                      }`}
                    />
                    <div>
                      <p className="text-sm font-medium text-surface-800">
                        {meta?.label ?? ch.channel_type}
                      </p>
                      <p className="text-xs text-surface-500 mt-0.5">
                        {meta?.description ?? `Channel type: ${ch.channel_type}`}
                      </p>
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <StatusBadge variant={ch.enabled ? 'running' : 'stopped'} label={ch.enabled ? 'Enabled' : 'Disabled'} />
                    {confirmDeleteId === ch.id ? (
                      <div className="flex items-center gap-1">
                        <button
                          onClick={() => handleDelete(ch.id)}
                          disabled={deletingId === ch.id}
                          className="px-2 py-1 text-xs rounded bg-red-600 text-white hover:bg-red-500 disabled:opacity-40"
                        >
                          {deletingId === ch.id ? 'Deleting...' : 'Confirm'}
                        </button>
                        <button
                          onClick={() => setConfirmDeleteId(null)}
                          className="px-2 py-1 text-xs rounded border border-surface-200 text-surface-600 hover:bg-surface-100"
                        >
                          No
                        </button>
                      </div>
                    ) : (
                      <button
                        onClick={() => setConfirmDeleteId(ch.id)}
                        className="p-1 text-surface-400 hover:text-red-600 transition-colors"
                        title="Delete channel"
                        aria-label="Delete channel"
                      >
                        <Trash2 className="w-4 h-4" />
                      </button>
                    )}
                  </div>
                </div>
                {/* Show config values, secrets masked */}
                {Object.keys(shownConfig(ch)).length > 0 && (
                  <div className="mt-3 ml-5 space-y-1">
                    {Object.entries(shownConfig(ch)).map(([key, value]) => (
                      <div key={key} className="text-xs">
                        <span className="text-surface-500">{key}: </span>
                        <span className="text-surface-700 font-mono">{configValue(value)}</span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            )
          })}
        </div>
      )}
    </section>
  )
}

function AddChannelForm({ onCreated, onCancel }: {
  onCreated: (channel: NotificationChannel) => void
  onCancel: () => void
}) {
  const [channelType, setChannelType] = useState('in_app')
  const [enabled, setEnabled] = useState(true)
  const [config, setConfig] = useState<Record<string, string>>({})
  const [saving, setSaving] = useState(false)

  const meta = CHANNEL_META[channelType]

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setSaving(true)
    try {
      const channel = await api.createChannel({
        channel_type: channelType,
        enabled,
        config,
      })
      onCreated(channel)
    } catch (err) {
      toast.error( `Failed to create channel: ${err instanceof Error ? err.message : 'Unknown error'}`)
    } finally {
      setSaving(false)
    }
  }

  return (
    <div className="mb-4 rounded-lg border border-surface-200 bg-surface-50 p-4">
      <h3 className="text-sm font-medium text-surface-800 mb-3">New Notification Channel</h3>
      <form onSubmit={handleSubmit} className="space-y-3">
        <div className="grid grid-cols-1 md:grid-cols-2 gap-3">
          <div>
            <label className="text-xs text-surface-500 block mb-1">Channel Type</label>
            <select
              value={channelType}
              onChange={e => {
                setChannelType(e.target.value)
                setConfig({})
              }}
              className="w-full bg-[var(--color-card-bg,#ffffff)] border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 focus:outline-none focus:border-primary-600"
            >
              {CHANNEL_TYPE_OPTIONS.map(opt => (
                <option key={opt.value} value={opt.value}>{opt.label}</option>
              ))}
            </select>
          </div>
          <div>
            <label className="text-xs text-surface-500 block mb-1">Status</label>
            <div className="flex items-center gap-2 pt-1">
              <button
                type="button"
                onClick={() => setEnabled(!enabled)}
                className={`w-9 h-5 rounded-full transition-colors relative ${
                  enabled ? 'bg-primary-600' : 'bg-surface-300'
                }`}
                role="switch"
                aria-checked={enabled}
                aria-label="Channel enabled"
              >
                <span
                  className={`absolute top-0.5 left-0.5 w-4 h-4 rounded-full bg-white transition-transform ${
                    enabled ? 'translate-x-4' : ''
                  }`}
                />
              </button>
              <span className="text-sm text-surface-700">{enabled ? 'Enabled' : 'Disabled'}</span>
            </div>
          </div>
        </div>

        {meta?.configFields.map(field => (
          <div key={field.key}>
            <label className="text-xs text-surface-500 block mb-1">{field.label}</label>
            <input
              type="text"
              value={config[field.key] || ''}
              onChange={e => setConfig(prev => ({ ...prev, [field.key]: e.target.value }))}
              placeholder={field.placeholder}
              className="w-full bg-[var(--color-card-bg,#ffffff)] border border-surface-200 rounded-md px-3 py-1.5 text-sm text-surface-700 placeholder-surface-400 focus:outline-none focus:border-primary-600"
            />
          </div>
        ))}

        <div className="flex items-center gap-2 pt-1">
          <button
            type="submit"
            disabled={saving}
            className="px-4 py-1.5 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500 disabled:opacity-40 transition-colors flex items-center gap-2"
          >
            {saving && <SmallSpinner className="text-white" />}
            {saving ? 'Creating...' : 'Create Channel'}
          </button>
          <button
            type="button"
            onClick={onCancel}
            className="px-4 py-1.5 text-sm rounded-md border border-surface-200 text-surface-700 hover:bg-surface-100 transition-colors"
          >
            Cancel
          </button>
        </div>
      </form>
    </div>
  )
}

// ---------------------------------------------------------------------------
// Business Value Tab
// ---------------------------------------------------------------------------

const DIGEST_SCHEDULE_OPTIONS = [
  { value: 'weekly-mon-9am', label: 'Weekly - Monday 9:00 AM' },
  { value: 'weekly-mon-8am', label: 'Weekly - Monday 8:00 AM' },
  { value: 'weekly-fri-5pm', label: 'Weekly - Friday 5:00 PM' },
  { value: 'biweekly-mon-9am', label: 'Biweekly - Monday 9:00 AM' },
  { value: 'monthly-1st-9am', label: 'Monthly - 1st day 9:00 AM' },
]

function BusinessValueTab() {
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [revenuePerTx, setRevenuePerTx] = useState('')
  const [costPerMinDowntime, setCostPerMinDowntime] = useState('')
  const [avgUsersPerHour, setAvgUsersPerHour] = useState('')
  const [isConfigured, setIsConfigured] = useState(false)

  useEffect(() => {
    api.getBusinessValue()
      .then(data => {
        if (data.defaultRevenuePerTransaction > 0) {
          setRevenuePerTx(String(data.defaultRevenuePerTransaction))
          setIsConfigured(true)
        }
        if (data.defaultCostPerMinuteDowntime > 0) {
          setCostPerMinDowntime(String(data.defaultCostPerMinuteDowntime))
          setIsConfigured(true)
        }
        setLoading(false)
      })
      .catch(() => setLoading(false))
  }, [])

  const handleSave = async () => {
    setSaving(true)
    try {
      const config: BusinessValueSettings = {
        services: {},
        defaultRevenuePerTransaction: parseFloat(revenuePerTx) || 0,
        defaultCostPerMinuteDowntime: parseFloat(costPerMinDowntime) || 0,
      }
      await api.setBusinessValue(config)
      setIsConfigured(config.defaultRevenuePerTransaction > 0 || config.defaultCostPerMinuteDowntime > 0)
      toast.success('Business value settings saved')
    } catch (err) {
      toast.error(`Failed to save: ${err instanceof Error ? err.message : 'Unknown error'}`)
    } finally {
      setSaving(false)
    }
  }

  if (loading) {
    return (
      <div className="space-y-6">
        <section className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-6">
          <div className="flex items-center gap-2 text-sm text-surface-500">
            <SmallSpinner /> Loading business value configuration...
          </div>
        </section>
      </div>
    )
  }

  return (
    <div className="space-y-6">
      <section className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-6">
        <div className="flex items-start gap-4 mb-6">
          <div className="p-3 bg-green-50 rounded-lg">
            <DollarSign className="w-6 h-6 text-green-600" />
          </div>
          <div>
            <h2 className="text-lg font-medium">Business Value</h2>
            <p className="text-sm text-surface-600 mt-1">
              Configure financial context so agents can calculate revenue impact, cost of downtime,
              and ROI in business terms — not just technical metrics.
            </p>
          </div>
        </div>

        {!isConfigured && (
          <div className="mb-6 rounded-lg border border-amber-200 bg-amber-50 px-4 py-3">
            <div className="flex items-center gap-2">
              <AlertTriangle className="w-4 h-4 text-amber-600" />
              <p className="text-sm text-amber-800">
                Not configured yet. Reports will show operational impact only. Add values below to see financial impact.
              </p>
            </div>
          </div>
        )}

        <div className="space-y-4 max-w-md">
          <div>
            <label className="text-sm font-medium text-surface-700 block mb-1">Revenue per transaction</label>
            <div className="relative">
              <span className="absolute left-3 top-1/2 -translate-y-1/2 text-surface-400 text-sm">$</span>
              <input
                type="number"
                min="0"
                step="0.01"
                value={revenuePerTx}
                onChange={e => setRevenuePerTx(e.target.value)}
                placeholder="0.00"
                className="w-full bg-surface-50 border border-surface-200 rounded-md pl-7 pr-3 py-2 text-sm text-surface-700 placeholder-surface-400 focus:outline-none focus:border-primary-600"
              />
            </div>
            <p className="text-xs text-surface-500 mt-1">
              Average revenue generated per successful transaction or request.
            </p>
          </div>

          <div>
            <label className="text-sm font-medium text-surface-700 block mb-1">Cost per minute of downtime</label>
            <div className="relative">
              <span className="absolute left-3 top-1/2 -translate-y-1/2 text-surface-400 text-sm">$</span>
              <input
                type="number"
                min="0"
                step="1"
                value={costPerMinDowntime}
                onChange={e => setCostPerMinDowntime(e.target.value)}
                placeholder="0"
                className="w-full bg-surface-50 border border-surface-200 rounded-md pl-7 pr-3 py-2 text-sm text-surface-700 placeholder-surface-400 focus:outline-none focus:border-primary-600"
              />
            </div>
            <p className="text-xs text-surface-500 mt-1">
              Estimated cost per minute when services are degraded or unavailable.
            </p>
          </div>

          <div>
            <label className="text-sm font-medium text-surface-700 block mb-1">Average users per hour</label>
            <input
              type="number"
              min="0"
              step="1"
              value={avgUsersPerHour}
              onChange={e => setAvgUsersPerHour(e.target.value)}
              placeholder="0"
              className="w-full bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 placeholder-surface-400 focus:outline-none focus:border-primary-600"
            />
            <p className="text-xs text-surface-500 mt-1">
              Average number of active users per hour. Used to estimate user impact during incidents.
            </p>
          </div>

          <div className="pt-2">
            <button
              onClick={handleSave}
              disabled={saving}
              className="px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500 disabled:opacity-40 disabled:cursor-not-allowed transition-all duration-200 flex items-center gap-2"
            >
              {saving && <SmallSpinner className="text-white" />}
              {saving ? 'Saving...' : 'Save Business Values'}
            </button>
          </div>
        </div>
      </section>

      {/* Impact preview */}
      {isConfigured && (
        <section className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-6">
          <h3 className="text-sm font-medium text-surface-700 mb-3">Impact preview</h3>
          <div className="grid grid-cols-2 gap-4 text-sm">
            <div className="bg-surface-50 rounded-lg p-3">
              <p className="text-xs text-surface-500 mb-1">1 minute outage</p>
              <p className="text-lg font-semibold text-red-600">
                ${parseFloat(costPerMinDowntime || '0').toLocaleString()}
              </p>
            </div>
            <div className="bg-surface-50 rounded-lg p-3">
              <p className="text-xs text-surface-500 mb-1">Revenue per 1K transactions</p>
              <p className="text-lg font-semibold text-green-600">
                ${(parseFloat(revenuePerTx || '0') * 1000).toLocaleString()}
              </p>
            </div>
          </div>
        </section>
      )}
    </div>
  )
}

// ---------------------------------------------------------------------------
// Digest Tab
// ---------------------------------------------------------------------------

export function DigestTab() {
  const [schedule, setSchedule] = useState('weekly-mon-9am')
  const [recipients, setRecipients] = useState('')
  const [previewing, setPreviewing] = useState(false)
  const [sending, setSending] = useState(false)
  const [preview, setPreview] = useState<DigestPreview | null>(null)

  const handlePreview = async () => {
    setPreviewing(true)
    try {
      const data = await api.previewDigest()
      setPreview(data)
    } catch (err) {
      toast.error(`Failed to load preview: ${err instanceof Error ? err.message : 'Unknown error'}`)
    } finally {
      setPreviewing(false)
    }
  }

  const handleSend = async () => {
    setSending(true)
    try {
      await api.sendDigest()
      toast.success('Digest sent successfully')
    } catch (err) {
      toast.error(`Failed to send digest: ${err instanceof Error ? err.message : 'Unknown error'}`)
    } finally {
      setSending(false)
    }
  }

  return (
    <div className="space-y-6">
      <section className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-6">
        <div className="flex items-start gap-4 mb-6">
          <div className="p-3 bg-blue-50 rounded-lg">
            <Mail className="w-6 h-6 text-blue-600" />
          </div>
          <div>
            <h2 className="text-lg font-medium">Weekly Digest</h2>
            <p className="text-sm text-surface-600 mt-1">
              Send a recurring reliability summary to your team. Includes agent activity, incidents resolved,
              SLO compliance, and recommendations.
            </p>
          </div>
        </div>

        <div className="space-y-4 max-w-md">
          <div>
            <label className="text-sm font-medium text-surface-700 block mb-1">Schedule</label>
            <select
              value={schedule}
              onChange={e => setSchedule(e.target.value)}
              className="w-full bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 focus:outline-none focus:border-primary-600"
            >
              {DIGEST_SCHEDULE_OPTIONS.map(opt => (
                <option key={opt.value} value={opt.value}>{opt.label}</option>
              ))}
            </select>
            <p className="text-xs text-surface-500 mt-1">
              When the digest will be automatically sent.
            </p>
          </div>

          <div>
            <label className="text-sm font-medium text-surface-700 block mb-1">Recipients</label>
            <input
              type="text"
              value={recipients}
              onChange={e => setRecipients(e.target.value)}
              placeholder="team@example.com, lead@example.com"
              className="w-full bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 placeholder-surface-400 focus:outline-none focus:border-primary-600"
            />
            <p className="text-xs text-surface-500 mt-1">
              Comma-separated email addresses. Leave empty to send to all team members.
            </p>
          </div>

          <div className="flex items-center gap-2 pt-2">
            <button
              onClick={handlePreview}
              disabled={previewing}
              className="px-4 py-2 text-sm rounded-md border border-surface-200 text-surface-700 hover:bg-surface-50 disabled:opacity-40 transition-colors flex items-center gap-2"
            >
              {previewing && <SmallSpinner />}
              {previewing ? 'Loading...' : 'Preview'}
            </button>
            <button
              onClick={handleSend}
              disabled={sending}
              className="px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500 disabled:opacity-40 transition-colors flex items-center gap-2"
            >
              {sending && <SmallSpinner className="text-white" />}
              {sending ? 'Sending...' : 'Send Now'}
            </button>
          </div>
        </div>
      </section>

      {/* Preview panel */}
      {preview && (
        <section className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-6">
          <div className="flex items-center justify-between mb-4">
            <h3 className="text-sm font-medium text-surface-700">Digest Preview</h3>
            <button
              onClick={() => setPreview(null)}
              className="text-xs text-surface-500 hover:text-surface-700 transition-colors"
            >
              Close
            </button>
          </div>
          <div className="border border-surface-200 rounded-lg overflow-hidden">
            <div className="bg-surface-50 px-4 py-2 border-b border-surface-200">
              <p className="text-sm font-medium text-surface-800">{preview.subject}</p>
            </div>
            {preview.body_html ? (
              // The digest names services from telemetry, so render it where no script can run.
              <iframe
                title="Digest preview"
                sandbox=""
                srcDoc={preview.body_html}
                className="block w-full h-96 bg-white"
              />
            ) : (
              <pre className="p-4 text-sm text-surface-700 max-h-96 overflow-y-auto whitespace-pre-wrap font-sans">
                {preview.body_text}
              </pre>
            )}
          </div>
        </section>
      )}
    </div>
  )
}
