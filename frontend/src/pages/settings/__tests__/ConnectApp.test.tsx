import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'
import type { ReactElement } from 'react'
import type { IngestionKey, TelemetryVerification } from '@/api/client'
import { WriteAccessProvider } from '@/ui'

const now = Date.now()
const ago = (ms: number) => new Date(now - ms).toISOString()
const RAW_FIRST = 'at_fake5a90d24f6b8e13c7a2f9d04e6b51c8a3f7e2d9e0b52d'
const ENDPOINT = 'http://agenttel.internal:4318'

// Bodies as GET /api/onboarding/verify-telemetry serves them
const FRESH: TelemetryVerification = {
  checklist: { api_key_created: true, telemetry_received: false, services_discovered: false, slos_proposed: false },
  services_count: 0,
  service_names: [],
  ingestion: { spans_total: 0, metrics_total: 0, logs_total: 0 },
  all_steps_complete: false,
  tenant_id: 'default',
  otlp_endpoint: ENDPOINT,
  first_span_at: null,
  first_span_service: null,
  last_span_at: null,
  spans_per_second: null,
  services_sending: [],
  services_found: 0,
  pending_proposals: 0,
  slo_count: 0,
  budgets_warming_until: null,
  rejected_recent: { count: 0, window_minutes: 5, key_prefixes: [] },
}
const ARRIVED: TelemetryVerification = {
  ...FRESH,
  first_span_at: ago(2_000),
  first_span_service: 'checkout',
  last_span_at: ago(2_000),
  spans_per_second: 0.4,
  services_sending: ['checkout'],
  service_names: ['checkout'],
}
const RUNNING: TelemetryVerification = {
  ...ARRIVED,
  first_span_at: ago(3 * 86_400_000),
  services_sending: ['checkout', 'search'],
  service_names: ['checkout', 'search'],
  spans_per_second: 1219,
}

const KEYS: IngestionKey[] = [
  { id: 'k-first', name: 'first-app', client_name: '', environment: '', created_at: ago(360_000), revoked_at: null,
    is_active: true, rate_limit_rpm: 10000, key_prefix: 'at_7c1e5a90d', last_used_at: null },
  { id: 'k-old', name: 'checkout-prod', client_name: '', environment: 'production', created_at: ago(86_400_000),
    revoked_at: new Date(now + 3_600_000).toISOString(), is_active: true, rate_limit_rpm: 10000, last_used_at: ago(120_000) },
  { id: 'k-gone', name: 'old-ci', client_name: '', environment: 'staging', created_at: ago(9 * 86_400_000),
    revoked_at: ago(86_400_000), is_active: false, rate_limit_rpm: 10000, last_used_at: null },
]

const api = vi.hoisted(() => ({
  verifyTelemetry: vi.fn(),
  createFirstAppKey: vi.fn(),
  listIngestionKeys: vi.fn(),
  createIngestionKey: vi.fn(),
  rotateKey: vi.fn(),
  revokeIngestionKey: vi.fn(),
}))
vi.mock('@/api/client', async importOriginal => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return { ...actual, api: { ...actual.api, ...api } }
})

const auth = vi.hoisted(() => ({
  value: { authEnabled: true as boolean | null, user: { role: 'admin' } as { role: string } | null, readOnlyDemo: false, quickstartUrl: null as string | null },
}))
vi.mock('@/auth/useAuth', () => ({ useAuth: () => auth.value }))

const { copyWithToast } = vi.hoisted(() => ({ copyWithToast: vi.fn() }))
vi.mock('@/lib/clipboard', () => ({ copyWithToast }))
vi.mock('sonner', () => ({ toast: Object.assign(vi.fn(), { error: vi.fn(), success: vi.fn() }) }))

import { ConnectApp } from '../ConnectApp'

function renderConnect(ui: ReactElement = <ConnectApp />, route = '/settings/connect') {
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } })
  const { readOnlyDemo, user, quickstartUrl } = auth.value
  const view = render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[route]}>
        <WriteAccessProvider readOnlyDemo={readOnlyDemo} role={user?.role ?? null} quickstartUrl={quickstartUrl}>
          {ui}
        </WriteAccessProvider>
      </MemoryRouter>
    </QueryClientProvider>,
  )
  return { ...view, queryClient }
}

