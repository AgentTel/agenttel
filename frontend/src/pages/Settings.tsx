import { useState, useEffect, lazy, Suspense } from 'react'
import { Navigate, useParams } from 'react-router-dom'
import { useSetPageLabel } from '../components/layout/PageTitleContext'
import { SmallSpinner } from '../components/Spinner'
import { toast } from 'sonner'
import {
  AccessError,
  api,
  type BusinessValueSettings,
  type DigestPreview,
} from '../api/client'
import { AlertTriangle, DollarSign, Mail } from 'lucide-react'
import { extensions } from '@extensions'
import { useAuth } from '../auth/useAuth'
import { TeamSettings } from '../components/TeamSettings'
import { settingsNav, settingsSections } from './settings/sections'
import { SettingsNav } from './settings/SettingsNav'
import { GeneralSection } from './settings/GeneralSection'
import { LlmSection } from './settings/LlmSection'
import { NotificationsSection } from './settings/NotificationsSection'
import { PoliciesSection } from './settings/PoliciesSection'
import { MAX_RECIPIENTS, recipientsFrom, refusalText, sendOutcome } from './settings/digestSend'
import { Button, PageHeading, toastRefused } from '@/ui'

// Their own chunks: Settings opens on General, not on the usage charts.
const ConnectApp = lazy(() => import('./settings/ConnectApp').then(m => ({ default: m.ConnectApp })))
const LlmUsage = lazy(() => import('./LlmUsage').then(m => ({ default: m.LlmUsage })))
const AuditLog = lazy(() => import('./AuditLog').then(m => ({ default: m.AuditLog })))

// ---------------------------------------------------------------------------
// Main Settings page
// ---------------------------------------------------------------------------

/**
 * One page with a URL per section, /settings/<section>. An unknown
 * section, or one this viewer can't open, goes to General.
 */
export function Settings() {
  const { section: requested } = useParams<{ section: string }>()
  const { authEnabled, user } = useAuth()
  const sections = settingsSections({
    signedIn: authEnabled === true && user != null,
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
      case 'usage': return <LlmUsage />
      case 'business-value': return <BusinessValueTab />
      case 'notifications': return <NotificationsSection />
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
        {/* The tab's title names Settings after the section, as the top bar's breadcrumb does: "General · Settings · AgentTel" */}
        <PageHeading text={current.label} within="Settings" className="text-lg font-semibold text-text" />
        <Suspense fallback={<SmallSpinner />}>{content()}</Suspense>
      </div>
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
              Average number of active users per hour.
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
              Send a recurring summary to your team. Includes agent activity, SLO compliance and recommendations.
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
