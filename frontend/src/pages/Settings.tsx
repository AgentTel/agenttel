import { useState, useCallback, useEffect, lazy, Suspense } from 'react'
import { Link, Navigate, useParams } from 'react-router-dom'
import { useSetPageLabel } from '../components/layout/PageTitleContext'
import { StatusBadge } from '../components/StatusBadge'
import { SmallSpinner } from '../components/Spinner'
import { toast } from 'sonner'
import {
  AccessError,
  api,
  type LLMConfig,
  type NotificationChannel,
  type BusinessValueSettings,
  type DigestPreview,
} from '../api/client'
import { Trash2, Check, AlertTriangle, Eye, EyeOff, ExternalLink, DollarSign, Mail, X as XIcon, ShieldOff } from 'lucide-react'
import { extensions } from '@extensions'
import { useAuth } from '../auth/useAuth'
import { TeamSettings } from '../components/TeamSettings'
import { settingsNav, settingsSections } from './settings/sections'
import { SettingsNav } from './settings/SettingsNav'
import { GeneralSection } from './settings/GeneralSection'
import { PoliciesSection } from './settings/PoliciesSection'
import { MAX_RECIPIENTS, recipientsFrom, refusalText, sendOutcome } from './settings/digestSend'
import { Button, toastRefused } from '@/ui'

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
      case 'llm': return <LLMTab />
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
// LLM Tab
// ---------------------------------------------------------------------------