const snippet = () => screen.getByLabelText(/snippet$/, { selector: 'pre' })

beforeEach(() => {
  auth.value = { authEnabled: true, user: { role: 'admin' }, readOnlyDemo: false, quickstartUrl: null }
  localStorage.clear()
  api.verifyTelemetry.mockResolvedValue(FRESH)
  api.createFirstAppKey.mockResolvedValue({
    id: 'k-first', name: 'first-app', key_prefix: 'at_7c1e5a90d', raw_key: RAW_FIRST,
    revealable_until: new Date(now + 23 * 3_600_000).toISOString(), last_used_at: null, otlp_endpoint: ENDPOINT, created: true,
  })
  api.listIngestionKeys.mockResolvedValue(KEYS)
  copyWithToast.mockResolvedValue(true)
})
afterEach(() => vi.clearAllMocks())

describe('Connect your app: a fresh install', () => {
  it('makes the first-app key once and fills it into the snippet, with this server\'s address', async () => {
    renderConnect()
    expect(await screen.findByText('Waiting for the first span')).toBeInTheDocument()
    expect(await screen.findByLabelText('ingest key')).toHaveTextContent(RAW_FIRST)
    expect(screen.getByText('Your key: first-app')).toBeInTheDocument()
    expect(api.createFirstAppKey).toHaveBeenCalledTimes(1)
    expect(snippet()).toHaveTextContent(`X-AgentTel-API-Key=${RAW_FIRST}`)
    expect(snippet()).toHaveTextContent(`OTEL_EXPORTER_OTLP_ENDPOINT=${ENDPOINT}`)
    expect(screen.getAllByRole('status').some(el => /Waiting for the first span…/.test(el.textContent ?? ''))).toBe(true)
  })

  it('copies the snippet as shown, with the key and the service name typed', async () => {
    renderConnect()
    await screen.findByLabelText('ingest key')
    fireEvent.change(screen.getByLabelText('Service name'), { target: { value: 'checkout' } })
    expect(snippet()).toHaveTextContent('OTEL_SERVICE_NAME=checkout')
    fireEvent.click(screen.getByRole('button', { name: 'Copy the Any SDK snippet' }))
    expect(copyWithToast).toHaveBeenCalledWith(expect.stringContaining('OTEL_SERVICE_NAME=checkout'), 'Any SDK snippet')
    expect(copyWithToast.mock.calls[0][0]).toContain(RAW_FIRST)
  })

  it('opens on Any SDK, moves between languages with the arrow keys, and remembers the last one', async () => {
    const first = renderConnect()
    await screen.findByLabelText('ingest key')
    const anySdk = screen.getByRole('tab', { name: 'Any SDK' })
    expect(anySdk).toHaveAttribute('aria-selected', 'true')
    fireEvent.keyDown(anySdk, { key: 'ArrowRight' })
    expect(screen.getByRole('tab', { name: 'Python' })).toHaveAttribute('aria-selected', 'true')
    expect(snippet()).toHaveTextContent('opentelemetry-instrument python app.py')
    await waitFor(() => expect(localStorage.getItem('agenttel.connect.lang')).toBe('python'))
    first.unmount()

    renderConnect()
    await screen.findByLabelText('ingest key')
    await waitFor(() => expect(screen.getByRole('tab', { name: 'Python' })).toHaveAttribute('aria-selected', 'true'))
  })

  it('says which key was turned away when requests are rejected', async () => {
    api.verifyTelemetry.mockResolvedValue({ ...FRESH, rejected_recent: { count: 12, window_minutes: 5, key_prefixes: ['at_8fQ1x'] } })
    renderConnect()
    expect(await screen.findByText('Requests arriving, but rejected')).toBeInTheDocument()
    expect(screen.getByText('12 requests rejected')).toBeInTheDocument()
    expect(screen.getByText('at_8fQ1x…')).toBeInTheDocument()
  })

  it('ticks the steps when the first span arrives, and stops showing the key', async () => {
    const { queryClient } = renderConnect()
    await screen.findByLabelText('ingest key')
    api.verifyTelemetry.mockResolvedValue(ARRIVED)
    await act(() => queryClient.refetchQueries({ queryKey: ['onboarding', 'verify-telemetry'] }))

    expect(await screen.findByText('Received from checkout')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Open checkout →' })).toHaveAttribute('href', '/services/checkout')
    expect(screen.getByText(/First span from checkout/)).toBeInTheDocument()
    const next = screen.getByText(/^Next: the SLO agent/)
    expect(next).toHaveTextContent(
      "Next: the SLO agent proposes availability SLOs for checkout once your requests show what targets they support, and latency SLOs after 5 hours with requests; they'll wait for you in Decisions.",
    )
    expect(within(next).getByRole('link', { name: 'Decisions' })).toHaveAttribute('href', '/decisions')
    expect(screen.queryByText(RAW_FIRST)).not.toBeInTheDocument()
    expect(snippet()).toHaveTextContent('X-AgentTel-API-Key=YOUR_INGEST_KEY')
    const steps = within(screen.getByRole('list', { name: 'Connect your app' })).getAllByRole('listitem')
    expect(steps[2]).toHaveTextContent('Done')
  })

  it('says so when the server cannot be reached', async () => {
    api.verifyTelemetry.mockRejectedValue(new Error('502'))
    renderConnect()
    expect(await screen.findByText("Couldn't check for data")).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument()
  })

  it('shows nothing it cannot back while it checks', async () => {
    api.verifyTelemetry.mockReturnValue(new Promise(() => {}))
    renderConnect()
    expect(screen.getByText('Checking for data…')).toBeInTheDocument()
    expect(screen.queryByRole('list', { name: 'Connect your app' })).not.toBeInTheDocument()
    expect(api.createFirstAppKey).not.toHaveBeenCalled()
  })
})

describe('Connect your app: from a container', () => {
  const LOCAL = { ...FRESH, otlp_endpoint: 'http://localhost:14318', otlp_network: 'agenttel-otlp-14318' }
  const compose = () => screen.queryByLabelText('Compose snippet')

  it('gives a Collector the address that works in a container, and the lines that make it work', async () => {
    api.verifyTelemetry.mockResolvedValue(LOCAL)
    renderConnect(<ConnectApp />, '/settings/connect?lang=collector')
    await screen.findByLabelText('ingest key')
    expect(screen.getByLabelText('Collector snippet')).toHaveTextContent('endpoint: http://agenttel:4318')
    expect(screen.getByLabelText('Collector snippet')).toHaveTextContent(RAW_FIRST)
    expect(compose()).toHaveTextContent('name: agenttel-otlp-14318')
    expect(screen.getByText('Its receivers must listen on 0.0.0.0, not on a hostname.')).toBeInTheDocument()
    expect(screen.getByText(/One that runs directly on this machine sends to/)).toHaveTextContent('http://localhost:14318')
  })

  it.each([
    ['env', 'Any SDK snippet'],
    ['python', 'Python snippet'],
    ['node', 'Node.js snippet'],
    ['java', 'Java snippet'],
    ['go', 'Go snippet'],
  ])('says on the %s tab how an app in a container gets there, with the lines to copy', async (lang, label) => {
    api.verifyTelemetry.mockResolvedValue(LOCAL)
    renderConnect(<ConnectApp />, `/settings/connect?lang=${lang}`)
    await screen.findByLabelText('ingest key')
    expect(screen.getByLabelText(label)).toHaveTextContent('OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:14318')
    expect(screen.getByText(/Is your app in a container\?/)).toHaveTextContent(
      /^Is your app in a container\? There, localhost is the container itself: send to http:\/\/agenttel:4318 and put the container on AgentTel's network\.$/,
    )
    expect(compose()?.textContent).toContain("# docker-compose.yml of your app's project\nservices:\n  app:  # your app's service name\n")
    expect(compose()).toHaveTextContent('name: agenttel-otlp-14318')
    expect(screen.getByText('Started it with docker run?')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Copy the docker run snippet' }))
    expect(copyWithToast).toHaveBeenCalledWith('docker network connect agenttel-otlp-14318 <container>', 'docker run snippet')
  })

  it("keeps an app's lines off the Collector tab", async () => {
    api.verifyTelemetry.mockResolvedValue(LOCAL)
    renderConnect(<ConnectApp />, '/settings/connect?lang=collector')
    await screen.findByLabelText('ingest key')
    expect(compose()).toHaveTextContent("# docker-compose.yml of your Collector's project")
    expect(screen.queryByLabelText('docker run snippet')).not.toBeInTheDocument()
    expect(screen.queryByText(/Is your app in a container/)).not.toBeInTheDocument()
  })

  it('says nothing about containers where the address works in one too', async () => {
    renderConnect(<ConnectApp />, '/settings/connect?lang=collector')
    await screen.findByLabelText('ingest key')
    expect(snippet()).toHaveTextContent(`endpoint: ${ENDPOINT}`)
    expect(compose()).not.toBeInTheDocument()
    expect(screen.queryByText(/in a container/)).not.toBeInTheDocument()
  })
})

describe('Connect your app: an app that has an SDK already', () => {
  const line = () => screen.queryByText(/App already has an OpenTelemetry SDK\?/)

  it.each(['python', 'node', 'java', 'go'])('is sent from the %s tab to Any SDK', async lang => {
    renderConnect(<ConnectApp />, `/settings/connect?lang=${lang}`)
    await screen.findByLabelText('ingest key')
    expect(line()).toHaveTextContent(/^App already has an OpenTelemetry SDK\? Use Any SDK\.$/)

    fireEvent.click(screen.getByRole('button', { name: 'Any SDK' }))
    const anySdk = screen.getByRole('tab', { name: 'Any SDK' })
    expect(anySdk).toHaveAttribute('aria-selected', 'true')
    expect(anySdk).toHaveFocus()
    expect(screen.getByLabelText('Any SDK snippet')).toBeInTheDocument()
    expect(line()).not.toBeInTheDocument()
  })

  it.each(['env', 'collector', 'curl'])('has no such line on the %s tab', async lang => {
    renderConnect(<ConnectApp />, `/settings/connect?lang=${lang}`)
    await screen.findByLabelText('ingest key')
    expect(line()).not.toBeInTheDocument()
  })
})

describe('Connect your app: once data flows', () => {
  beforeEach(() => api.verifyTelemetry.mockResolvedValue(RUNNING))

  it('folds the steps into one line and never makes a first-app key', async () => {
    renderConnect()
    expect(await screen.findByText('checkout and search are sending data.')).toBeInTheDocument()
    expect(screen.getByText(/from 2 services · spans: 1.2k\/s over the last 5 minutes/)).toBeInTheDocument()
    expect(screen.queryByRole('list', { name: 'Connect your app' })).not.toBeInTheDocument()
    expect(api.createFirstAppKey).not.toHaveBeenCalled()
  })

  it('opens the steps again for another app, with a key made for it', async () => {
    api.createIngestionKey.mockResolvedValue({ key: { ...KEYS[0], id: 'k-new', name: 'payments' }, raw_key: 'at_new_fake_6789' })
    renderConnect()
    fireEvent.click(await screen.findByRole('button', { name: 'Connect another app' }))
    expect(screen.getByText('Create a key for this app')).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Service name'), { target: { value: 'payments' } })
    expect(screen.getByLabelText('Name')).toHaveValue('payments')
    expect(screen.getByText('payments', { selector: 'b' })).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Create key' }))
    expect(await screen.findByText('Key created: payments')).toBeInTheDocument()
    expect(api.createIngestionKey).toHaveBeenCalledWith({ name: 'payments', client_name: '', environment: '' })
    expect(screen.getByLabelText('key for payments')).toHaveTextContent('at_new_fake_6789')
    expect(snippet()).toHaveTextContent('X-AgentTel-API-Key=at_new_fake_6789')
  })
})

describe('Connect your app: the cURL test', () => {
  const LOCAL = { ...FRESH, otlp_endpoint: 'http://localhost:14318', otlp_network: 'agenttel-otlp-14318' }
  const inContainer = () => screen.queryByLabelText('Test from a container snippet')

  it('has a line that runs it from a container, in place of the hint on addresses', async () => {
    api.verifyTelemetry.mockResolvedValue(LOCAL)
    renderConnect(<ConnectApp />, '/settings/connect?lang=curl')
    await screen.findByLabelText('ingest key')
    expect(screen.getByLabelText('Test (cURL) snippet')).toHaveTextContent('curl -i -X POST http://localhost:14318/v1/traces')
    expect(
      screen.queryByText("No curl where your app runs, or testing from a container? Run it in a throwaway one on AgentTel's network:"),
    ).toBeInTheDocument()
    expect(inContainer()).toHaveTextContent(
      'docker run --rm --network agenttel-otlp-14318 curlimages/curl -i -X POST http://agenttel:4318/v1/traces',
    )
    expect(inContainer()).toHaveTextContent(`X-AgentTel-API-Key: ${RAW_FIRST}`)
    expect(screen.queryByText(/Is your app in a container/)).not.toBeInTheDocument()
  })

  it('has none with no network known, nor on another tab', async () => {
    const first = renderConnect(<ConnectApp />, '/settings/connect?lang=curl')
    await screen.findByLabelText('ingest key')
    expect(inContainer()).not.toBeInTheDocument()
    first.unmount()

    api.verifyTelemetry.mockResolvedValue(LOCAL)
    renderConnect(<ConnectApp />, '/settings/connect?lang=node')
    await screen.findByLabelText('ingest key')
    expect(inContainer()).not.toBeInTheDocument()
  })
})

describe('Connect your app: ingest keys', () => {
  it('shows Active, Rotating with until when, and Revoked, without actions on a revoked key', async () => {
    renderConnect()
    const table = await screen.findByRole('table', { name: 'Ingest keys' })
    const row = (name: string) => within(table).getByText(name).closest('tr')!
    expect(within(row('first-app')).getByText('Active')).toBeInTheDocument()
    expect(within(row('first-app')).getByText('Not yet')).toBeInTheDocument()
    expect(within(row('checkout-prod')).getByText('Rotating')).toBeInTheDocument()
    expect(within(row('checkout-prod')).getByText(/old key works until/)).toBeInTheDocument()
    expect(within(row('checkout-prod')).queryByRole('button', { name: 'Rotate checkout-prod' })).not.toBeInTheDocument()
    expect(within(row('old-ci')).getByText('Revoked')).toBeInTheDocument()
    expect(within(row('old-ci')).queryByRole('button')).not.toBeInTheDocument()
    expect(screen.getByText(/2 active/)).toBeInTheDocument()
  })

  it("says under the demo's own key what it is for, and under no other", async () => {
    const quickstart = { ...KEYS[0]!, id: 'k-demo', name: 'quickstart', client_name: 'traffic-generator', environment: 'demo', for_demo: true }
    api.listIngestionKeys.mockResolvedValue([
      quickstart,
      { ...quickstart, id: 'k-demo-old', name: 'quickstart-old', is_active: false, revoked_at: ago(60_000) },
      { ...KEYS[0]!, id: 'k-mine', name: 'quickstart-mine', for_demo: false },
      ...KEYS,
    ])
    renderConnect()
    const table = await screen.findByRole('table', { name: 'Ingest keys' })
    const row = (name: string) => within(table).getByText(name).closest('tr')!
    expect(row('quickstart')).toHaveTextContent('For the demo traffic (docker compose --profile demo). Unused unless the demo runs.')
    expect(row('quickstart-old')).toHaveTextContent('For the demo traffic (docker compose --profile demo).')
    expect(row('quickstart-old')).not.toHaveTextContent('Unused')
    expect(row('quickstart-mine')).not.toHaveTextContent('demo traffic')
    expect(row('first-app')).not.toHaveTextContent('demo traffic')
    // Still a key like the others: active, counted, rotatable and revocable
    expect(within(row('quickstart')).getByText('Active')).toBeInTheDocument()
    expect(within(row('quickstart')).getByRole('button', { name: 'Rotate quickstart' })).toBeInTheDocument()
    expect(within(row('quickstart')).getByRole('button', { name: 'Revoke quickstart' })).toBeInTheDocument()
    expect(screen.getByText(/4 active/)).toBeInTheDocument()
  })

  it('rotates after asking, and shows the new key once in step 1', async () => {
    api.rotateKey.mockResolvedValue({ new_key_id: 'k-2', raw_key: 'at_rotated99', old_key_id: 'k-first', old_key_deprecated: true, grace_period_hours: 24 })
    renderConnect()
    fireEvent.click(await screen.findByRole('button', { name: 'Rotate first-app' }))
    const ask = screen.getByRole('group', { name: 'Rotate first-app' })
    expect(ask).toHaveTextContent('the old one keeps working for 24 h')
    expect(within(ask).getByRole('button', { name: 'Rotate' })).toHaveFocus()
    fireEvent.click(within(ask).getByRole('button', { name: 'Rotate' }))
    expect(await screen.findByText('New key for first-app')).toBeInTheDocument()
    expect(api.rotateKey).toHaveBeenCalledWith('k-first')
    expect(screen.getByLabelText('key for first-app')).toHaveTextContent('at_rotated99')
  })

  it('revokes after asking; Escape or Cancel leaves the key alone', async () => {
    api.revokeIngestionKey.mockResolvedValue({ status: 'ok' })
    renderConnect()
    fireEvent.click(await screen.findByRole('button', { name: 'Revoke first-app' }))
    fireEvent.keyDown(screen.getByRole('group', { name: 'Revoke first-app' }), { key: 'Escape' })
    expect(screen.queryByRole('group', { name: 'Revoke first-app' })).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Revoke first-app' }))
    const ask = screen.getByRole('group', { name: 'Revoke first-app' })
    expect(ask).toHaveTextContent("This can't be undone")
    fireEvent.click(within(ask).getByRole('button', { name: 'Revoke' }))
    await waitFor(() => expect(api.revokeIngestionKey).toHaveBeenCalledWith('k-first'))
  })

  it('says so when the keys cannot be loaded', async () => {
    api.listIngestionKeys.mockRejectedValue(new Error('500'))
    renderConnect()
    expect(await screen.findByText("Couldn't load the keys.")).toBeInTheDocument()
  })
})

describe('Connect your app: who can see keys', () => {
  it('with auth off, says no key is needed and leaves the key out of the snippet', async () => {
    auth.value = { authEnabled: false, user: null, readOnlyDemo: false, quickstartUrl: null }
    renderConnect()
    expect(await screen.findByText('No key needed')).toBeInTheDocument()
    expect(screen.getByText(/Turn auth on before you let other machines send to it/)).toBeInTheDocument()
    expect(snippet()).not.toHaveTextContent('X-AgentTel-API-Key')
    expect(screen.getByText('Not used while auth is off')).toBeInTheDocument()
    expect(api.createFirstAppKey).not.toHaveBeenCalled()
  })

  it('never shows a viewer a key, and Create key explains instead of acting', async () => {
    auth.value = { authEnabled: true, user: { role: 'viewer' }, readOnlyDemo: false, quickstartUrl: null }
    renderConnect()
    expect(await screen.findByText(/Keys are shown only to admins/)).toBeInTheDocument()
    expect(snippet()).toHaveTextContent('X-AgentTel-API-Key=YOUR_INGEST_KEY')
    fireEvent.click(screen.getByRole('button', { name: 'Create key' }))
    expect(await screen.findByText(/Only an admin can change this/)).toBeInTheDocument()
    fireEvent.click(await screen.findByRole('button', { name: 'Revoke first-app' }))
    expect(screen.queryByRole('group', { name: 'Revoke first-app' })).not.toBeInTheDocument()
    expect(api.createFirstAppKey).not.toHaveBeenCalled()
    expect(api.createIngestionKey).not.toHaveBeenCalled()
  })

  it('never shows a key in the live demo', async () => {
    auth.value = { authEnabled: true, user: { role: 'viewer' }, readOnlyDemo: true, quickstartUrl: 'https://example.com/quick-start' }
    renderConnect()
    expect(await screen.findByText(/Keys aren't shown in the live demo/)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Run AgentTel yourself in a few minutes →' })).toHaveAttribute('href', 'https://example.com/quick-start')
    expect(snippet()).toHaveTextContent('YOUR_INGEST_KEY')
    expect(api.createFirstAppKey).not.toHaveBeenCalled()
  })
})