function LLMTab() {
  return (
    <div className="space-y-6">
      <LLMConfigSection />

      {/* Link to LLM usage stats */}
      <section className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-6">
        <div className="flex items-center justify-between">
          <div>
            <h2 className="text-lg font-medium mb-1">Usage Statistics</h2>
            <p className="text-sm text-surface-600">
              View detailed LLM token usage, costs, and per-agent breakdowns.
            </p>
          </div>
          <Link
            to="/settings/usage"
            className="inline-flex items-center gap-2 px-4 py-2 text-sm rounded-md border border-surface-200 text-surface-700 hover:bg-surface-50 transition-colors"
          >
            View Usage
            <ExternalLink className="w-3.5 h-3.5" />
          </Link>
        </div>
      </section>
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
// LLM Configuration
// ---------------------------------------------------------------------------

const PROVIDER_MODELS: Record<string, { label: string; models: { value: string; label: string }[] }> = {
  anthropic: {
    label: 'Anthropic (Claude)',
    models: [
      { value: '', label: 'Default (Claude Sonnet 4.5)' },
      { value: 'claude-sonnet-4-5-20250929', label: 'Claude Sonnet 4.5' },
      { value: 'claude-haiku-4-5-20251001', label: 'Claude Haiku 4.5' },
      { value: 'claude-opus-4-6', label: 'Claude Opus 4.6' },
    ],
  },
  openai: {
    label: 'OpenAI (GPT)',
    models: [
      { value: '', label: 'Default (GPT-4o)' },
      { value: 'gpt-4o', label: 'GPT-4o' },
      { value: 'gpt-4o-mini', label: 'GPT-4o Mini' },
      { value: 'gpt-4-turbo', label: 'GPT-4 Turbo' },
    ],
  },
  gemini: {
    label: 'Google (Gemini)',
    models: [
      { value: '', label: 'Default (Gemini 2.5 Flash)' },
      { value: 'gemini-2.5-flash', label: 'Gemini 2.5 Flash' },
      { value: 'gemini-3-flash-preview', label: 'Gemini 3 Flash (Preview)' },
      { value: 'gemini-2.5-pro', label: 'Gemini 2.5 Pro' },
    ],
  },
}

function apiKeyProblem(provider: string, key: string, baseUrl: string): string {
  if (!key) return ''
  // A gateway or an OpenAI-compatible server uses its own keys (Ollama accepts any value).
  if (provider === 'anthropic' && !baseUrl && !key.startsWith('sk-ant-')) return 'Anthropic keys must start with "sk-ant-"'
  if (provider === 'openai' && !baseUrl && !key.startsWith('sk-')) return 'OpenAI keys must start with "sk-"'
  if (provider === 'gemini' && !key.startsWith('AIza')) return 'Google AI keys must start with "AIza"'
  return ''
}

export function LLMConfigSection() {
  const [config, setConfig] = useState<LLMConfig | null>(null)
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)

  // Form state
  const [provider, setProvider] = useState('anthropic')
  const [model, setModel] = useState('')
  const [apiKey, setApiKey] = useState('')
  const [baseUrl, setBaseUrl] = useState('')
  const [showKey, setShowKey] = useState(false)
  // Scope toggle — when unchecked, the background domain agents skip their
  // LLM-backed reason() path and use heuristics. Interactive chat is NOT
  // affected. Useful when quota is tight.
  const [backgroundAgentsEnabled, setBackgroundAgentsEnabled] = useState(true)

  // Test connection state
  const [testing, setTesting] = useState(false)
  const [testResult, setTestResult] = useState<{ success: boolean; message: string } | null>(null)

  // Killswitch state
  const isKillswitchActive = config?.llm_disabled ?? false

  const handleTestConnection = async () => {
    setTesting(true)
    setTestResult(null)
    try {
      const result = await api.testLlmConnection()
      setTestResult({
        success: result.success,
        message: result.success
          ? `Connected${result.latency_ms != null ? ` in ${Math.round(result.latency_ms)} ms` : ''}`
          : result.error || 'Connection failed',
      })
    } catch (err) {
      setTestResult({ success: false, message: err instanceof Error ? err.message : 'Connection test failed' })
    } finally {
      setTesting(false)
    }
  }

  useEffect(() => {
    api.getLLMConfig().then(data => {
      setConfig(data)
      setProvider(data.provider)
      setModel(data.model)
      setBaseUrl(data.base_url ?? '')
      setBackgroundAgentsEnabled(data.background_agents_enabled)
      setLoading(false)
    }).catch(() => setLoading(false))
  }, [])

  const hasChanges = config && (
    provider !== config.provider ||
    model !== config.model ||
    baseUrl !== (config.base_url ?? '') ||
    apiKey.length > 0 ||
    backgroundAgentsEnabled !== config.background_agents_enabled
  )

  const handleSave = async () => {
    setSaving(true)
    try {
      const update: Record<string, string | boolean> = {}
      if (config && provider !== config.provider) update.provider = provider
      if (config && model !== config.model) update.model = model
      if (config && baseUrl !== (config.base_url ?? '')) update.base_url = baseUrl
      if (apiKey) update.api_key = apiKey
      if (config && backgroundAgentsEnabled !== config.background_agents_enabled) {
        update.background_agents_enabled = backgroundAgentsEnabled
      }

      const wasDisabled = config?.llm_disabled
      const updated = await api.updateLLMConfig(update)
      setConfig(updated)
      setApiKey('')
      setShowKey(false)

      if (wasDisabled && !updated.llm_disabled) {
        toast.success('LLM re-enabled successfully')
      } else if (updated.reenable_error) {
        toast.error(`Config saved, but LLM still disabled: ${updated.reenable_error}`)
      } else {
        toast.success('LLM configuration saved')
      }
    } catch (err) {
      toast.error(`Failed to save: ${err instanceof Error ? err.message : 'Unknown error'}`)
    } finally {
      setSaving(false)
    }
  }

  const availableModels = PROVIDER_MODELS[provider]?.models ?? []
  // A self-hosted server names its own models, so the model is typed, not picked.
  const customServer = provider === 'openai' && baseUrl.trim() !== ''
  const apiKeyError = apiKeyProblem(provider, apiKey, baseUrl.trim())

  if (loading) {
    return (
      <section className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-6">
        <div className="flex items-center gap-2 text-sm text-surface-500">
          <SmallSpinner /> Loading LLM configuration...
        </div>
      </section>
    )
  }

  return (
    <section className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-6">
      <div className="flex items-center justify-between mb-4">
        <div>
          <h2 className="text-lg font-medium">LLM Configuration</h2>
          <p className="text-sm text-surface-600 mt-1">
            Configure the AI model that powers all agents. One API key is shared across all agents.
          </p>
        </div>
        <div className="flex items-center gap-2">
          {isKillswitchActive ? (
            <span className="flex items-center gap-1 text-xs text-red-700 bg-red-50 px-2 py-1 rounded-full">
              <ShieldOff className="w-3 h-3" />
              Disabled
            </span>
          ) : config?.api_key_set ? (
            <span className="flex items-center gap-1 text-xs text-green-700 bg-green-50 px-2 py-1 rounded-full">
              <Check className="w-3 h-3" />
              Connected
            </span>
          ) : (
            <span className="flex items-center gap-1 text-xs text-amber-700 bg-amber-50 px-2 py-1 rounded-full">
              <AlertTriangle className="w-3 h-3" />
              No API key — agents use heuristic fallback
            </span>
          )}
        </div>
      </div>

      {isKillswitchActive && (
        <div className="mb-4 rounded-lg border border-red-200 bg-red-50 px-4 py-3">
          <div className="flex items-start gap-2">
            <ShieldOff className="w-4 h-4 text-red-600 mt-0.5 shrink-0" />
            <div>
              <p className="text-sm font-medium text-red-800">LLM is disabled</p>
              <p className="text-sm text-red-700 mt-0.5">
                {config?.llm_disabled_reason || 'All LLM providers failed.'}
              </p>
              <p className="text-xs text-red-600 mt-1">
                Enter a valid API key and save to re-enable. The system will test the connection automatically.
              </p>
            </div>
          </div>
        </div>
      )}

      <div className="space-y-4">
        {/* Provider */}
        <div>
          <label className="text-sm font-medium text-surface-700 block mb-1">Provider</label>
          <select
            value={provider}
            onChange={e => {
              const newProvider = e.target.value
              if (newProvider !== provider) {
                const confirmed = window.confirm(
                  'Changing the LLM provider will require a new API key. Continue?'
                )
                if (!confirmed) return
              }
              setProvider(newProvider)
              setModel('')
              setApiKey('')
              setBaseUrl('')
            }}
            className="w-full max-w-xs bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 focus:outline-none focus:border-primary-600"
          >
            {Object.entries(PROVIDER_MODELS).map(([key, { label }]) => (
              <option key={key} value={key}>{label}</option>
            ))}
          </select>
        </div>

        {/* Base URL: it decides where the key goes, so it is always visible where it applies */}
        {(provider === 'openai' || provider === 'anthropic') && (
          <div>
            <label htmlFor="llm-base-url" className="text-sm font-medium text-surface-700 block mb-1">
              Base URL <span className="font-normal text-surface-500">(optional)</span>
            </label>
            <input
              id="llm-base-url"
              type="url"
              value={baseUrl}
              onChange={e => {
                const val = e.target.value
                setBaseUrl(val)
                // Back to OpenAI: a self-hosted model name means nothing there.
                if (!val.trim() && !availableModels.some(m => m.value === model)) setModel('')
              }}
              placeholder={provider === 'anthropic' ? 'https://api.anthropic.com' : 'https://api.openai.com/v1'}
              className="w-full max-w-lg bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 placeholder-surface-400 focus:outline-none focus:border-primary-600"
            />
            {provider === 'anthropic' ? (
              <p className="text-xs text-surface-500 mt-1">
                For a gateway that speaks the Anthropic API. The API key goes to it. Leave empty for Anthropic.
              </p>
            ) : (
              <p className="text-xs text-surface-500 mt-1">
                For Ollama, vLLM, LM Studio or another OpenAI-compatible server, e.g.{' '}
                <code>http://host.docker.internal:11434/v1</code>. Leave empty for OpenAI.
              </p>
            )}
          </div>
        )}

        {/* Model */}
        <div>
          <label htmlFor="llm-model" className="text-sm font-medium text-surface-700 block mb-1">Model</label>
          {customServer ? (
            <input
              id="llm-model"
              type="text"
              value={model}
              onChange={e => setModel(e.target.value)}
              placeholder="e.g. llama3.1:8b"
              className="w-full max-w-xs bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 placeholder-surface-400 focus:outline-none focus:border-primary-600"
            />
          ) : (
            <select
              id="llm-model"
              value={model}
              onChange={e => setModel(e.target.value)}
              className="w-full max-w-xs bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 focus:outline-none focus:border-primary-600"
            >
              {availableModels.map(m => (
                <option key={m.value} value={m.value}>{m.label}</option>
              ))}
            </select>
          )}
          <p className="text-xs text-surface-500 mt-1">
            {customServer
              ? 'The model name as your server lists it. Agents expect JSON output, so prefer a model that follows instructions well.'
              : 'All agents share this model. Choose a balance of quality and cost.'}
          </p>
        </div>

        {/* API Key */}
        <div>
          <label className="text-sm font-medium text-surface-700 block mb-1">API Key</label>
          <div className="flex items-center gap-2 max-w-lg">
            <div className="relative flex-1">
              <input
                type={showKey ? 'text' : 'password'}
                value={apiKey}
                onChange={e => setApiKey(e.target.value)}
                placeholder={config?.api_key_set ? '••••••••  (key is set — enter new to replace)' : 'Enter API key...'}
                className={`w-full bg-surface-50 border rounded-md px-3 py-2 text-sm text-surface-700 placeholder-surface-400 focus:outline-none pr-10 ${
                  apiKeyError
                    ? 'border-red-300 focus:border-red-500'
                    : 'border-surface-200 focus:border-primary-600'
                }`}
              />
              <button
                type="button"
                onClick={() => setShowKey(!showKey)}
                className="absolute right-2 top-1/2 -translate-y-1/2 text-surface-400 hover:text-surface-600"
                title={showKey ? 'Hide' : 'Show'}
                aria-label={showKey ? 'Hide API key' : 'Show API key'}
              >
                {showKey ? (
                  <EyeOff className="w-4 h-4" />
                ) : (
                  <Eye className="w-4 h-4" />
                )}
              </button>
            </div>
          </div>
          {apiKeyError && (
            <p className="text-xs text-red-600 mt-1">{apiKeyError}</p>
          )}
          <p className="text-xs text-surface-500 mt-1">
            {provider === 'anthropic'
              ? 'Get your key at console.anthropic.com'
              : provider === 'gemini'
              ? 'Get your key at aistudio.google.com'
              : customServer
              ? 'The key your server expects. Ollama accepts any value, e.g. "ollama".'
              : 'Get your key at platform.openai.com'}
          </p>
        </div>

        {/* Background-agent LLM toggle */}
        <div className="pt-2">
          <label className="flex items-start gap-3 cursor-pointer">
            <input
              type="checkbox"
              checked={backgroundAgentsEnabled}
              onChange={e => setBackgroundAgentsEnabled(e.target.checked)}
              className="mt-0.5 h-4 w-4 rounded border-surface-300 text-primary-600 focus:ring-primary-500"
            />
            <div>
              <div className="text-sm font-medium text-surface-700">
                Enable LLM for background domain agents
              </div>
              <p className="text-xs text-surface-500 mt-0.5 max-w-xl">
                When off, the background domain agents skip their LLM analysis step and use heuristics.
                Interactive chat is unaffected. Turn off when testing or when LLM quota is constrained.
              </p>
            </div>
          </label>
        </div>

        {/* Save + Test Connection */}
        <div className="pt-2 flex items-center gap-3">
          <button
            onClick={handleSave}
            disabled={!hasChanges || saving || !!apiKeyError}
            className="px-4 py-2 text-sm rounded-md bg-primary-600 text-white hover:bg-primary-500 disabled:opacity-40 disabled:cursor-not-allowed transition-all duration-200 flex items-center gap-2"
          >
            {saving && <SmallSpinner className="text-white" />}
            {saving ? 'Saving...' : 'Save Configuration'}
          </button>
          <button
            onClick={handleTestConnection}
            disabled={testing || !config?.api_key_set || !!hasChanges}
            title={
              !config?.api_key_set ? 'Save an API key first'
                : hasChanges ? 'Save first: the test uses the saved settings'
                  : undefined
            }
            className="px-4 py-2 text-sm rounded-md border border-surface-200 text-surface-700 hover:bg-surface-50 disabled:opacity-40 disabled:cursor-not-allowed transition-all duration-200 flex items-center gap-2"
          >
            {testing && <SmallSpinner />}
            {testing ? 'Testing...' : 'Test Connection'}
          </button>
          {testResult && (
            <span className={`inline-flex items-center gap-1 text-sm ${testResult.success ? 'text-green-700' : 'text-red-600'}`}>
              {testResult.success ? (
                <>
                  <Check className="w-4 h-4" />
                  {testResult.message || 'Connection successful'}
                </>
              ) : (
                <>
                  <XIcon className="w-4 h-4" />
                  {testResult.message || 'Connection failed'}
                </>
              )}
            </span>
          )}
        </div>
      </div>
    </section>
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
            <Button variant="primary" write="admin" onClick={() => void handleSave()} disabled={saving}>
              {saving ? 'Saving…' : 'Save Business Values'}
            </Button>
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
  const [sendResult, setSendResult] = useState<{ text: string; clean: boolean } | null>(null)
  const [sendError, setSendError] = useState('')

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

  const addresses = recipientsFrom(recipients)

  const handleSend = async () => {
    setSending(true)
    setSendResult(null)
    setSendError('')
    try {
      setSendResult(sendOutcome(await api.sendDigest(addresses)))
    } catch (err) {
      if (err instanceof AccessError) toastRefused(err.code, err.message)
      else setSendError(refusalText(err instanceof Error ? err.message : 'The digest wasn’t sent.'))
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
              onChange={e => { setSendError(''); setRecipients(e.target.value) }}
              aria-invalid={sendError ? true : undefined}
              placeholder="team@example.com, lead@example.com"
              className="w-full bg-surface-50 border border-surface-200 rounded-md px-3 py-2 text-sm text-surface-700 placeholder-surface-400 focus:outline-none focus:border-primary-600"
            />
            {(sendError || addresses.length > MAX_RECIPIENTS) && (
              <p role="alert" className="mt-1 text-xs font-medium text-text">{sendError || `A digest can go to up to ${MAX_RECIPIENTS} addresses.`}</p>
            )}
            <p className="text-xs text-surface-500 mt-1">
              Email addresses, up to {MAX_RECIPIENTS}, separated by commas. It only goes to the addresses here.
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
            <Button
              variant="primary"
              write="admin"
              onClick={() => void handleSend()}
              disabled={sending || addresses.length === 0 || addresses.length > MAX_RECIPIENTS}
            >
              {sending ? 'Sending…' : 'Send now'}
            </Button>
          </div>
          {sending && <p role="status" className="text-xs text-text-3">Sending can take a few minutes with a slow mail server.</p>}
          {sendResult && (
            <p role="status" className={`rounded-lg border border-line bg-surface-2 px-3 py-2 text-[13px] ${sendResult.clean ? 'text-text-2' : 'font-medium text-text'}`}>
              {sendResult.text}
            </p>
          )}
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
