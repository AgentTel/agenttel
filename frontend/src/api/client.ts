/**
 * API client — thin fetch wrapper with standard envelope handling.
 * Includes retry with exponential backoff and request timeout.
 */

import { currentPage, keepPlace } from '../auth/signedOut'

const BASE_URL = '/api'

interface ApiResponse<T> {
  data: T
  error: string | null
  meta?: Record<string, unknown>
}

/** Waits for the server to finish, and never sends twice: each try reaches a provider or a person. */
export interface LongRequest extends RequestInit {
  /** How long to wait. The default is 15 s, for an ordinary read or write. */
  timeoutMs?: number
  /** How many times to try again after a 5xx or a network failure. A GET tries twice more, a write not at all. */
  retries?: number
  /** Whether a 401 goes to sign in (the default), or is only thrown, for a caller that decides: the live socket's ticket. */
  signInOn401?: boolean
}

const LONG_REQUEST = { retries: 0 }
/** Saving or testing an LLM waits on the provider's own answer. */
const LLM_WAIT_MS = 180_000
/** One channel test: an email try is held to 175 s, whatever the server sends. */
const CHANNEL_TEST_WAIT_MS = 200_000
/** Adding or removing a correction measures the SLO's budget before it answers. */
const CORRECTION_WAIT_MS = 60_000
/** A digest sends inside the call: nginx waits 660 s on this route, and so do we. */
const DIGEST_WAIT_MS = 660_000

/**
 * Only a read is tried again by default: a write that ran and then got a 502 would run
 * twice, or read as a failure when the second try is refused.
 */
function defaultRetries(options: LongRequest): number {
  return (options.method ?? 'GET').toUpperCase() === 'GET' ? 2 : 0
}

/** For a request that gave up, or a proxy that did and answered with no sentence of its own. */
const NO_ANSWER = 'The server didn’t answer in time. It may still be working on this.'

async function fetchWithRetry(url: string, options: LongRequest = {}, retries = options.retries ?? defaultRetries(options)): Promise<Response> {
  const { timeoutMs = 15000, retries: _retries, signInOn401: _signInOn401, ...init } = options
  const controller = new AbortController()
  const timeout = setTimeout(() => controller.abort(), timeoutMs)

  try {
    const response = await fetch(url, { ...init, signal: controller.signal })
    clearTimeout(timeout)

    if (response.status >= 500 && retries > 0) {
      await new Promise(r => setTimeout(r, 1000 * (3 - retries))) // backoff: 1s, 2s
      return fetchWithRetry(url, options, retries - 1)
    }

    return response
  } catch (error) {
    clearTimeout(timeout)
    if ((error as { name?: string })?.name === 'AbortError') {
      throw new Error(NO_ANSWER)
    }
    if (retries > 0 && error instanceof Error) {
      await new Promise(r => setTimeout(r, 1000 * (3 - retries)))
      return fetchWithRetry(url, options, retries - 1)
    }
    throw error
  }
}

/**
 * The login is over (a 401, or the live socket's 4001): drop the token and go to sign in. The page it was on is kept
 * to go back to, and if the token's exp has passed, the sign-in page says the sign-in ran out.
 *
 * `failedWith` is the token the refused request sent. If another is held by now (a password change's new one, or
 * another tab's sign-in), that request's 401 says nothing about it, and nothing happens.
 */
export function sendToSignIn(failedWith?: string | null): void {
  const held = localStorage.getItem('agenttel_token')
  if (failedWith !== undefined && held && held !== failedWith) return
  keepPlace(held, currentPage())
  localStorage.removeItem('agenttel_token')
  if (window.location.pathname !== '/login' && window.location.pathname !== '/signup') {
    window.location.href = '/login'
  }
}

/** The headers a request sends, signed in with `token`: the one held now unless the caller read it already. */
function getAuthHeaders(token: string | null = localStorage.getItem('agenttel_token')): Record<string, string> {
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (token) {
    headers['Authorization'] = `Bearer ${token}`
  }
  return headers
}

/** A write the server refused because of who's asking: the live demo, or a role that can't. */
export class AccessError extends Error {
  constructor(
    readonly code: 'read_only_demo' | 'forbidden_role',
    message: string,
  ) {
    super(message)
    this.name = 'AccessError'
  }
}

/**
 * A value the server refused, naming the field it belongs to (422 with an error code:
 * masked_secret, destination_changed, destination_not_allowed, invalid_headers, invalid_base_url…), so a form can show the
 * message on that input. `field` is a dotted path such as "headers.Authorization".
 */
export class FieldError extends Error {
  constructor(
    readonly code: string,
    readonly field: string | null,
    message: string,
  ) {
    super(message)
    this.name = 'FieldError'
  }
}

/** Any other failed response, with its status: a 504 from the proxy isn't a refusal. */
export class ResponseError extends Error {
  constructor(
    readonly status: number,
    message: string,
    /** The response's own fields, beside its sentence: a removed SLO's 404 says who and when. */
    readonly body?: Record<string, unknown>,
  ) {
    super(message)
    this.name = 'ResponseError'
  }
}

/** The server answered and said no: asking again gets the same answer. */
export function isRefusal(error: unknown): boolean {
  if (error instanceof AccessError || error instanceof FieldError) return true
  return error instanceof ResponseError && error.status >= 400 && error.status < 500
}

/**
 * The error for a failed response: an AccessError for a refused write, a FieldError
 * for a refused value, else the server's sentence.
 */
async function responseError(response: Response): Promise<Error> {
  const body = await response.json().catch(() => ({}))
  const code = body?.error?.code
  if (response.status === 403 && (code === 'read_only_demo' || code === 'forbidden_role')) {
    return new AccessError(code, body.error.message || body.detail || 'Not allowed')
  }
  if (response.status === 422 && typeof code === 'string') {
    const field = typeof body.error.field === 'string' ? body.error.field : null
    return new FieldError(code, field, body.error.message || body.detail || 'That value isn’t valid')
  }
  const gaveUp = response.status === 502 || response.status === 504
  return new ResponseError(response.status, sentenceFrom(body) || (gaveUp ? NO_ANSWER : `API error: ${response.status}`), body)
}

/** The server's words: `detail`, a validation error's first message, `error.message`, or `error` itself. */
function sentenceFrom(body: { detail?: unknown; error?: string | { message?: unknown } }): string | undefined {
  if (typeof body?.detail === 'string' && body.detail) return body.detail
  const first = Array.isArray(body?.detail) ? (body.detail[0] as { msg?: unknown } | undefined)?.msg : undefined
  if (typeof first === 'string') return first
  if (typeof body?.error === 'string' && body.error) return body.error
  return typeof body?.error === 'object' && typeof body.error?.message === 'string' ? body.error.message : undefined
}

export async function request<T>(path: string, options?: LongRequest): Promise<T> {
  return (await requestEnvelope<T, unknown>(path, options)).data
}

/**
 * `request<T>` with the envelope's `meta` beside the data, for a route whose meta says more about it: whether
 * a list has more than it returned. Failures are thrown as `request` throws them.
 */
export async function requestEnvelope<T, M>(path: string, options?: LongRequest): Promise<{ data: T; meta: M | undefined }> {
  const token = localStorage.getItem('agenttel_token')
  const response = await fetchWithRetry(`${BASE_URL}${path}`, {
    headers: getAuthHeaders(token),
    ...options,
  })

  if (!response.ok) {
    if (response.status === 401 && options?.signInOn401 !== false) {
      sendToSignIn(token)
    }
    throw await responseError(response)
  }

  const envelope = (await response.json()) as ApiResponse<T>
  if (envelope.error) {
    throw new Error(envelope.error)
  }
  return { data: envelope.data, meta: envelope.meta as M | undefined }
}

/** For the few routes that answer with the object itself, not in the envelope. */
async function requestPlain<T>(path: string): Promise<T> {
  const token = localStorage.getItem('agenttel_token')
  const response = await fetchWithRetry(`${BASE_URL}${path}`, { headers: getAuthHeaders(token) })
  if (!response.ok) {
    if (response.status === 401) {
      sendToSignIn(token)
    }
    throw await responseError(response)
  }
  return (await response.json()) as T
}

/**
 * Like `request<T>` but also returns the envelope's `meta` block.
 * Used by paginated list endpoints where the frontend needs `total`/`has_more`
 * to drive Next/Prev controls.
 */
async function requestPaginated<T>(
  path: string,
  options?: RequestInit,
): Promise<{ data: T; meta: SloListPaginationMeta; summary?: SloListSummary }> {
  const token = localStorage.getItem('agenttel_token')
  const response = await fetchWithRetry(`${BASE_URL}${path}`, {
    headers: getAuthHeaders(token),
    ...options,
  })
  if (!response.ok) {
    if (response.status === 401) {
      sendToSignIn(token)
    }
    throw await responseError(response)
  }
  const envelope = (await response.json()) as ApiResponse<T> & {
    meta?: SloListPaginationMeta
    summary?: SloListSummary
  }
  if (envelope.error) throw new Error(envelope.error)
  // Fall back to the X-Total-Count header if the envelope omits meta (defensive).
  const headerTotal = Number(response.headers.get('X-Total-Count'))
  const meta: SloListPaginationMeta = envelope.meta ?? {
    total: Number.isFinite(headerTotal) ? headerTotal : 0,
    limit: 0,
    offset: 0,
    has_more: false,
  }
  return { data: envelope.data, meta, summary: envelope.summary }
}

/**
 * Like `request<T>` but also returns the envelope's `meta` block, typed: for endpoints whose
 * meta carries more than pagination (GET /api/audit/summary). Failures are `requestEnvelope`'s.
 */
async function requestWithMeta<T, M>(path: string, options?: LongRequest): Promise<{ data: T; meta: M }> {
  const { data, meta } = await requestEnvelope<T, M>(path, options)
  return { data, meta: meta as M }
}

/** The query string for GET /api/audit. */
function auditQuery(params?: AuditListParams): string {
  if (!params) return ''
  const sp = new URLSearchParams()
  if (params.agent) sp.set('agent', params.agent)
  if (params.action) sp.set('action', params.action)
  if (params.outcome) sp.set('outcome', params.outcome)
  if (params.service) sp.set('service', params.service)
  if (params.slo) sp.set('slo', params.slo)
  if (params.operation_alerts === false) sp.set('operation_alerts', 'false')
  if (params.actor) sp.set('actor', params.actor)
  if (params.include_routine) sp.set('include_routine', 'true')
  if (params.from) sp.set('from', params.from)
  if (params.to) sp.set('to', params.to)
  if (params.order) sp.set('order', params.order)
  if (params.limit !== undefined) sp.set('limit', String(params.limit))
  if (params.cursor) sp.set('cursor', params.cursor)
  const qs = sp.toString()
  return qs ? `?${qs}` : ''
}

/** ?from=…&to=… for an endpoint that takes the shared range. */
function rangeQuery(range?: TimeRangeParams): string {
  const sp = new URLSearchParams()
  if (range?.from) sp.set('from', range.from)
  if (range?.to) sp.set('to', range.to)
  const qs = sp.toString()
  return qs ? `?${qs}` : ''
}

export const api = {
  // Agents
  listAgents: () => request<AgentInfo[]>('/agents'),
  getAgent: (id: string) => request<AgentInfo>(`/agents/${id}`),
  startAgent: (id: string) => request<unknown>(`/agents/${id}/start`, { method: 'POST' }),
  stopAgent: (id: string) => request<unknown>(`/agents/${id}/stop`, { method: 'POST' }),
  patchAgentConfig: (id: string, config: Partial<{ policy: string; loop_interval_seconds: number; enabled: boolean; params: Record<string, string | number | boolean> }>) =>
    request<unknown>(`/agents/${id}/config`, { method: 'PATCH', body: JSON.stringify(config) }),
  getAgentInsights: (agentId: string) => request<SloAgentInsights>(`/agents/${agentId}/insights`),
  getErrorBudgetAgentInsights: (agentId: string) =>
    request<ErrorBudgetAgentInsights>(`/agents/${agentId}/insights`),
  getAgentEvents: () => request<AgentEventFlow>('/agents/events'),

  // Services: the summary covers the range (default the last hour)
  listServices: (range?: TimeRangeParams) => request<ServiceInfo[]>(`/services${rangeQuery(range)}`),
  getService: (name: string, range?: TimeRangeParams) =>
    request<ServiceDetail>(`/services/${encodeURIComponent(name)}${rangeQuery(range)}`),
  getServiceStatusHistory: (name: string, range: SummaryRange & { slices?: number } = {}) => {
    const sp = new URLSearchParams()
    for (const [key, value] of Object.entries(range)) if (value !== undefined) sp.set(key, String(value))
    const qs = sp.toString()
    return request<ServiceStatusHistory>(`/services/${encodeURIComponent(name)}/status-history${qs ? `?${qs}` : ''}`)
  },

  /**
   * Fetch service-level timeseries metrics (P50, P99, error_rate) across all
   * operations. Returns three parallel timeseries arrays. Falls back to empty
   * arrays when the backend doesn't yet expose aggregated service metrics.
   */
  getServiceMetrics: async (
    serviceName: string,
    params: { start: string; end: string; resolution?: string },
  ): Promise<ServiceMetricsBundle> => {
    try {
      const qs = `&start=${params.start}&end=${params.end}${params.resolution ? `&resolution=${params.resolution}` : ''}`
      const base = `/metrics/${encodeURIComponent(serviceName)}/timeseries`
      const [p50Raw, p99Raw, errRaw] = await Promise.all([
        request<Record<string, unknown>[]>(`${base}?metric=latency_p50_ms${qs}`),
        request<Record<string, unknown>[]>(`${base}?metric=latency_p99_ms${qs}`),
        request<Record<string, unknown>[]>(`${base}?metric=error_rate${qs}`),
      ])
      // Normalize: raw points have {timestamp, value}, rollups have {bucket_start, avg}
      const normalize = (raw: Record<string, unknown>[]): TimeseriesPoint[] =>
        raw.map((r) => ({
          timestamp: (r.timestamp ?? r.bucket_start) as string,
          value: (r.value ?? r.avg) as number,
        }))
      return { p50: normalize(p50Raw), p99: normalize(p99Raw), error_rate: normalize(errRaw) }
    } catch {
      return { p50: [], p99: [], error_rate: [] }
    }
  },

  // SLOs

  /**
   * Fetch ALL SLOs for the current tenant. Auto-paginates internally to
   * preserve the historical behavior of returning every SLO in one array —
   * the previous implementation passed no query string and silently truncated
   * to the backend default of 50, which was a latent bug for callers like
   * CommandPalette, Services, and AgentHome that expect a complete list.
   */
  listSlos: async (): Promise<SloInfo[]> => {
    const PAGE_SIZE = 200 // backend max per PaginationParams
    const out: SloInfo[] = []
    let offset = 0
    for (let safety = 0; safety < 50; safety++) {
      const page = await api.listSlosPaginated({ limit: PAGE_SIZE, offset })
      out.push(...page.data)
      if (!page.meta.has_more) return out
      offset += PAGE_SIZE
    }
    // Safety cap reached — return what we have and let the caller decide.
    // 50 * 200 = 10,000 SLOs — well past any realistic tenant.
    return out
  },

  /**
   * Paginated SLO list. Returns SLOs with budget data joined in a single
   * SQL query (no N+1) and `meta` with `total` / `has_more` for UI controls.
   * Default sort on the server is `burn_rate DESC NULLS LAST` so degraded
   * SLOs surface on page 1.
   */
  listSlosPaginated: async (params?: SloListParams): Promise<SloListPaginated> => {
    const qs = new URLSearchParams()
    if (params?.service_name) qs.set('service_name', params.service_name)
    if (params?.slo_type) qs.set('slo_type', params.slo_type)
    if (params?.search) qs.set('search', params.search)
    if (params?.limit !== undefined) qs.set('limit', String(params.limit))
    if (params?.offset !== undefined) qs.set('offset', String(params.offset))
    if (params?.sort_by) qs.set('sort_by', params.sort_by)
    if (params?.sort_order) qs.set('sort_order', params.sort_order)
    const query = qs.toString()
    return requestPaginated<SloInfo[]>(`/slos${query ? `?${query}` : ''}`)
  },
  // id is assigned server-side (ULID). Any client-supplied id is ignored.
  createSlo: (body: { name: string; service_name: string; operation_name: string; slo_type: string; target: number; objective?: number; window_days: number }) =>
    request<SloInfo>('/slos', { method: 'POST', body: JSON.stringify(body) }),
  /** What an unsaved definition would measure now: saves nothing, and viewers may call it. 422 out of range, 404 unknown `slo_id`, 503 the store can't answer. */
  previewSlo: (body: SloPreviewBody) => request<SloPreview>('/slos/preview', { method: 'POST', body: JSON.stringify(body) }),
  getSlobudget: (id: string) => request<SloBudgetInfo>(`/slos/${id}/budget`),
  /** Removes an SLO: it stops being measured and leaves every list; its history stays. Operator or admin. 404 for an unknown or already removed one. */
  removeSlo: (id: string) => request<{ id: string; removed_at: string; removed_by: string }>(`/slos/${id}`, { method: 'DELETE' }),
  listProposals: () => request<SloProposalInfo[]>('/slos/proposals'),
  /**
   * Proposals with one status, or every status with 'all' (Decisions → History); up to `limit`
   * (1–200, default 50). `sortBy: 'decided_at'` puts the latest decisions first, undecided last.
   */
  listProposalsByStatus: (status: SloProposalStatus | 'all', limit?: number, sortBy?: 'decided_at') =>
    request<SloProposalInfo[]>(
      `/slos/proposals?status=${status}${limit ? `&limit=${limit}` : ''}${sortBy ? `&sort_by=${sortBy}` : ''}`,
    ),
  /**
   * Accept a pending proposal; returns the SLO it created. With `changes` (`target`, a fraction for
   * availability or milliseconds for latency, and latency's `objective`, a fraction), they are set
   * first as `updateProposal` sets them, all in one request: saved with the accept or not at all.
   * `init` carries `{ keepalive: true }` for a decision sent as the page closes.
   */
  acceptProposal: (proposalId: string, changes?: { target?: number; objective?: number }, init?: RequestInit) =>
    request<SloInfo>(`/slos/proposals/${proposalId}/accept`, {
      method: 'POST',
      ...(changes === undefined ? {} : { body: JSON.stringify(changes) }),
      ...init,
    }),
  acceptAllProposals: () =>
    request<{ created: number; skipped_duplicates: number; skipped_invalid: number }>('/slos/proposals/accept-all', { method: 'POST' }),
  rejectProposal: (proposalId: string, reason?: string) =>
    request<{ status: string; proposal_id: string }>(`/slos/proposals/${proposalId}/reject`, {
      method: 'POST',
      body: JSON.stringify({ reason: reason || '' }),
    }),
  /** "Not now": back as pending (re-checked) after `days` days, 1 to 90 (default 7). */
  snoozeProposal: (proposalId: string, days = 7, init?: RequestInit) =>
    request<SloProposalInfo>(`/slos/proposals/${proposalId}/snooze`, {
      method: 'POST',
      body: JSON.stringify({ days }),
      ...init,
    }),
  /** "Don't propose this again": status 'rejected'; the agent never proposes that SLO again. */
  dismissProposal: (proposalId: string, init?: RequestInit) =>
    request<SloProposalInfo>(`/slos/proposals/${proposalId}/dismiss`, { method: 'POST', ...init }),
  /** "Bring back" from History: a snoozed or dismissed proposal is pending again (operator or admin; 409 otherwise). */
  restoreProposal: (proposalId: string) =>
    request<SloProposalInfo>(`/slos/proposals/${proposalId}/restore`, { method: 'POST' }),
  updateProposal: (proposalId: string, proposed_target: number, init?: RequestInit, objective?: number) =>
    request<SloProposalInfo>(`/slos/proposals/${proposalId}`, {
      method: 'PATCH',
      body: JSON.stringify(objective === undefined ? { proposed_target } : { proposed_target, objective }),
      ...init,
    }),
  /** Queue an SLO agent analysis of one service; proposals follow if it qualifies. */
  analyzeServiceForSlos: (serviceName: string) =>
    request<unknown>(`/agents/slo-agent/analyze-service`, {
      method: 'POST',
      body: JSON.stringify({ service_name: serviceName }),
    }),

  // Approvals
  listApprovals: () => request<ApprovalInfo[]>('/approvals'),
  /** Approved, rejected and expired requests, newest first (Decisions → History). */
  listDecidedApprovals: () => request<ApprovalInfo[]>('/approvals?pending_only=false&limit=200'),
  resolveApproval: (id: string, approved: boolean, comment?: string, init?: RequestInit) =>
    request<ApprovalInfo>(`/approvals/${id}`, {
      method: 'POST',
      body: JSON.stringify({ approved, comment: comment || '' }),
      ...init,
    }),

  // Audit
  /** The audit log, newest first unless `order` says oldest. A bare agent id is the older call (`/audit?agent=…`). */
  listAudit: (params?: string | AuditListParams) =>
    request<AuditEntryInfo[]>(`/audit${auditQuery(typeof params === 'string' ? { agent: params } : params)}`),
  /** One page of the audit log; pass `meta.next_cursor` back as `cursor` (null on the last page). */
  listAuditPage: async (params?: AuditListParams): Promise<AuditPage> => {
    const { data, meta } = await requestPaginated<AuditEntryInfo[]>(`/audit${auditQuery(params)}`)
    return { data, meta: { ...meta, next_cursor: (meta as Partial<AuditPageMeta>).next_cursor ?? null } }
  },
  /** What the agents and people did in a range, counted (the last 7 days by default). */
  getAuditSummary: ({ include_routine, ...range }: TimeRangeParams & { include_routine?: boolean } = {}): Promise<AuditSummary> => {
    const qs = rangeQuery(range)
    const routine = include_routine ? `${qs ? '&' : '?'}include_routine=true` : ''
    return requestWithMeta<AuditSummaryGroup[], AuditSummaryMeta>(`/audit/summary${qs}${routine}`)
  },

  // Notifications
  /** The latest records first, filtered on the server. */
  listNotifications: (params?: { channel_type?: string; status?: string; limit?: number }) => {
    const sp = new URLSearchParams()
    if (params?.channel_type) sp.set('channel_type', params.channel_type)
    if (params?.status) sp.set('status', params.status)
    if (params?.limit) sp.set('limit', String(params.limit))
    const qs = sp.toString()
    return request<NotificationRecord[]>(`/notifications${qs ? `?${qs}` : ''}`)
  },
  /** How many records have this status: all of them, not one page's. */
  countNotifications: async (status: string) =>
    (await requestPaginated<NotificationRecord[]>(`/notifications?status=${encodeURIComponent(status)}&limit=1`)).meta.total,

  // Notification Channels
  /** Who is signed in. With sign-in off, the server's default admin. */
  getMe: () => requestPlain<AuthMe>('/auth/me'),
  /**
   * A one-time ticket to open the live socket with, good for `expires_in` seconds: no login goes in its URL.
   * A 401 is thrown and not taken to sign in: useWebSocket handles it as the socket's 4001.
   */
  wsTicket: () =>
    request<{ ticket: string; expires_in: number }>('/auth/ws-ticket', { method: 'POST', signInOn401: false }),
  listChannels: () => request<NotificationChannel[]>('/notifications/channels'),
  /** email_available: the server's own mail can be used here. False doesn't stop a channel with its own smtp_host. */
  getNotificationCapabilities: () => request<{ email_available: boolean }>('/notifications/capabilities'),
  /** `config` values are JSON: text, numbers, flags, lists, and a headers map of names to values. */
  createChannel: (body: { channel_type: string; enabled: boolean; config: Record<string, unknown> }) =>
    request<NotificationChannel>('/notifications/channels', { method: 'POST', body: JSON.stringify(body) }),
  getChannel: (id: string) => request<NotificationChannel>(`/notifications/channels/${id}`),
  /**
   * `config` is a JSON Merge Patch of the top-level keys: null removes a key, a key left out keeps
   * its stored value, a key sent replaces it whole. A secret sent back as config_display shows it,
   * at the same place, keeps its stored value; a new URL needs the secrets typed again. Values are
   * JSON (null to remove a key, a headers map of names to values, ...).
   */
  updateChannel: (id: string, body: { enabled?: boolean; config?: Record<string, unknown> }) =>
    request<NotificationChannel>(`/notifications/channels/${id}`, { method: 'PATCH', body: JSON.stringify(body) }),
  deleteChannel: (id: string) =>
    request<{ deleted: string }>(`/notifications/channels/${id}`, { method: 'DELETE' }),

  // Metrics
  getTimeseries: (service: string, operation: string, metric: string, start: string, end: string, resolution?: string) =>
    request<TimeseriesPoint[]>(`/metrics/${encodeURIComponent(service)}/timeseries?metric=${metric}&operation=${encodeURIComponent(operation)}&start=${start}&end=${end}${resolution ? `&resolution=${resolution}` : ''}`),
  /** The same read, with the plan its points were read with (`meta`): for a chart, its as_of, the now it planned against. */
  getChartTimeseries: async (service: string, operation: string, metric: string, start: string, end: string, resolution?: string) => {
    const { data, meta } = await requestEnvelope<TimeseriesPoint[], TimeseriesMeta>(
      `/metrics/${encodeURIComponent(service)}/timeseries?metric=${metric}&operation=${encodeURIComponent(operation)}&start=${start}&end=${end}${resolution ? `&resolution=${resolution}` : ''}`,
    )
    return { points: data, meta: meta ?? null }
  },

  // Health
  getHealthScores: () => request<HealthScore[]>('/health/scores'),

  // Settings
  getLLMConfig: () => request<LLMConfig>('/settings/llm'),
  updateLLMConfig: (config: LLMConfigUpdate) =>
    request<LLMConfig>('/settings/llm', { method: 'PUT', body: JSON.stringify(config), ...LONG_REQUEST, timeoutMs: LLM_WAIT_MS }),

  // Team (admins) and your own password
  listTeam: () => request<TeamUser[]>('/team/users'),
  addTeammate: (body: { username: string; email: string; role: TeamRole }) =>
    request<{ user: TeamUser; password: string }>('/team/users', { method: 'POST', body: JSON.stringify(body) }),
  deactivateTeammate: (userId: string) =>
    request<{ deactivated: boolean }>(`/team/users/${userId}/deactivate`, { method: 'POST' }),
  changePassword: (currentPassword: string, newPassword: string) =>
    // The sign-in this came from ended with the old password: access_token is the one to keep (none with sign-in off)
    request<{ changed: boolean; access_token?: string; expires_in?: number }>('/auth/password', {
      method: 'POST',
      body: JSON.stringify({ current_password: currentPassword, new_password: newPassword }),
    }),

  // Benchmarks
  getBenchmarks: () => request<BenchmarkData>('/benchmarks'),

  // Reports
  generateSloReport: (agentId: string, service?: string) =>
    request<SloComplianceReport>(
      `/agents/${agentId}/generate-report${service ? `?service=${encodeURIComponent(service)}` : ''}`,
      { method: 'POST' },
    ),

  // Data Sources / Ingestion
  listIngestionKeys: () => request<IngestionKey[]>('/data-sources'),
  createIngestionKey: (params: { name: string; client_name: string; environment: string }) =>
    request<IngestionKeyCreated>('/data-sources/keys', { method: 'POST', body: JSON.stringify(params) }),
  revokeIngestionKey: (keyId: string) =>
    request<{ status: string }>(`/data-sources/keys/${keyId}`, { method: 'DELETE' }),
  getIngestionStats: () => request<IngestionStats>('/ingest/stats'),

  // Traces
  listTraces: (params?: { service_name?: string; from?: string; to?: string; limit?: number }) => {
    const sp = new URLSearchParams()
    if (params?.service_name) sp.set('service_name', params.service_name)
    if (params?.from) sp.set('from', params.from)
    if (params?.to) sp.set('to', params.to)
    if (params?.limit) sp.set('limit', String(params.limit))
    const qs = sp.toString()
    return request<TraceSummary[]>(`/traces${qs ? `?${qs}` : ''}`)
  },
  getTrace: (traceId: string) => request<TraceDetail>(`/traces/${encodeURIComponent(traceId)}`),
  /** Root and child spans at or over the threshold, slowest first, from recent traces. */
  listSlowTraces: (minDurationMs?: number, params?: SpanListParams) => {
    const sp = new URLSearchParams()
    if (minDurationMs !== undefined) sp.set('min_duration_ms', String(minDurationMs))
    if (params?.service_name) sp.set('service_name', params.service_name)
    if (params?.operation) sp.set('operation', params.operation)
    if (params?.entry) sp.set('entry', params.entry)
    if (params?.from) sp.set('from', params.from)
    if (params?.to) sp.set('to', params.to)
    if (params?.limit) sp.set('limit', String(params.limit))
    const qs = sp.toString()
    return request<SpanInfo[]>(`/traces/slow${qs ? `?${qs}` : ''}`)
  },
  /** Error spans, newest first. */
  listErrorTraces: (params?: SpanListParams) => {
    const sp = new URLSearchParams()
    if (params?.service_name) sp.set('service_name', params.service_name)
    if (params?.operation) sp.set('operation', params.operation)
    if (params?.entry) sp.set('entry', params.entry)
    if (params?.from) sp.set('from', params.from)
    if (params?.to) sp.set('to', params.to)
    if (params?.limit) sp.set('limit', String(params.limit))
    const qs = sp.toString()
    return request<SpanInfo[]>(`/traces/errors${qs ? `?${qs}` : ''}`)
  },

  // LLM Usage
  listLlmUsage: (params?: { agent_id?: string; model?: string; limit?: number }) => {
    const sp = new URLSearchParams()
    if (params?.agent_id) sp.set('agent_id', params.agent_id)
    if (params?.model) sp.set('model', params.model)
    if (params?.limit) sp.set('limit', String(params.limit))
    const qs = sp.toString()
    return request<LlmUsageInfo[]>(`/llm/usage${qs ? `?${qs}` : ''}`)
  },
  getLlmUsageSummary: () => request<LlmUsageSummaryInfo>('/llm/usage/summary'),
  getLlmUsageByAgent: () => request<LlmCostByAgent[]>('/llm/usage/by-agent'),
  getLlmUsageByModel: () => request<LlmCostByModel[]>('/llm/usage/by-model'),
  getLlmUsageDaily: () => request<LlmDailyCost[]>('/llm/usage/daily'),

  // Onboarding
  verifyTelemetry: () => request<TelemetryVerification>('/onboarding/verify-telemetry'),
  /** Admins only. Throws on 404 (no first-app key yet): createFirstAppKey() is safe to call instead. */
  getFirstAppKey: () => request<FirstAppKey>('/onboarding/first-app-key'),
  /** Admins only. Makes the "first-app" key once; afterwards returns it with created: false. */
  createFirstAppKey: () => request<FirstAppKeyCreated>('/onboarding/first-app-key', { method: 'POST' }),

  // Diagnostics
  getIngestionDiagnostics: (hours?: number) =>
    request<IngestionDiagnostics>(`/diagnostics/ingestion${hours ? `?hours=${hours}` : ''}`),

  // Topology
  getTopology: (range?: TimeRangeParams) => request<TopologyData>(`/topology${rangeQuery(range)}`),

  // ─── v2: Feed & Report (Layer 1) ───
  getFeedData: () => request<FeedAggregated>('/feed'),
  /** The Report over a range, built from SLOs (the last 7 days by default). */
  getReport: (range?: TimeRangeParams) => request<ReportResponse>(`/report${rangeQuery(range)}`),
  getBusinessValue: () => request<BusinessValueSettings>('/settings/business-value'),
  setBusinessValue: (config: BusinessValueSettings) =>
    request<BusinessValueSettings>('/settings/business-value', { method: 'POST', body: JSON.stringify(config) }),
  getServiceReadiness: (name: string) =>
    request<ServiceReadiness>(`/services/${encodeURIComponent(name)}/readiness`),
  sendDigest: (recipients: string[]) =>
    request<DigestSendResult>('/digest/send', { method: 'POST', body: JSON.stringify({ recipients }), ...LONG_REQUEST, timeoutMs: DIGEST_WAIT_MS }),
  previewDigest: () => request<DigestPreview>('/digest/preview'),

  // ─── Deploys: posted by pipelines or noticed at ingest ───
  listDeployments: (params?: ListDeploymentsParams) => {
    const sp = new URLSearchParams()
    if (params?.service) sp.set('service', params.service)
    if (params?.from) sp.set('from', params.from)
    if (params?.to) sp.set('to', params.to)
    if (params?.limit) sp.set('limit', String(params.limit))
    const qs = sp.toString()
    return request<Deployment[]>(`/deployments${qs ? `?${qs}` : ''}`)
  },

  // ─── v2: Agent Insights Aggregated (Layer 2) ───
  getAggregatedInsights: (serviceName?: string) => {
    const qs = serviceName ? `?service=${encodeURIComponent(serviceName)}` : ''
    return request<AggregatedInsight[]>(`/agents/insights${qs}`)
  },

  // ─── v2: Notifications Inbox (Layer 2) ───
  getNotificationInbox: () => request<NotificationInboxItem[]>('/notifications/inbox'),
  markNotificationRead: (id: string) =>
    request<{ status: string }>(`/notifications/${id}/read`, { method: 'POST' }),
  markAllNotificationsRead: () =>
    request<{ status: string }>('/notifications/mark-all-read', { method: 'POST' }),
  testNotificationChannel: (channelId: string) =>
    request<ChannelTestResult>(`/notifications/channels/${channelId}/test`, { method: 'POST', ...LONG_REQUEST, timeoutMs: CHANNEL_TEST_WAIT_MS }),

  // ─── v2: Settings (Layer 2) ───
  /** GET /api/health/detail. Diagnostics, served without the {data, error} envelope. */
  getHealthDetail: async (): Promise<HealthDetail> => {
    const response = await fetchWithRetry(`${BASE_URL}/health/detail`, { headers: getAuthHeaders() })
    if (!response.ok) throw new Error(`API error: ${response.status}`)
    return (await response.json()) as HealthDetail
  },
  testLlmConnection: () => request<LlmTestResult>('/settings/llm/test', { method: 'POST', ...LONG_REQUEST, timeoutMs: LLM_WAIT_MS }),
  getPreferences: () => request<UserPreferences>('/settings/preferences'),
  updatePreferences: (prefs: Partial<UserPreferences>) =>
    request<UserPreferences>('/settings/preferences', { method: 'PATCH', body: JSON.stringify(prefs) }),

  // ─── v2: LLM Usage Extended (Layer 2) ───
  getLlmBudget: () => request<LlmBudget>('/llm-usage/budget'),
  setLlmBudget: (budget: LlmBudget) =>
    request<LlmBudget>('/llm-usage/budget', { method: 'POST', body: JSON.stringify(budget) }),
  getLlmUsageByService: () => request<LlmServiceCost[]>('/llm-usage/by-service'),
  getLlmRecommendations: () => request<LlmRecommendation[]>('/llm-usage/recommendations'),

  // ─── v2: Span Detail (Layer 2) ───
  getSpanDetail: (traceId: string, spanId: string) =>
    request<SpanDetail>(`/traces/${encodeURIComponent(traceId)}/spans/${encodeURIComponent(spanId)}`),

  // ─── v2: Data Source Extended (Layer 2) ───
  rotateKey: (keyId: string) =>
    request<IngestionKeyRotated>(`/data-sources/${keyId}/rotate`, { method: 'POST' }),

  // ─── SLO Agent APIs ───
  getSloStatusHistory: (sloId: string, period = '30d') =>
    request<StatusHistoryResponse>(`/slos/${sloId}/status-history?period=${period}`),
  /** The status history over a range rather than a period. */
  getSloStatusHistoryInRange: (sloId: string, range?: TimeRangeParams) =>
    request<StatusHistoryResponse>(`/slos/${sloId}/status-history${rangeQuery(range)}`),
  /** Requests, errors, SLI, burn rate and p99 per bucket over a range. */
  getSloSeries: (sloId: string, range?: TimeRangeParams) =>
    request<SloSeries>(`/slos/${sloId}/series${rangeQuery(range)}`),
  /** The budget over the SLO's window; the last point is as of now. */
  getSloBudgetHistory: (sloId: string) => request<SloBudgetHistory>(`/slos/${sloId}/budget-history`),
  /** Every correction still in the budget: the SLO's window, or 30 days if that's shorter. */
  getSloCorrectionWindows: (sloId: string) =>
    request<CorrectionWindowInfo[]>(`/slos/${sloId}/correction-windows`),
  /** Measures the budget again before it answers, which can take a while on a slow store. */
  createCorrectionWindow: (sloId: string, body: CorrectionWindowCreateBody) =>
    request<CorrectionWindowInfo>(`/slos/${sloId}/correction-windows`, {
      method: 'POST',
      body: JSON.stringify(body),
      timeoutMs: CORRECTION_WAIT_MS,
    }),
  /** That time counts again; measured before it answers, as an add is. A 404: already removed, or not this SLO's. */
  removeCorrectionWindow: (sloId: string, windowId: string) =>
    request<CorrectionWindowInfo>(`/slos/${sloId}/correction-windows/${encodeURIComponent(windowId)}`, {
      method: 'DELETE',
      timeoutMs: CORRECTION_WAIT_MS,
    }),
  patchSloTarget: (sloId: string, body: SloTargetUpdateBody) =>
    request<TargetEditResponse>(`/slos/${sloId}`, { method: 'PATCH', body: JSON.stringify(body) }),
  createCompositeSlo: (body: { name: string; service_name: string; description?: string; child_slis: { slo_id: string; weight: number; label?: string }[]; window_days?: number }) =>
    request<{ composite: CompositeSloDef; budget: CompositeBudgetInfo }>('/slos/composite', { method: 'POST', body: JSON.stringify(body) }),
  getSloInsights: (params?: { category?: string; service_name?: string }) => {
    const sp = new URLSearchParams()
    if (params?.category) sp.set('category', params.category)
    if (params?.service_name) sp.set('service_name', params.service_name)
    const qs = sp.toString()
    return request<SloInsightsResponseData>(`/agents/slo-agent/trends${qs ? `?${qs}` : ''}`)
  },
  analyzeService: (serviceName: string) =>
    request<{ task_id: string; status: string; message: string; estimated_duration_seconds: number }>(
      '/agents/slo-agent/analyze-service', { method: 'POST', body: JSON.stringify({ service_name: serviceName }) },
    ),

  // ─── v2: Agent Shared Patterns ───
  fetchAgent: (id: string) => request<AgentInfo>(`/agents/${id}`),
  fetchAgentExecutionStats: (id: string) => request<AgentExecutionStatsInfo>(`/agents/${id}/execution-stats`),
  fetchAgentLogs: (id: string, params?: { since?: string; limit?: number; level?: string }) => {
    const sp = new URLSearchParams()
    if (params?.since) sp.set('since', params.since)
    if (params?.limit) sp.set('limit', String(params.limit))
    if (params?.level) sp.set('level', params.level)
    const qs = sp.toString()
    return request<{ entries: LogEntry[]; has_more: boolean; total_buffered: number }>(`/agents/${id}/logs${qs ? `?${qs}` : ''}`)
  },
  fetchAgentReasoning: (id: string, actionId: string) =>
    request<AgentReasoningTraceInfo>(`/agents/${id}/reasoning/${actionId}`),
  dryRunAgent: (id: string) =>
    request<{ agent_id: string; cycle_duration_ms: number; observations_count: number; proposed_actions: Record<string, unknown>[] }>(`/agents/${id}/dry-run`, { method: 'POST' }),

  // ─── v2: Error Budget Extended ───
  freezeService: (service: string, body?: { initiated_by?: string; note?: string }) =>
    request<{ service: string; frozen: boolean; started_at: string }>(`/error-budget/services/${encodeURIComponent(service)}/freeze`, { method: 'POST', body: JSON.stringify(body || {}) }),
  unfreezeService: (service: string, body?: { initiated_by?: string; note?: string }) =>
    request<{ service: string; frozen: boolean }>(`/error-budget/services/${encodeURIComponent(service)}/unfreeze`, { method: 'POST', body: JSON.stringify(body || {}) }),
  /** Leave out assumed_error_rate to model the service's current error rate. */
  whatIfScenario: (body: { service: string; assumed_error_rate?: number }) =>
    request<WhatIfScenarioResult>('/error-budget/what-if', { method: 'POST', body: JSON.stringify(body) }),
  getServiceForecast: (service: string) =>
    request<ServiceForecastResult>(`/error-budget/services/${encodeURIComponent(service)}/forecast`),
  updateZoneThresholds: (service: string, body: { green: number; yellow: number; orange: number }) =>
    request<{ service: string; thresholds: Record<string, number> }>(`/error-budget/services/${encodeURIComponent(service)}/thresholds`, { method: 'PUT', body: JSON.stringify(body) }),
}

// ─── Shared Agent Types ───

export type AgentStatus = 'running' | 'stopped' | 'error' | 'idle'
/** record-only: the agent keeps running but only records what it would do (audit outcome skipped). */
export type AgentPolicy = 'auto-approve' | 'require-approval' | 'record-only' | 'disabled'
export type AgentSensitivity = 'low' | 'medium' | 'high'
export type LogLevel = 'debug' | 'info' | 'warn' | 'error'
export type ActionPhase = 'observe' | 'reason' | 'decide' | 'act' | 'learn' | 'complete'

export interface AgentConfigValues {
  loop_interval_seconds: number
  policy: AgentPolicy
  enabled: boolean
  params: Record<string, string | number | boolean>
}

export interface AgentActionSummary {
  id: string
  action_type: string
  description: string
  status: string
  created_at: string
  executed_at: string | null
  result: string | null
}

export interface LogEntry {
  timestamp: string
  level: LogLevel
  message: string
  action_type: ActionPhase | null
  duration_ms: number | null
}

// Execution-success / liveness stats. "Success" means act() returned
// without raising — not decision quality. Renamed from AgentAccuracyInfo
// so the UI label stops mis-marketing this as accuracy.
export interface ActionTypeExecutionStatsInfo {
  action_type: string
  success_rate: number
  total: number
  successful: number
}

export interface AgentExecutionStatsInfo {
  agent_id: string
  overall: number
  last_24h: number | null
  last_7d: number | null
  last_30d: number | null
  by_action_type: Record<string, ActionTypeExecutionStatsInfo>
  total_actions: number
  successful_actions: number
  sample_size_sufficient: boolean
}

export interface AgentReasoningTraceInfo {
  action_id: string
  agent_id: string
  timestamp: string
  llm_provider: string
  llm_model: string
  prompt_messages: Record<string, string>[]
  prompt_tokens: number
  response_text: string
  response_tokens: number
  latency_ms: number
  observations_summary: string
  analysis_summary: string
  decision_rationale: string
}

// TypeScript types mirroring Pydantic models
export interface AgentInfo {
  id: string
  name: string
  description: string
  status: AgentStatus
  config: { loop_interval_seconds: number; policy: string; enabled: boolean; params?: Record<string, string | number | boolean> }
  last_run: string | null
  last_heartbeat: string | null
  actions_today: number
  // execution_summary: liveness signal (did act() return), not decision quality.
  execution_summary: { overall: number | null; sample_size_sufficient: boolean } | null
  recent_actions: AgentAction[]
}

export interface AgentAction {
  id: string
  agent_id: string
  action_type: string
  description: string
  status: string
  created_at: string
  executed_at: string | null
  result: string | null
  tenant_id: string | null
}

/** A service's status: the worst of its SLOs' (breached > at_risk > stale > healthy > warming_up > no_data), or no_slo. */
export type ServiceStatus = 'breached' | 'at_risk' | 'stale' | 'healthy' | 'warming_up' | 'no_data' | 'no_slo'

/** An SLO's status, as counted in ServiceInfo.slo_counts. */
export type SloStatus = 'breached' | 'at_risk' | 'stale' | 'healthy' | 'warming_up' | 'no_data'

/** The app-wide range as useTimeRange() gives it: the params, not resolved instants. */
export type TimeRangeParams = Pick<SummaryRange, 'from' | 'to'>

/** The range a summary covers: ISO 8601 or relative (now, now-15m, now-1h, now-7d; units m, h, d). Default now-1h to now. */
export interface SummaryRange {
  from?: string
  to?: string
  /** Shorthand for from=now-<window>&to=now; not with from/to. */
  window?: '15m' | '1h' | '6h' | '24h' | '7d'
}

export interface ServiceInfo {
  name: string
  tier: string
  first_seen: string | null
  last_seen: string | null
  // The service summary over the requested range (backend platform/service_summary.py),
  // the same on the Services list, a service's page, Topology and the Report.
  /** Now, from the saved SLO budgets. */
  status?: ServiceStatus
  /** When the status last changed, as the worker recorded it; null until it has. */
  status_since?: string | null
  /** The range the numbers cover (ISO). */
  from?: string
  to?: string
  /** The window shorthand the range was asked with, if any. */
  window?: string | null
  /** 0 with no requests in the range; null only when the telemetry store can't answer. */
  requests_per_second?: number | null
  /** How many requests over the range (sampling weights summed): 0 with none; null when the store can't answer. */
  requests?: number | null
  /** Errors ÷ requests over the range (request-weighted); null with no requests. */
  error_rate?: number | null
  /** From the merged latency histogram; null with no requests. */
  p50_ms?: number | null
  p99_ms?: number | null
  /**
   * The health scorer's score, 0-100, and its weighted components, judged against the range's requests:
   * never 100 with a failed request; null with no requests, or under 50 with none failed.
   */
  health_score?: number | null
  health_components?: Record<string, { score: number; weight: number }>
  /** The service's SLOs by status, zeros left out. */
  slo_counts?: Partial<Record<SloStatus, number>>
  pending_proposals?: number
}

/** GET /services/{name}/status-history: each slice's status is the worst of the service's SLOs in it. */
export interface ServiceStatusHistory {
  service_name: string
  from: string
  to: string
  segments: { start: string; end: string; status: ServiceStatus }[]
  /** `${status}_pct` for every ServiceStatus. */
  summary: Record<string, number>
}

export interface DependencyInfo {
  source: string
  target: string
  operation: string | null
  /** Declared by the SDK. */
  avg_latency_ms: number
  error_rate: number
  /** False: only ever measured from traces; it leaves the topology a day after its last call. */
  declared?: boolean
  /** Measured from traces: calls over the last window_seconds, as of measured_at. Null until a trace shows the edge. */
  kind?: 'service' | 'database' | 'messaging' | 'external' | null
  calls?: number | null
  errors?: number | null
  p50_ms?: number | null
  p99_ms?: number | null
  window_seconds?: number | null
  measured_at?: string | null
}

export interface ServiceDetail extends ServiceInfo {
  /** Mirrors the summary: status, avg_error_rate = error_rate, max_p99_ms = p99_ms (null with no requests). */
  health: { status: string; operations: number; avg_error_rate: number | null; max_p99_ms: number | null }
  operations: OperationInfo[]
  dependencies: DependencyInfo[]
}

export interface ServiceMetricsBundle {
  p50: TimeseriesPoint[]
  p99: TimeseriesPoint[]
  error_rate: TimeseriesPoint[]
}

export interface OperationInfo {
  name: string
  service_name: string
  latency_p50_ms: number
  latency_p99_ms: number
  error_rate: number
  throughput_rpm: number
  /**
   * Requests come into the service here (a SERVER, CONSUMER or unrecorded span kind), so an SLO can be
   * set on it: the operations the SLO agent proposes for. False for calls out and inner work.
   */
  is_entry: boolean
  /** When the numbers above were last measured. */
  last_seen?: string | null
}

export interface SloInfo {
  id: string
  name: string
  service_name: string
  operation_name: string | null
  slo_type: string
  /** A fraction for availability (0.999), milliseconds for latency. */
  target: number
  /** The share of requests it promises: the target for availability, the objective for latency. */
  objective: number
  /** What a request has to beat (latency); null for availability. */
  threshold_ms: number | null
  /** "99% of requests under 300 ms", "99.9% availability"; "Unreadable target" for a saved NaN or Infinity. */
  statement: string
  /** Where a row has little room: "99% under 725 ms", "99.9%". */
  statement_short: string
  /** What counts against its budget, for a sentence: "slow requests", "failed requests". */
  bad_noun: string
  window_days: number
  /** True while this SLO's service has an active deployment freeze. */
  service_frozen?: boolean
  /** Why it has no budget however much traffic it sees: a latency SLO saved on a whole service. */
  unmeasurable_reason?: 'needs_operation' | null
  /** "slo-agent" for an accepted proposal, else the person who created it. */
  created_by?: string
  /** When the SLO was created (ISO). */
  created_at?: string
  // Optional budget enrichment (populated by GET /api/slos via LEFT JOIN).
  // null when the SLO Agent has not yet computed a budget for this SLO.
  burn_rate?: number | null
  budget_remaining?: number | null
  budget_minutes_remaining?: number | null
  budget_computed_at?: string | null
  /** False until a budget is measured, or while the SLO window has no requests ("No data"). */
  budget_has_data?: boolean
  /** Set when the store's history, or the SLO's own first request, starts inside its window: the budget covers this time to now. */
  budget_covered_from?: string | null
  /** True while the SLO has under 24 hours of history: shown, but no zones, budget warnings or freezes. Burn alerts can still fire. */
  budget_warming_up?: boolean
  /** When warming up ends: zones, budget warnings and freezes start then. */
  budget_warming_up_until?: string | null
  /** Set while the last measurement failed, from when: the figures are as of budget_computed_at. */
  budget_stale_since?: string | null
  /** One status for every screen, served by the API. */
  budget_status?: SloStatusCode
  budget_status_reason?: SloStatusReason | null
  /** When the status last changed. */
  budget_status_since?: string | null
  /** The share of good requests over the measured window; null when there's nothing to measure. */
  budget_sli?: number | null
  /** Hours until the budget runs out at the last hour's burn; null at a burn of 1 or under, which never gets there. */
  budget_exhaustion_hours?: number | null
  /** Bad requests, requests and the bad ones the objective allows over the window. Sampling-weighted floats; null until the first measurement. */
  budget_bad?: number | null
  budget_total?: number | null
  budget_allowed_bad?: number | null
  /** A low budget spent by too few bad requests to act on: reads at_risk, not breached. */
  budget_low_traffic?: boolean
}

/** healthy; at_risk: a burn alert firing, or 25% or less of the budget left (the Error Budget agent's yellow line, a service's own where it has one: the budget's `at_risk_line`); breached: the budget is spent; stale: its last measurement failed, and it last read healthy or warming up. */
export type SloStatusCode = 'healthy' | 'at_risk' | 'breached' | 'stale' | 'warming_up' | 'no_data'
export type SloStatusReason =
  | 'within_target' | 'alert_firing' | 'low_budget' | 'low_traffic' | 'budget_spent' | 'warming_up' | 'no_requests' | 'too_few_requests'
  | 'stopped_serving' | 'needs_operation' | 'not_measured'

export interface FiringBurnAlert {
  severity: string
  long_window_hours: number
  short_window_minutes: number
  threshold: number
  long_burn_rate: number
  short_burn_rate: number
  projected_exhaustion_hours?: number | null
  /** False when the fastest row fired on a real outage before its long window was fully held. */
  covered?: boolean
}

export interface SloListPaginationMeta {
  total: number
  limit: number
  offset: number
  has_more: boolean
}

export interface SloListSummary {
  /** Counts by status: healthy + at_risk + breached + stale + warming_up + no_data = the filtered total. */
  healthy: number
  at_risk?: number
  breached?: number
  warming_up?: number
  /** Their last measurement failed, and they last read healthy or warming up. */
  stale?: number
  /** No budget measured, or no requests in the window. */
  no_data: number
  /** Old: SLOs with burn_rate > 1. Kept for one release. */
  burning: number
}

export interface SloListPaginated {
  data: SloInfo[]
  meta: SloListPaginationMeta
  /** Aggregate counts across the FILTERED set (not the current page). */
  summary?: SloListSummary
}

export type SloSortKey =
  | 'name'
  | 'service_name'
  | 'slo_type'
  | 'target'
  | 'created_at'
  | 'burn_rate'
  | 'budget_remaining'
  | 'budget_minutes_remaining'

export interface SloListParams {
  service_name?: string
  slo_type?: string
  search?: string
  limit?: number
  offset?: number
  sort_by?: SloSortKey
  sort_order?: 'asc' | 'desc'
}

export interface SloBudgetInfo {
  slo: SloInfo
  /** Why the SLO has its status, also while `budget` is null; null until measured. */
  status_reason?: SloStatusReason | null
  /** True while the SLO's service has an active deployment freeze. */
  service_frozen?: boolean
  budget: {
    budget_remaining: number
    /** The last hour's burn; null without requests in that hour: no rate, not a rate of zero. */
    burn_rate: number | null
    /** Set when the telemetry store's history starts inside the SLO window: the budget covers this time to now. */
    covered_from?: string | null
    /** True while the SLO has under 24 hours of history: shown, but no zones, budget warnings or freezes. Burn alerts can still fire. */
    warming_up?: boolean
    warming_up_until?: string | null
    status?: SloStatusCode | null
    status_reason?: SloStatusReason | null
    status_since?: string | null
    /** The budget left at or under which the status reads at_risk: the Error Budget agent's yellow line for the service when it was measured. Null on a budget measured before the line was kept; read it as 0.25. */
    at_risk_line?: number | null
    firing_alert?: FiringBurnAlert | null
    /** When a burn alert last stopped firing on the SLO; null while one fires, and before any has. */
    alert_cleared_at?: string | null
    /** Every row of the burn table, measured with firing_alert; null until measured. */
    burn_windows?: BurnWindow[] | null
    /** The share of good requests over the measured window: availability, or the share under the threshold. */
    sli?: number | null
    /** Bad requests, requests and the bad ones the objective allows over the window. Sampling-weighted floats; null until the first measurement. */
    bad?: number | null
    total?: number | null
    allowed_bad?: number | null
    /** Latency SLOs: the last hour's p99, to read. It decides nothing. */
    p99_ms?: number | null
    /** Hours until the budget runs out at the last hour's burn; null at a burn of 1 or under, which never gets there. */
    exhaustion_hours?: number | null
    /** A low budget spent by too few bad requests to act on: reads at_risk, not breached, and drives no zone, warning or freeze. */
    low_traffic?: boolean
    /** Set while the last measurement failed, from when: the figures are as of computed_at. */
    stale_since?: string | null
    /** When these figures were measured. */
    computed_at?: string | null
    /** Which spans its SLI counted: what the operation serves, as it had a SERVER, CONSUMER or unknown-kind span in the last entry_lookback_days days, or every span. Null before the rule: every span. */
    sli_set?: 'served' | 'all' | null
    entry_lookback_days?: number | null
    /** No burn rate because its last hour served none while its other spans went on. */
    served_none_last_hour?: boolean
  } | null
}

/** One row of the multiwindow burn table (GET /slos/{id}/budget). */
export interface BurnWindow {
  severity: string
  long_window_hours: number
  short_window_minutes: number
  /** The burn rate both windows must reach. */
  threshold: number
  /** The share of this SLO's budget a burn at the threshold spends over the long window. */
  budget_consumed_pct: number
  /** Null when the window had no requests: no data, not a burn of zero. */
  long_burn_rate: number | null
  short_burn_rate: number | null
  /** Burns both windows over the threshold on enough bad requests, with its long window fully held. Warming up doesn't stop it. The fastest row alone can also fire with covered false, on a real outage. */
  firing: boolean
  /** False while the long window isn't fully held (the store's start, retention, an SLO whose own traffic is newer): the rates are over what's held, and only the fastest row can fire, on a real outage. */
  covered: boolean
  /** False while its windows hold too few bad requests to act on (under 5 in the long, 2 in the short): the rates show, and the row can't fire. */
  enough_traffic?: boolean
  /** False when no traffic can reach this row's threshold at this SLO's objective: a full outage burns at 1 ÷ (1 − objective). */
  can_fire?: boolean
}

/** POST /slos/preview: a definition as POST /slos takes it, less its name. `slo_id` makes it an edit of that SLO. */
export interface SloPreviewBody {
  service_name: string
  operation_name: string | null
  slo_type: string
  target: number
  /** Latency only. */
  objective?: number
  /** Left out: the saved SLO's window with `slo_id`, else 30 days. */
  window_days?: number
  slo_id?: string
}

/** What an unsaved definition would measure now. */
export interface SloPreview {
  objective: number
  threshold_ms: number | null
  statement: string
  statement_short: string
  has_data: boolean
  /** Null without requests in the window: no budget to show, never a full one. */
  budget_remaining: number | null
  status: SloStatusCode | null
  status_reason: SloStatusReason | null
  warming_up: boolean
  /** While warming up: `covered_from` can't say the hours, and this does. */
  warming_up_until?: string | null
  low_traffic: boolean
  sli: number | null
  bad: number | null
  total: number | null
  allowed_bad: number | null
  burn_rate: number | null
  exhaustion_hours: number | null
  covered_from: string | null
  /** The burn table's rows that would fire, most severe first. */
  firing_rows: BurnWindow[]
}

/** One bucket of GET /slos/{id}/series. */
export interface SloSeriesBucket {
  start: string
  total: number
  /** Failed requests, whatever the SLO counts as bad. */
  errors: number
  /** What counts against this SLO: failed requests, or those over the threshold. */
  bad: number
  /** The share of good requests in the bucket; null without requests. */
  sli: number | null
  /** The bad ratio over the allowed ratio; null without requests. */
  burn_rate: number | null
  p99_ms: number | null
}

/**
 * GET /slos/{id}/series. `from` and `to` are what was counted, which can be wider than asked: `from` is the
 * asked start rounded down, `to` the asked end rounded up, to the store's resolution (whole hours for a range
 * starting over 7 days ago), never past now. The first bucket's start can be before `from`: it counts only from
 * there. The last bucket is still filling up when `to` is now.
 */
export interface SloSeries {
  slo_id: string
  from: string
  to: string
  /** The step used: a range starting over 7 days ago has whole hours. */
  step_seconds: number
  /** The now the read planned against: a drill-down sends it back, so it reads what these buckets counted. */
  as_of: string
  /**
   * How long a closed bucket can still take late spans (the drill-down's SETTLE, 300): one that closed less than this
   * before as_of is settling, and the chart doesn't hatch it when it has no requests.
   */
  settle_seconds: number
  /** The store's resolution the buckets were read at, in seconds: 60, or 3600 for a range starting over 7 days ago. */
  resolution_seconds: number
  /** When the SLO was last changed, as the read saw it: a drill-down that sees a later one reads again. */
  slo_updated_at: string | null
  /** Set when retention starts inside the range: buckets before it are deleted history, not hours without requests. */
  covered_from: string | null
  buckets: SloSeriesBucket[]
}

/**
 * GET /slos/{id}/budget-history: oldest first, the last point as of now. Null is "No data" (no requests, or part
 * of the point's window is gone), never a full budget.
 */
export interface SloBudgetHistory {
  slo_id: string
  window_days: number
  step_seconds: number
  /** Set when the store holds less than some point needs: those points are `partial`. */
  covered_from: string | null
  /**
   * `partial`: the store doesn't hold all of this point's window, so the figure is over what's
   * held. A null is a window with no requests left to count: with `partial` it's history
   * running out, without it a quiet window.
   */
  points: { at: string; budget_remaining: number | null; partial: boolean }[]
}

export type SloProposalStatus = 'pending' | 'approved' | 'rejected' | 'snoozed' | 'expired'

/** How likely a proposed target is to hold. */
export type SloProposalRisk = 'roomy' | 'tight' | 'risky' | 'provisional'

/** How often the agent re-checks a waiting proposal (`recheck_every`). */
export type SloProposalRecheck = 'hourly' | 'daily'

/** Who wrote what a person reads (backend models/explanation.py): the agent's rules, or the LLM wording what the rules decided. */
export type WordedBy = 'rules' | 'model'

/** How a fact an agent checked is known: measured as it is, or worked out from measured numbers. */
export type HowKnown = 'measured' | 'worked_out'

/** Why something an agent needed wasn't seen: nothing to go on, or it couldn't be read. */
export type Missing = 'no_data' | 'unreadable'

/** What the evidence lets the agent say: ok; inconclusive (too little to go on); cant_check (something couldn't be read). */
export type EvidenceStatus = 'ok' | 'inconclusive' | 'cant_check'

/** What an agent checked to answer a question. Its status follows from what was unseen; nothing is decided on evidence that isn't ok. */
export interface Evidence {
  question: string
  facts: { code: string; words: string; how_known: HowKnown; value?: number | null }[]
  unseen: { code: string; words: string; why: Missing }[]
  worded_by: WordedBy
  status: EvidenceStatus
}

/** One proposed target (availability or latency) for one operation. */
export interface SloProposalInfo {
  id: string
  agent_id: string
  service_name: string
  operation_name: string
  slo_type: string
  proposed_target: number
  /** What its accept would promise, as on an SLO. */
  objective: number
  threshold_ms: number | null
  statement: string
  statement_short: string
  bad_noun: string
  /** The evidence, numbers rounded; no "provisional" note (see `provisional`). */
  reasoning: string
  /** Who wrote `reasoning`; null on a card saved before this was kept. */
  worded_by?: WordedBy | null
  observed_baseline: number
  /** The share of requests the target counts as good (availability: not failed; latency: under the threshold; no SLO's correction windows removed, as the SLO an accept creates has none) over the last `observed_share_days`, counted from `observed_share_from`, later when less is held. Null until read, and without requests. Up to 12 decimals: format it. */
  observed_share?: number | null
  observed_share_from?: string | null
  observed_share_days?: number | null
  /** The budget left on `observed_share`, a fraction rounded down to a whole percent: 0.2 is the 20% its reason says. Availability without a share uses `observed_baseline`; null with neither. */
  observed_budget_left?: number | null
  headroom_pct: number
  created_at: string
  updated_at?: string | null
  status: string
  /** While snoozed: when it comes back as pending (re-checked). */
  snoozed_until?: string | null
  /**
   * Made on under 24 hours of data and no baseline (the server's or the SDK's). A card made on a
   * baseline never has it, and a card that loses it doesn't get it back.
   */
  provisional?: boolean
  /** Hours of data behind the numbers. */
  data_hours?: number
  /** The agent's last re-check; null until the first one. */
  rechecked_at?: string | null
  /**
   * How often the agent re-checks it while it waits for a person, as the API works it out: hourly for an availability
   * proposal on under 24 hours of data whose target the agent set, daily otherwise. A screen says it, never works it out.
   */
  recheck_every: SloProposalRecheck
  /** The target before the last re-check, only when that re-check moved it more than 5%. */
  previous_target?: number | null
  /**
   * With a share, of either kind: roomy with half the budget left on it and enough requests, else tight.
   * Without: roomy when met in >= 99% of past hours with half the budget left, tight at >= 95%;
   * risky: after 24 h of data, anything else, and at any age 10% of the budget left or less;
   * provisional: under 24 h of data, with more than 10% of the budget left or none to read
   */
  risk?: SloProposalRisk
  /** Share of past hours (percent) the target would have held in; null without a full hour of data. */
  met_pct?: number | null
  /** A person set the target: re-checks keep it and refresh only the evidence. */
  target_edited?: boolean
  /** Who last changed its status: a username, or 'agent' (a snoozed proposal brought back by the re-check); null until then. */
  decided_by?: string | null
  /** When its status last changed (ISO 8601, UTC); null until then. */
  decided_at?: string | null
  /** Why it closed without a person deciding on it (status expired): "SLO removed". */
  closed_reason?: string | null
  /** The SLO its accept created (accept or accept-all); null otherwise. */
  slo_id?: string | null
}

export interface IncidentContext {
  whats_happening: string
  what_changed: string
  whats_affected: string
  what_to_do: string
  root_cause_service: string | null
  root_cause_operation: string | null
  blast_radius: string[]
}

export interface IncidentInfo {
  id: string
  title: string
  severity: string
  status: string
  service_name: string
  operation_name: string | null
  detected_at: string
  resolved_at: string | null
  detected_by: string
  slo_impact: Record<string, number>
  context: IncidentContext
  timeline: { timestamp: string; source: string; event_type: string; description: string }[]
}

/**
 * What came of running an approved request's action (the backend's models/approval.py ExecutionOutcome). unknown: its
 * run saved no outcome (cut short, or the write failed), so it may have happened or not, and it's never run again.
 */
export type ExecutionOutcome = 'executed' | 'failed' | 'unknown'

export interface ApprovalInfo {
  id: string
  agent_id: string
  action_type: string
  description: string
  reasoning: string
  risk_level: string
  status: string
  /** The least role that can approve this. Anyone who can approve one can reject any. */
  approver_role: 'operator' | 'admin'
  created_at: string
  resolved_at?: string | null
  resolved_by?: string | null
  params?: Record<string, unknown>
  /** After approval: whether the action ran, or that it isn't known; null until its outcome is saved. */
  execution_status?: ExecutionOutcome | null
  execution_result?: string | null
  /** Why it closed without anyone deciding on it (status expired): "SLO removed", "budget recovered", "SLO changed". */
  closed_reason?: string | null
  /** Who wrote what the card says; null when not said. */
  worded_by?: WordedBy | null
  /** The agent cycle that asked: its audit entries carry it too (GET /api/audit?cycle=). */
  cycle_id?: string | null
  incident_id?: string
  related_incident_id?: string
}

export type AuditActorKind = 'agent' | 'person'
/** skipped: only recorded, because the agent's policy is record-only. */
export type AuditOutcome = 'executed' | 'denied' | 'pending' | 'failed' | 'skipped'

export interface AuditEntryInfo {
  id: string
  agent_id: string
  action_type: string
  description: string
  status: string
  timestamp: string
  /** Who acted: an agent, or a person through the API. */
  actor_kind?: AuditActorKind
  /** The agent's id, or the person's username. */
  actor?: string
  /** The agent's display name ("SLO agent", "Error Budget agent"), or the person's username. */
  actor_label?: string
  /**
   * What happened, as a plain verb: "Lifted a freeze" when done; "Asked to lift a freeze" while it waits
   * on a person; "Approved a request to …" or "Rejected a request to …" on a person's decision; "Tried to
   * lift a freeze" when it failed, ran and did nothing, or policy refused it (outcome_detail says why);
   * "Would have …" when skipped. The SLO agent's waits read "Waiting to propose a latency SLO" or "Waiting to
   * propose an availability SLO", done or skipped: a wait isn't gated by policy.
   */
  action_label?: string
  outcome?: AuditOutcome
  /** More on the outcome, e.g. "Waiting for approval", "Rejected by sam". */
  outcome_detail?: string | null
  service?: string | null
  operation?: string | null
  /** Periodic reports and other bookkeeping, returned only with include_routine. */
  routine?: boolean
  approved_by?: string | null
  input_data?: Record<string, unknown>
  output_data?: Record<string, unknown>
  params?: Record<string, unknown>
  result?: Record<string, unknown> | string
  duration_ms?: number | null
  /** The agent cycle that wrote it: that cycle's entries, its requests and its LLM calls carry the same id. */
  cycle_id?: string | null
}

/**
 * The Error Budget agent's freezes, their lifts, overrides and closes, and its budget warnings. They name an SLO
 * (slo_id) only so an SLO's drill-down lists them on that SLO's chart: a freeze or a warning the SLO whose budget it
 * quotes, a close the SLO its request named, a lift the SLO its freeze named, and every row of a request to lift or
 * override a freeze (lift_deploy_freeze too: one asked for through a tool, or the agent's own ask), its ask, a
 * person's approval or rejection and its run, the SLO its ask named, the freeze's, whatever the run did. A freeze
 * stops the whole service's deploys, so the agent page links them to the service, and a request's card doesn't list
 * the id.
 */
export const SERVICE_WIDE_ACTIONS: ReadonlySet<string> = new Set([
  'enforce_deployment_freeze',
  'lift_deployment_freeze',
  'lift_deploy_freeze',
  'override_deployment_freeze',
  'close_freeze_request',
  'close_lift_request',
  'budget_warning',
])

/** A person's approval or rejection of a request (the backend's audit_facts.is_decision): its label says it all. */
export function isDecision(entry: AuditEntryInfo): boolean {
  const status = entry.status.trim().toLowerCase()
  return (status === 'approved' || status === 'rejected') && Boolean(entry.output_data?.approval_id)
}

/**
 * The SLO agent's latency proposal waiting for hours with requests (the backend's audit_facts.is_latency_wait): a
 * skip_slo_proposal whose input has hourly_readings, 0 too. A wait isn't gated by policy, so it reads the same under
 * every policy.
 */
export function isLatencyWait(entry: AuditEntryInfo): boolean {
  return entry.action_type === 'skip_slo_proposal' && entry.input_data != null && 'hourly_readings' in entry.input_data
}

/**
 * The SLO agent's availability proposal waiting for its requests to settle a target it can keep (the backend's
 * audit_facts.is_availability_wait): a skip_slo_proposal whose input has requests_so_far.
 */
export function isAvailabilityWait(entry: AuditEntryInfo): boolean {
  return entry.action_type === 'skip_slo_proposal' && entry.input_data != null && 'requests_so_far' in entry.input_data
}

/** Either of the SLO agent's waits: recorded as a skip, but not skipped, and not gated by policy. */
export function isProposalWait(entry: AuditEntryInfo): boolean {
  return isLatencyWait(entry) || isAvailabilityWait(entry)
}

/** The hours with requests a latency SLO waits for: the SLO agent's PROPOSAL_MIN_NORMAL_HOURS (backend platform/benchmarks.py). */
export const LATENCY_WAIT_HOURS = 5

/**
 * What a wait waits for, for its row in an agent's Activity. An availability wait says it in the agent's own words
 * (input_data.detail: the failures so far and the requests it needs); a latency wait from its hourly_readings: "It has
 * 1 hour with requests. A latency SLO waits for 5, to tell its normal p99 from a slow start." Null for any other row.
 */
export function waitDetail(entry: AuditEntryInfo): string | null {
  if (isAvailabilityWait(entry)) {
    const detail = entry.input_data?.detail
    return typeof detail === 'string' && detail ? detail : null
  }
  if (!isLatencyWait(entry)) return null
  const readings = Number(entry.input_data?.hourly_readings)
  const has = !Number.isFinite(readings) || readings <= 0 ? 'no hours with requests yet' : readings === 1 ? '1 hour with requests' : `${readings} hours with requests`
  return `It has ${has}. A latency SLO waits for ${LATENCY_WAIT_HOURS}, to tell its normal p99 from a slow start.`
}

/**
 * Whether a row's outcome_detail says why it wasn't carried out: it failed (a run, or an approval whose
 * run failed) or policy refused it. A person's rejection says so in its label.
 */
export function showsWhy(entry: AuditEntryInfo): boolean {
  return entry.outcome === 'failed' || (entry.outcome === 'denied' && !isDecision(entry))
}

/**
 * "Closed the freeze request: budget recovered", or "Closed the request to lift the freeze on checkout:
 * freeze already ended": a request really closed has the reason in its row's output_data. Else the API's
 * label, which says whether it was done, asked, decided, tried or only recorded: a record-only row names
 * one in input_data, and closed nothing. A lift the Error Budget agent
 * asked about, run once a person approved it, names them: "Lifted the deployment freeze on checkout:
 * approved by sam." The decision's own row (status approved) and a lift run through the chat tool, which
 * names no approver, keep the label.
 */
export function auditLabel(entry: AuditEntryInfo): string | undefined {
  if (entry.action_type === 'lift_deploy_freeze' && entry.status === 'executed' && entry.approved_by && entry.service) {
    return `Lifted the deployment freeze on ${entry.service}: approved by ${entry.approved_by}.`
  }
  const raw = entry.action_type === 'close_freeze_request' || entry.action_type === 'close_lift_request' ? entry.output_data?.closed_reason : null
  const reason = typeof raw === 'string' && raw ? raw : null
  if (reason && entry.action_type === 'close_freeze_request') return `Closed the freeze request: ${reason}`
  if (reason && entry.service) return `Closed the request to lift the freeze on ${entry.service}: ${reason}`
  return entry.action_label
}

/** The audit log's order: newest first (the API's default), or oldest first, so a range reads from its start. */
export type AuditOrder = 'newest' | 'oldest'

/** GET /api/audit filters; all optional. */
export interface AuditListParams {
  agent?: string
  action?: string
  outcome?: AuditOutcome
  service?: string
  /**
   * An SLO id: only the entries that name this SLO (input slo_id, or an slo_id in slos), or name none; for a service-wide
   * SLO, also the burn-rate alerts naming an SLO on one of its service's operations, but a person's decision on one.
   */
  slo?: string
  /** False: with a service-wide SLO's slo, leave out its operations' burn-rate alerts and their clears. */
  operation_alerts?: boolean
  actor?: AuditActorKind
  /** Include periodic reports and other bookkeeping (hidden by default). */
  include_routine?: boolean
  /** ISO 8601, or now / now-<n><m|h|d>; a range covers at most 90 days. */
  from?: string
  to?: string
  /** Newest first when left out. A cursor works only in the order it came from. */
  order?: AuditOrder
  /** 1 to 200, default 50. */
  limit?: number
  cursor?: string
}

export interface AuditPageMeta extends SloListPaginationMeta {
  /** Pass back as `cursor` for the next page; null on the last page. */
  next_cursor: string | null
}

export interface AuditPage {
  data: AuditEntryInfo[]
  meta: AuditPageMeta
}

export interface NotificationRecord {
  id: string
  channel_type: string
  recipient: string
  subject: string
  body: string
  status: string
  created_at: string
  /** What a sent record leaves unsaid, or why it failed. */
  note?: string | null
}

export interface NotificationChannel {
  id: string
  channel_type: string
  enabled: boolean
  /** Deprecated: the same masked map as config_display. */
  config: Record<string, unknown>
  /**
   * The config with secrets masked: http(s) URLs as the registrable part of the
   * host plus the last 4 characters when the path, query and fragment have 12 or
   * more ("example.com/…a1b2"; shared hosts such as "hooks.slack.com" whole; "…"
   * when the host could be the secret: not an IP address, localhost or a DNS name
   * ending in a known top-level domain), anything else with a scheme and values under
   * password-like keys as "…", tokens, keys and header values as "…a1b2" or "…".
   * Values are JSON: headers are a map of names to values. The stored secrets
   * are never returned. For email, a missing or null smtp_host or smtp_port
   * means the dispatcher's default (localhost:587), so removing one that isn't
   * the default is a destination change, and so is turning use_tls or verify_ssl
   * off: the password has to be typed again. A Slack channel's url is shown and
   * saved as webhook_url.
   */
  config_display?: Record<string, unknown>
  /** How the last Test went; null before the first Test (absent from an older server). */
  last_test_status?: 'delivered' | 'failed' | null
  /** When the last Test ran (ISO-8601, UTC); null before the first Test. */
  last_test_at?: string | null
  created_at?: string
}

/** POST /notifications/channels/{id}/test: one attempt, in plain words. */
export interface ChannelTestResult {
  delivered: boolean
  /** e.g. "Delivered to #reliability", "Slack said the webhook is gone (404)" */
  message: string
  channel_id?: string
}

export interface TimeseriesPoint {
  timestamp: string
  value: number
}

/**
 * GET /metrics/{service}/timeseries's `meta`: the plan one chart request read its points with (models/metrics.py's
 * TimeseriesMeta). `as_of` is the now it planned against, `from` the first bucket's start, `to` the asked end, never past
 * `as_of`.
 */
export interface TimeseriesMeta {
  as_of: string
  from: string
  to: string
  step_seconds: number
  /** 60, or 3600 for a range starting over 7 days ago. */
  resolution_seconds: number
  /** How long a closed bucket can still take late spans (the drill-down's SETTLE, 300): one closed less than this before as_of is settling. */
  settle_seconds: number
  /** `spans` for points counted from spans, `metric_points` for OTLP metric points. */
  source: 'spans' | 'metric_points'
}

export interface HealthScore {
  service_name: string
  overall_score: number
  status: string
  computed_at: string
}

// Burn rate alert and compliance types
export interface BurnRateAlert {
  slo_id: string
  slo_name: string
  service: string
  operation: string
  severity: 'critical' | 'high' | 'medium'
  /** The last hour's burn; null without requests in that hour. */
  burn_rate: number | null
  budget_remaining: number
  /** How much of its window that budget covers when it's less, as the SLO page writes it ("1.1 of 30 days"). */
  measured_over?: string
  alert_window: {
    long_window_hours: number
    short_window_minutes: number
    long_avg_burn_rate: number
    short_avg_burn_rate: number
  }
  /** Null when the budget never runs out at this rate. */
  projected_exhaustion_hours: number | null
  fired_at: string
}

export interface BurnSparklinePoint {
  burn_rate: number
  /** Budget of the SLO window ending at this point; null when that window had no requests. */
  budget_remaining: number | null
  timestamp: string
}

/** A target recommendation, or a risk warning (`direction` loosen), as the SLO agent keeps it. */
export interface TargetRecommendation {
  slo_id: string
  service: string
  operation: string
  slo_type: string
  /** The target it was made against: a fraction, or a latency threshold in ms. Null if it had none. */
  old_target?: number | null
  /** With it, the SLO's objective; null in one stored before it was kept. */
  old_objective?: number | null
  /** Null past the threshold cap. */
  new_target?: number | null
  current_target?: number
  direction: 'tighten' | 'loosen'
  change_pct: number
  /** The notice's title and body as it was sent; null in one stored before they were kept, which shows no note. */
  title?: string | null
  body?: string | null
  created_at: string
}

export interface IncidentBudgetCorrelation {
  incident_id: string
  incident_title: string
  incident_severity: string
  slo_id: string
  slo_name: string
  service: string
  operation: string
  burn_rate_during_incident: number
  budget_remaining: number
  estimated_budget_consumed_pct: number
  detected_at: string
}

export interface SloComplianceReport {
  /** SLOs with requests in the last hour: one without counts neither way. */
  total_slos: number
  slos_meeting_target: number
  /** Null when no SLO had requests in the last hour: nothing was measured. */
  compliance_pct: number | null
  service_breakdown: {
    service: string
    slo_count: number
    meeting_count: number
    compliance_pct: number | null
    /** Null when none of the service's SLOs had requests in the last hour. */
    worst_burn_rate: number | null
    /** Null when none of its SLOs has data. */
    avg_budget_remaining: number | null
    trend: 'improving' | 'degrading' | 'stable' | 'new'
  }[]
  top_risks: {
    slo_id: string
    slo_name: string
    service: string
    operation: string
    burn_rate: number | null
    budget_remaining: number
    /** How much of its window that budget covers when it's less, as the SLO page writes it ("1.1 of 30 days"). */
    measured_over?: string
  }[]
  coverage_gaps: {
    service: string
    operation: string
    tier: string
    throughput_rpm: number
  }[]
  /** The one service this report covers; null for the whole tenant. */
  service?: string | null
  generated_at: string
}

// SLO Agent Insights types
export interface OperationSloStatus {
  slo_id: string
  statement_short: string
  has_data: boolean
  /** Null with no data. */
  budget_remaining: number | null
  burn_rate: number | null
}

export interface OperationCoverage {
  name: string
  metrics: {
    latency_p50_ms: number
    latency_p99_ms: number
    error_rate: number
    throughput_rpm: number
  }
  slos: {
    availability: OperationSloStatus | null
    latency: OperationSloStatus | null
  }
}

export interface ServiceCoverage {
  service_name: string
  tier: string
  operations: OperationCoverage[]
  coverage_pct: number
}

export interface BudgetHealth {
  slo_id: string
  slo_name: string
  service_name: string
  operation_name: string
  slo_type: string
  target: number
  objective: number
  threshold_ms: number | null
  statement: string
  statement_short: string
  /** Null when has_data is false. */
  budget_remaining: number | null
  /** The last hour's burn; null without requests in that hour. */
  burn_rate: number | null
  budget_minutes_remaining: number
  /** False: nothing measured yet, or nothing served in the SLO window ("No data"). */
  has_data?: boolean
  /** Set when the store's history, or the SLO's own first request, starts inside its window: the budget covers this time to now. */
  covered_from?: string | null
  /** True while the SLO has under 24 hours of history: shown, but no zones, budget warnings or freezes. Burn alerts can still fire. */
  warming_up?: boolean
  current_sli?: number
  burn_rate_1h?: number
  burn_rate_6h?: number
  burn_rate_24h?: number
  is_composite?: boolean
  status?: string
  insight?: string
}

export interface BenchmarkRange {
  min: number
  typical: number
  aspirational: number
}

export interface AvailabilityBenchmark {
  label: string
  recommended: number
  range: BenchmarkRange
  references: string[]
}

export interface BenchmarkData {
  availability: Record<string, AvailabilityBenchmark>
  latency: Record<string, { label: string; p99_ms: Record<string, number>; references: string[] }>
  burn_rate_thresholds: { min: number; max: number; status: string; label: string; color: string; action: string }[]
  burn_rate_alert_windows: { severity: string; burn_rate: number; description: string }[]
  nines_table: { label: string; pct: number; target: number; downtime_month: string }[]
  frameworks: Record<string, { name: string; origin: string; best_for: string; signals: string[] }>
  tier_defaults: Record<string, { availability_target: number; latency_p99_ms: number }>
  slo_rules: SloRules
}

/** What an SLO can be set to, inclusive; objectives and availability targets are fractions. Forms read these, never constants. */
export interface SloRules {
  window_days: number[]
  availability_target: { min: number; max: number }
  latency_threshold_min_ms: number
  latency_objective: { min: number; max: number; default: number }
}

export interface SloAgentInsights {
  agent: AgentInfo
  summary: {
    total_services: number
    total_operations: number
    covered_operations: number
    uncovered_operations: number
    coverage_pct: number
    active_slos: number
    pending_proposals: number
    budgets_at_risk: number
  }
  coverage: ServiceCoverage[]
  proposals: SloProposalInfo[]
  budgets: BudgetHealth[]
  benchmarks: BenchmarkData
  alerts: BurnRateAlert[]
  burn_sparklines: Record<string, BurnSparklinePoint[]>
  recommendations: TargetRecommendation[]
  incident_correlations: IncidentBudgetCorrelation[]
  latest_report: SloComplianceReport | null
  report_history: SloComplianceReport[]
}

// Error Budget Agent Insights
export interface ErrorBudgetServiceStatus {
  service: string
  slo_count: number
  /** Budget remaining as a percentage (0-100), NOT a fraction (0.0-1.0) */
  min_budget_remaining: number
  /** Average budget remaining as a percentage (0-100), NOT a fraction (0.0-1.0) */
  avg_budget_remaining: number
  /** Null when none of its SLOs had requests in the last hour. */
  max_burn_rate: number | null
  zone: 'green' | 'yellow' | 'orange' | 'red'
  is_frozen: boolean
  /** The agent's answer to "Can I deploy?" for this service, a frozen one's being to hold deploys: "Safe to deploy checkout", "Hold deploys to checkout". */
  headline: string
  /** Null when it isn't frozen. False: only a person lifts it (this agent didn't record it, an SLO of the service was removed, or what one counts changed since it froze). */
  freeze_lifts_by_itself?: boolean | null
  /** The shortest history of the service's SLOs: its budget covers this time to now. */
  covered_from?: string | null
}

export interface ActiveFreeze {
  service: string
  reason: string
  started_at: string | null
  started_by: string
  /** False: the agent doesn't lift it on its own: it didn't record it, an SLO of the service was removed, none are left, or what one counts changed since it froze. */
  lifts_by_itself: boolean
  /** True: the last of those. Once the budget recovers, the agent asks a person in Decisions before lifting it; otherwise only a person lifts it. */
  asks_before_lifting?: boolean
  /** False: no row in `service_budgets`, so nothing there to lift it from. */
  has_budget: boolean
}

/**
 * A service whose deploys a budget still warming up holds (a critical burn alert fires on it, or it's spent), where that is
 * its answer: not over a freeze on a service with a row, nor over its own red zone. Its row, if it has one,
 * keeps its zone and takes this headline.
 */
export interface WarmingUpHold {
  service: string
  /** The SLO whose budget holds them. */
  slo_id: string
  /** "Hold deploys to checkout" */
  headline: string
  /** That SLO's budget left as a percentage (0-100), NOT a fraction (0.0-1.0) */
  min_budget_remaining: number
  /** For a spent budget with no alert firing: when its last alert cleared. Null while one fires, and when none has. */
  alert_cleared_at?: string | null
  /** For the same: how many more good requests bring the budget back above 0%. */
  requests_to_recover?: number | null
  /** In how many hours, at its rate so far; null when that can't be said. */
  hours_to_recover?: number | null
}

export interface ErrorBudgetAgentInsights {
  agent: AgentInfo
  summary: {
    total_services: number
    zone_counts: Record<string, number>
    frozen_services: number
    services_at_risk: number
    total_actions: number
  }
  service_budgets: ErrorBudgetServiceStatus[]
  /** Every active freeze, whether or not its service has a row in `service_budgets`. */
  active_freezes?: ActiveFreeze[]
  /** Services whose SLOs all have under 24 hours of history: no zone yet. */
  warming_up_services?: string[]
  /** Services a budget still warming up holds deploys to, ranked with the others as red. */
  warming_up_holds?: WarmingUpHold[]
  recent_actions: Record<string, unknown>[]
  budget_snapshots: Record<string, unknown>[]
  burn_rate_trends: Record<string, BurnRateTrendEntry[]>
  freeze_history: Record<string, FreezeHistoryEntry[]>
  deploy_correlations: Record<string, unknown>[]
  incident_correlations: Record<string, unknown>[]
  zone_transitions?: ZoneTransition[]
}

// Coordinator Events
export interface AgentEventInfo {
  event_type: string
  source_agent: string
  data: Record<string, unknown>
  timestamp: string
}

export interface AgentEventFlow {
  events: AgentEventInfo[]
  subscriptions: Record<string, string[]>
}

// Enhanced Error Budget types
export interface BurnRateTrendEntry {
  burn_rate: number
  budget_remaining: number
  timestamp: string
}

export interface FreezeHistoryEntry {
  action?: 'freeze' | 'lift'
  event?: string
  service: string
  reason?: string
  /** Who froze or lifted it: the agent, or a person. */
  by?: string | null
  timestamp: string
}

export interface ZoneTransition {
  from_zone: string
  to_zone: string
  service: string
  timestamp: string
}

// Ingestion / Data Sources
export interface IngestionKey {
  id: string
  name: string
  client_name: string
  environment: string
  created_at: string
  /** Set when revoked; in the future while a rotated key is in its grace period. */
  revoked_at: string | null
  is_active: boolean
  /** Made by the server for the demo's traffic generator, not by a person. */
  for_demo?: boolean
  rate_limit_rpm: number
  key_prefix?: string
  /** When ingest last accepted the key (to the minute); null if never. */
  last_used_at?: string | null
}

/** Active until revoked_at has passed. Falls back to revoked_at if the server omits is_active. */
export function ingestionKeyIsActive(key: Pick<IngestionKey, 'is_active' | 'revoked_at'>): boolean {
  if (typeof key.is_active === 'boolean') return key.is_active
  return !key.revoked_at || Date.parse(key.revoked_at) > Date.now()
}

/** POST /data-sources/keys. raw_key is shown once and never stored. */
export interface IngestionKeyCreated {
  key: IngestionKey
  raw_key: string
}

/** POST /data-sources/{id}/rotate. The old key keeps working for grace_period_hours. */
export interface IngestionKeyRotated {
  new_key_id: string
  raw_key: string
  old_key_id: string
  old_key_deprecated: boolean
  grace_period_hours: number
}

export interface IngestionStats {
  spans: { total: number; errors: number; error_rate_pct: number; per_second: number }
  metrics: { total: number }
  logs: { total: number }
  last_ingest_at: string | null
  uptime_seconds: number
  redis_backed: boolean
  storage?: { table_row_counts: Record<string, number> }
}

// Auth
/** GET /api/auth/status (public). */
export interface AuthStatus {
  auth_enabled: boolean
  /** Public sign-up; always false in a read-only demo. */
  signup_enabled: boolean
  /** READ_ONLY_DEMO: every change is refused (403 read_only_demo); visitors are signed in as a viewer. */
  read_only_demo: boolean
  /** QUICKSTART_URL: where the demo's "run it yourself" link points; null when unset. */
  quickstart_url: string | null
  /** The install's own tenant has yet to see a span. False in a read-only demo and when the server can't tell. */
  first_run: boolean
}

// Team
export type TeamRole = 'admin' | 'operator' | 'viewer'

/** A user of the caller's tenant. Only an admin gets `tenant_id` and `created_at`. */
export interface TeamUser {
  id: string
  username: string
  email: string
  role: TeamRole
  tenant_id?: string
  created_at?: string
  is_active: boolean
}

// LLM Settings
export interface LLMConfig {
  provider: string
  model: string
  /**
   * OpenAI-compatible server (Ollama, vLLM, LM Studio); '' = api.openai.com. Only for the
   * platform admin, and never with a user name or password in it: null for anyone else. In a
   * read-only demo, null unless auth is on and it is the platform admin.
   */
  base_url: string | null
  /** Whether a base URL is saved, for anyone signed in. */
  base_url_set: boolean
  api_key_set: boolean
  fallback_provider: string
  background_agents_enabled: boolean
  llm_disabled?: boolean
  /** Why the killswitch tripped, as a plain sentence (the same as status.message). */
  llm_disabled_reason?: string
  llm_disabled_at?: string | null
  /** Why saving didn't re-enable the LLM, as a plain sentence. */
  reenable_error?: string
  status?: LlmStatus
}

/** How agents reason now: with the model, on rules (no key), or paused after provider failures. */
export type LlmMode = 'rules' | 'on' | 'paused'

/** Why the provider failed. */
export type LlmFailureReason = 'invalid_key' | 'quota' | 'rate_limited' | 'unreachable' | 'timeout' | 'other'

/** GET /settings/llm → status. Built from server memory: cheap to poll, no provider call. */
export interface LlmStatus {
  mode: LlmMode
  /** Set only when paused. */
  reason: LlmFailureReason | null
  /** The reason's label, e.g. "Invalid key": the server's words, which the chat says too. Set only when paused. */
  reason_label: string | null
  /** The reason as one plain sentence, e.g. "The provider rejected the API key". Set only when paused. */
  message: string | null
  /** When this outage started; null unless paused. */
  first_failed_at: string | null
  /** The last failed try; null unless paused. */
  last_try_at: string | null
  /** When the pause ends and one call is tried again; null unless paused. */
  next_try_at: string | null
  /** The last successful call since the server started; null before the first. */
  last_call_at: string | null
  provider: string
  /** The configured model, else the provider's default. */
  model: string
}

/** The parts of GET /api/health/detail the UI reads. */
export interface HealthDetail {
  status: string
  version: string
  database: { status: string; backend: string }
  telemetry_store: { status: string; backend: string }
  /** When the caller's telemetry history starts (ISO UTC); null when it has none or the store can't answer. */
  history_from: string | null
}

/** GET /auth/me: not in the envelope. */
export interface AuthMe {
  id: string
  username: string
  email: string | null
  role: string
  tenant_id: string
  /** An admin of the install's own tenant: the operator, not a tenant's admin. */
  is_platform_admin: boolean
}

/** POST /settings/llm/test: a test prompt to the saved provider. */
export interface LlmTestResult {
  success: boolean
  /** Why it failed, when success is false: the same plain sentence as message. */
  error?: string
  /** Why it failed, as one plain sentence (never the provider's error text). */
  message?: string
  reason?: LlmFailureReason | null
  latency_ms?: number
  provider?: string
  model?: string
}

/** POST /digest/send: what happened. "generated" means nothing was mailed. */
export interface DigestSendResult {
  status: 'sent' | 'generated'
  /** Recipients an email actually reached. */
  recipients_count: number
  /** Different addresses asked for; case variants of one count once. */
  requested_count: number
  /** Skipped because every email channel was given up on, or the request ran out of time. */
  not_tried_count: number
  /** A plain sentence when it wasn't a clean send. */
  message: string | null
  subject: string
}

export interface LLMConfigUpdate {
  provider?: string
  model?: string
  base_url?: string
  api_key?: string
  fallback_provider?: string
  background_agents_enabled?: boolean
}

// Traces
export interface TraceSummary {
  trace_id: string
  start_time: string
  end_time: string
  span_count: number
  root_duration_ms: number
  services: string | string[]
  has_error: number
  call_chain?: string[]
  root_cause_service?: string | null
}

/** GET /traces/slow and /traces/errors: what they filter by, beside the threshold. */
export interface SpanListParams {
  service_name?: string
  /** One operation's spans: the drill's traces_link names it. */
  operation?: string
  /** Entry spans only, the requests a service served, as an SLO counts them. */
  entry?: 'served'
  from?: string
  to?: string
  limit?: number
}

export interface SpanInfo {
  id: string
  span_id?: string
  trace_id: string
  parent_span_id: string | null
  service_name: string
  operation_name: string
  span_kind?: string
  status_code: number
  /** The span's OTel status description, if any. */
  status_message?: string
  /** Server-side error flag: OTel ERROR status, or an HTTP 5xx with the status unset. */
  is_error?: boolean
  start_time: string
  end_time: string
  duration_ms: number
  attributes: Record<string, unknown>
  events: unknown[]
  recorded_at?: string
}

/**
 * A span as a trace's page gets it, with the server's split of its duration: child time is how
 * long a direct child of it was running (children side by side count once), self time the rest.
 * The two add up to duration_ms.
 */
export interface TraceSpan extends SpanInfo {
  self_time_ms: number
  child_time_ms: number
}

export interface TraceDetail {
  trace_id: string
  spans: TraceSpan[]
  summary: {
    span_count: number
    total_duration_ms: number
    services: string[]
    has_errors: boolean
    call_chain?: string[]
    root_cause_service?: string | null
  }
}

// LLM Usage (API client types — mirrors backend shapes)
export interface LlmUsageInfo {
  id: string
  agent_id: string
  action_type: string
  model: string
  provider: string
  input_tokens: number
  output_tokens: number
  total_tokens: number
  cost_usd: number
  latency_ms: number
  success: boolean
  created_at: string
}

export interface LlmUsageSummaryInfo {
  total_calls: number
  total_input_tokens: number
  total_output_tokens: number
  total_tokens: number
  total_cost_usd: number
  avg_latency_ms: number
  successful_calls: number
  failed_calls: number
  /** Percent (0-100) of the summarised calls that succeeded; null with no calls. */
  success_rate?: number | null
  /** Calls and cost from the 1st of this month, UTC (whatever `since` is). */
  month_to_date_calls?: number
  month_to_date_cost_usd?: number
}

export interface LlmCostByAgent {
  agent_id: string
  call_count: number
  total_tokens: number
  total_cost_usd: number
}

export interface LlmCostByModel {
  model: string
  provider: string
  call_count: number
  total_tokens: number
  total_cost_usd: number
}

export interface LlmDailyCost {
  date: string
  call_count: number
  total_tokens: number
  total_cost_usd: number
}

// Onboarding / Telemetry Verification
/**
 * GET /onboarding/verify-telemetry. When the services can't be read it's a 503
 * (`telemetry_check_unavailable`), never an empty answer. A null below means that read
 * failed, not "none", and `unreadable` names it.
 */
export interface TelemetryVerification {
  checklist: {
    api_key_created: boolean | null
    telemetry_received: boolean
    services_discovered: boolean
    slos_proposed: boolean | null
  }
  services_count: number
  service_names: string[]
  ingestion: {
    spans_total: number
    metrics_total: number
    logs_total: number
  }
  /** Null when only a step that couldn't be read could still be unfinished. */
  all_steps_complete: boolean | null
  tenant_id: string
  /** Where apps send OTLP (OTEL_EXPORTER_OTLP_ENDPOINT). */
  otlp_endpoint?: string
  /**
   * The Docker network where a container reaches this server as http://agenttel:4318. Null when
   * it needs none: otlp_endpoint isn't localhost, or the install has no such network.
   */
  otlp_network?: string | null
  /** When ingest first saw one of the tenant's services, and which. */
  first_span_at?: string | null
  first_span_service?: string | null
  last_span_at?: string | null
  /** Over the last 5 minutes; null when the telemetry store can't answer. */
  spans_per_second?: number | null
  services_sending?: string[] | null
  services_found?: number
  pending_proposals?: number | null
  slo_count?: number | null
  budgets_warming_until?: string | null
  /** Ingest keys turned away in the last 5 minutes, server-wide. Platform admins only, else null. */
  rejected_recent?: RejectedIngestKeys | null
  /** Reads that failed: "keys" (api_key_created), "slos" (slos_proposed, pending_proposals, slo_count). */
  unreadable: ('keys' | 'slos')[]
}

export interface RejectedIngestKeys {
  count: number
  window_minutes: number
  /** First 8 characters of each rejected key, newest first, at most 10. */
  key_prefixes: string[]
}

/** GET /onboarding/first-app-key: the ingest key the first-run screen hands out. */
export interface FirstAppKey {
  id: string
  name: string
  key_prefix: string
  /** Until the key's first span arrives or 24 h pass (revealable_until); never in a read-only demo. */
  raw_key: string | null
  revealable_until: string | null
  last_used_at: string | null
  otlp_endpoint: string
}

/** POST /onboarding/first-app-key. created is false when the key already existed. */
export interface FirstAppKeyCreated extends FirstAppKey {
  created: boolean
}

// Ingestion Diagnostics
export interface IngestionDiagnostics {
  services: {
    name: string
    tier: string
    last_seen: string | null
    first_seen: string | null
  }[]
  services_count: number
  /** The tenant's own totals; the platform admin gets the install's, with the fields marked optional. */
  ingestion: {
    spans: { total: number; errors: number; error_rate_pct: number; per_second?: number }
    metrics: { total: number }
    logs: { total: number }
    last_ingest_at?: string | null
    uptime_seconds?: number
    redis_backed?: boolean
  }
  api_keys: {
    id: string
    name: string
    client_name: string
    environment: string
    is_active: boolean
  }[]
  api_keys_count: number
  storage: {
    backend: string
    /** The platform admin only. */
    table_sizes?: Record<string, number>
  }
  lookback_hours: number
}

// ─── v2: New Types ───

export interface FeedAggregated {
  incidents: IncidentInfo[]
  approvals: ApprovalInfo[]
  proposals: SloProposalInfo[]
  audit: AuditEntryInfo[]
  healthScores: HealthScore[]
  services: ServiceInfo[]
  slos: SloInfo[]
  agents: AgentInfo[]
}

// ─── GET /api/report: must match backend models/report.py ───

/** An SLO over the Report's range: met or missed its target, or not counted (warming_up, no_data). */
export type ReportSloResult = 'met' | 'missed' | 'warming_up' | 'no_data'
/** One UTC day's status by the status bars' slice rule (never replaced by warming_up). */
export type ReportDayStatus = 'healthy' | 'at_risk' | 'breached' | 'no_data'
/** When several apply, the first in this order wins. */
export type ReportNoteCode =
  | 'alert_firing' // still warming up, and a burn alert is firing now
  | 'first_span_after_range' // the service's first span is after `to`; at = first_seen
  | 'needs_operation' // a latency SLO saved on a whole service: not measured, however much traffic it sees
  | 'no_requests_since' // no requests in the range; at = the last request before `from`, or null
  | 'target_changed' // at = the first edit; previous_target = the target at `from`
  | 'window_changed' // only the window changed
  | 'first_span' // the service was first seen inside the range; at = first_seen
  | 'no_requests_after' // the last request in the range was 24 h or more before `to`
  | 'created_in_range' // at = created_at

/** Why an SLO's row reads as it does; the UI writes the words. Times are UTC. */
export interface ReportNote {
  code: ReportNoteCode
  at: string | null
  /** target_changed only; missing for agent edits recorded before it was kept. */
  previous_target?: number
  previous_objective?: number
  /** target_changed (when the window changed too) and window_changed only. */
  previous_window_days?: number
}

/** One UTC day of an SLO: its real status, and whether it was in the SLO's first 24 h of history. */
export interface ReportDay {
  status: ReportDayStatus
  warming_up: boolean
}

/** One SLO over the range (its measured span: [max(from, covered_from), to)), plus its status now. */
export interface ReportSlo {
  slo_id: string
  service: string
  /** null: a service-wide SLO. */
  operation: string | null
  type: 'availability' | 'latency'
  /** Today's target: availability a fraction (0.999), latency ms. */
  target: number
  objective: number
  threshold_ms: number | null
  statement: string
  statement_short: string
  window_days: number
  created_at: string
  result: ReportSloResult
  /** Over the measured span, correction windows removed. */
  requests: number
  /** Availability only. */
  errors: number | null
  /** What counted against it, correction windows removed. */
  bad: number | null
  /** 1 - bad/requests, 0-1, over the range: availability, or the share under the threshold. */
  sli: number | null
  /** The saved budget's share of good requests over the SLO's own window, as of now: the figure on its page. */
  sli_now?: number | null
  /** Latency only: over the range, from the merged histogram. */
  p99_ms: number | null
  /** The share of the window budget at `to` that bad requests in the range spent (can exceed 1). */
  budget_used_in_range: number | null
  /** The saved budget over the SLO's own window, now. */
  budget_left_now: number | null
  /** Where that budget's history starts when it's inside the window: it covers this time to now. Null: the whole window, or no budget now. */
  budget_covered_from?: string | null
  /** Null on a removed SLO's row: it has no status now. */
  status_now: SloStatusCode | null
  /** Set when the SLO was removed after `from`: its counts stop at the last whole hour before this. */
  removed_at: string | null
  status_since: string | null
  status_reason: SloStatusReason | null
  burn_rate_now: number | null
  /** A latency SLO saved on a whole service: not measured, however much traffic it sees. */
  unmeasurable_reason?: 'needs_operation' | null
  /** Latency only: the saved budget's last-hour p99. */
  p99_ms_now: number | null
  warming_up_until: string | null
  /** Now: the last request, when it was 24 h or more ago. */
  quiet_since: string | null
  /** Now: its operation served nothing for 24 h or more while its other spans went on. */
  stopped_serving?: boolean
  /** With stopped_serving: the end of the last hour it served, the store's hours being read whole; null when the store can't say. */
  last_served?: string | null
  /** Aligned with ReportResponse.days. */
  days: ReportDay[]
  note: ReportNote | null
}

/** A service's SLOs in the range by result (SLOs created before `to`); all four keys always. */
export interface ReportSloResults {
  met: number
  missed: number
  warming_up: number
  no_data: number
}

/**
 * A service's row: its summary over the range as GET /api/services serves it, minus the health
 * score, plus first_seen, quiet_since and slo_results. status, status_since and slo_counts are now.
 */
export interface ReportService {
  name: string
  status: ServiceStatus
  status_since: string | null
  from: string
  to: string
  window: string | null
  requests_per_second: number | null
  error_rate: number | null
  p50_ms: number | null
  p99_ms: number | null
  slo_counts: Partial<Record<SloStatus, number>>
  pending_proposals: number
  first_seen: string | null
  last_seen: string | null
  quiet_since: string | null
  slo_results: ReportSloResults
}

export interface ReportSummary {
  /** = met + missed + not_counted.length */
  slos: number
  met: number
  missed: number
  not_counted: { slo_id: string; reason: 'warming_up' | 'no_data' }[]
  services: number
  /** Now: every proposal waiting. */
  pending_proposals: number
  /** The same proposals by service, operation and type; the counts add up to pending_proposals. */
  pending_proposal_subjects: { service: string; operation: string; type: 'availability' | 'latency'; count: number }[]
  /** Now: agent requests waiting. */
  pending_approvals: number
  /** Proposals made in the range, by their status now (made = the sum). */
  proposals: { made: number; accepted: number; waiting: number; snoozed: number; dismissed: number }
}

/**
 * GET /api/report. `slos` come missed first, then not counted (warming_up, then no_data), then met,
 * each group by service, then operation; `services` by status, worst first, then name.
 */
export interface ReportResponse {
  from: string
  to: string
  /** The telemetry store's history start when it falls inside the range, else null. */
  covered_from: string | null
  /** The UTC calendar days the range touches, YYYY-MM-DD. */
  days: string[]
  summary: ReportSummary
  slos: ReportSlo[]
  services: ReportService[]
}

// ─── GET /api/audit/summary: must match backend models/audit.py ───

/** What one actor did in the range under one action label. */
export interface AuditSummaryGroup {
  actor_kind: AuditActorKind
  /** An agent id, or a person's username. */
  actor: string
  /** "SLO agent", "AgentTel", a username, "Someone". */
  actor_label: string
  /** English and singular ("Proposed an SLO"; "Would have proposed an SLO" for a group of skipped
   *  rows, which never mixes with actions taken): key sentences on action_types, not on this. */
  action_label: string
  /** The action types merged under the label. */
  action_types: string[]
  /**
   * The SLO agent's latency proposals still waiting for hours with requests at the range's end ("Waiting to
   * propose a latency SLO"), grouped apart from the skips of the same type: key their sentence on this. A wait
   * isn't gated by policy, so the ones only recorded under record-only are here too, in outcomes.skipped.
   */
  latency_wait?: boolean
  /**
   * The same for its availability proposals still waiting for their requests to settle a target at the range's end
   * ("Waiting to propose an availability SLO").
   */
  availability_wait?: boolean
  routine: boolean
  /** executed + failed + denied (never skipped) */
  count: number
  /** skipped: actions an agent set to record-only only recorded (not in count). */
  outcomes: { executed: number; failed: number; denied: number; skipped?: number }
  /** Requests created in the range, by their status now; asked = approved + rejected + waiting_now + closed. */
  approvals: { asked: number; approved: number; rejected: number; waiting_now: number; closed: number }
  /** Up to 5, most frequent first. */
  subjects: { service: string; operation: string | null }[]
  subjects_total: number
}

export interface AuditSummaryMeta {
  from: string
  to: string
  /** Routine actions not returned as groups (0 with include_routine). */
  routine_left_out: number
  /** Every registered agent, in display order. */
  agents: { actor: string; actor_label: string; running: boolean }[]
  timestamp?: string
  request_id?: string
}

/** GET /api/audit/summary. */
export interface AuditSummary {
  data: AuditSummaryGroup[]
  meta: AuditSummaryMeta
}


export interface BusinessValueSettings {
  services: Record<string, { revenuePerTransaction: number; costPerMinuteDowntime: number }>
  defaultRevenuePerTransaction: number
  defaultCostPerMinuteDowntime: number
}

export interface ServiceReadiness {
  service_name: string
  readiness_pct: number
  has_telemetry: boolean
  has_baseline: boolean
  has_slos: boolean
  has_alerts: boolean
}

export interface DigestPreview {
  subject: string
  body_html: string
  body_text: string
}

/** How a deploy was recorded: POST /api/deployments, a new service.version on spans, or an AgentTel deploy log. */
export type DeploymentSource = 'api' | 'detected' | 'log'

/** A deploy (GET /api/deployments, newest first). Mirrors backend models/deployment.py. */
export interface Deployment {
  id: string
  service: string
  version: string
  /** The version it replaced, when known. */
  previous_version?: string | null
  environment?: string | null
  /** ISO 8601, UTC. */
  deployed_at: string
  source: DeploymentSource
}

export interface ListDeploymentsParams {
  service?: string
  /** ISO 8601, `now` or `now-<n><m|h|d>`; default 7 days before `to`. */
  from?: string
  /** ISO 8601, `now` or `now-<n><m|h|d>`; default now. */
  to?: string
  /** 1-500, default 100. */
  limit?: number
}

export interface AggregatedInsight {
  agent_id: string
  agent_name: string
  service_name: string
  summary: string
  severity?: string
  timestamp: string
}

export interface NotificationInboxItem {
  id: string
  type: 'incident' | 'approval' | 'slo_alert' | 'agent_action' | 'agent_error' | 'system'
  title: string
  body: string
  severity: 'critical' | 'high' | 'medium' | 'low' | 'info'
  link: string
  read: boolean
  created_at: string
}

export interface UserPreferences {
  density: 'comfortable' | 'compact'
  timezone: string
  date_format: 'relative' | 'absolute' | 'iso'
}

export interface LlmBudget {
  monthly_budget_usd: number
  alert_threshold_pct: number
}

export interface LlmServiceCost {
  service_name: string
  call_count: number
  total_tokens: number
  total_cost_usd: number
}

export interface LlmRecommendation {
  id?: string
  type: string
  title?: string
  description?: string
  reason?: string
  agent_id?: string
  model?: string
  estimated_savings_usd?: number
  estimated_savings_pct?: number
  priority?: string
}

export interface SpanDetail {
  span_id: string
  trace_id: string
  parent_span_id: string | null
  service_name: string
  operation_name: string
  span_kind: string
  status_code: number
  start_time: string
  end_time: string
  duration_ms: number
  self_time_ms: number
  child_time_ms: number
  attributes: Record<string, unknown>
  /** time is ISO 8601 in UTC, or '' when the event had no time. */
  events: { name: string; time: string; attributes: Record<string, unknown> }[]
  resource_attributes: Record<string, unknown>
  links: { trace_id: string; span_id: string; attributes: Record<string, unknown> }[]
}

// ─── SLO Agent types ───

export interface StatusSegment {
  start: string
  end: string
  status: 'healthy' | 'at_risk' | 'breached' | 'no_data'
  avg_sli: number | null
}

export interface StatusHistorySummary {
  healthy_pct: number
  at_risk_pct: number
  breached_pct: number
  no_data_pct: number
  /** The part of the range before `covered_from`: deleted history, not time without requests. */
  not_held_pct: number
  /** Old names for at_risk_pct and breached_pct, kept for one release. */
  warning_pct: number
  critical_pct: number
}

export interface StatusHistoryResponse {
  slo_id: string
  period_start: string
  period_end: string
  /** Set when the store holds only part of the range: older time is in no segment. */
  covered_from: string | null
  segments: StatusSegment[]
  summary: StatusHistorySummary
}

export interface CorrectionWindowInfo {
  id: string
  slo_id: string
  start: string
  end: string
  reason: string
  created_by: string
  created_at: string
}

export interface CorrectionWindowCreateBody {
  start: string
  end: string
  reason: string
}

export interface CompositeChildSli {
  slo_id: string
  weight: number
  label: string
}

export interface CompositeSloDef {
  id: string
  name: string
  service_name: string
  description: string
  child_slis: CompositeChildSli[]
  window_days: number
  created_at: string
  created_by: string
}

export interface ChildBudgetEntry {
  slo_id: string
  weight: number
  budget_remaining: number
  burn_rate: number | null
}

export interface CompositeBudgetInfo {
  composite_slo_id: string
  weighted_budget_remaining: number
  worst_child_budget: number
  child_budgets: ChildBudgetEntry[]
}

export interface SloTargetUpdateBody {
  target: number
  /** Latency only; left out keeps what's saved. */
  objective?: number
  reason: string
  window_days?: number
}

export interface TargetEditResponse {
  slo: SloInfo
  previous_target: number
  previous_objective: number
}

export interface TargetAdjustmentInsight {
  slo_id: string
  service: string
  operation: string
  slo_type: string
  current_target: number
  recommended_target: number
  direction: 'tighten' | 'loosen'
  reasoning: string
  confidence: number
  evidence: Record<string, unknown>
}

export interface SeasonalPatternInsight {
  service: string
  operation: string
  has_daily_pattern: boolean
  has_weekly_pattern: boolean
  daily_peak_hours_utc: number[] | null
  peak_error_rate_multiplier: number | null
  impact_description: string
  suggested_action: string
  reasoning: string
}

export interface GrowthTrendInsight {
  service: string
  operation: string
  is_growing: boolean
  growth_rate_pct_monthly: number
  current_throughput_rpm: number
  projected_throughput_rpm_30d: number
  latency_trend_ms_per_week: number | null
  impact_description: string
  confidence: number
}

export interface BaselineShiftInsight {
  service: string
  operation: string
  metric: string
  previous_avg: number
  current_avg: number
  change_pct: number
  direction: 'tighten' | 'loosen'
  reasoning: string
  detected_at: string
}

export interface SloInsightsResponseData {
  target_adjustments: TargetAdjustmentInsight[]
  seasonal_patterns: SeasonalPatternInsight[]
  growth_trends: GrowthTrendInsight[]
  baseline_shifts: BaselineShiftInsight[]
}

// ─── Topology Types ───

export interface TopologyNode {
  id: string
  name: string
  tier: string
  health_score: number | null
  /** A service's ServiceStatus (its summary); "unknown" for a node that sends no spans. */
  status: string
  status_since?: string | null
  /** The summary's numbers; error_rate and p99_latency_ms are 0 when requests_per_second is 0. */
  error_rate: number
  p99_latency_ms: number
  throughput_rpm: number
  requests_per_second?: number | null
  /** How many requests over the range, as the service summary has it. */
  requests?: number | null
  operations_count: number
  has_active_incident: boolean
  active_incident_id: string | null
  slo_count: number
  agent_coverage: string[]
  /** 'service', or for something that sends no spans: 'database', 'messaging' or 'external'. */
  kind?: 'service' | 'database' | 'messaging' | 'external'
}

export interface TopologyEdge {
  source: string
  target: string
  requests_per_second: number
  /** How many calls the measured window held; null when traces haven't shown the edge lately. */
  requests?: number | null
  error_rate: number
  p99_latency_ms: number
  p50_latency_ms: number
  has_regression: boolean
  /** Measured from traces in the last 10 minutes: the numbers above are measured, not declared. */
  seen: boolean
  /** Named by the SDK (agenttel.dependency.*). False: only ever seen in traces. */
  declared: boolean
  /** ISO time traces last showed a call on this edge; null if they never have. */
  last_seen: string | null
}

export interface TopologySummary {
  total_services: number
  total_connections: number
  /** The four *_count fields count the health score's bands. */
  critical_count: number
  degraded_count: number
  warning_count: number
  healthy_count: number
  avg_health: number
  /** Services by ServiceStatus, zeros left out. */
  status_counts?: Partial<Record<ServiceStatus, number>>
}

export interface TopologyData {
  nodes: TopologyNode[]
  edges: TopologyEdge[]
  summary: TopologySummary
}

// ─── v2: Error Budget Extended Types ───

/** POST /error-budget/what-if. Rates and budgets are fractions (0.01 = 1 %). */
export interface WhatIfScenarioResult {
  service: string
  /** The error rate today, of the service's tightest availability SLO. */
  current_error_rate: number | null
  /** The burn rate today, of the service's tightest availability SLO; null without requests in the last hour. */
  current_burn_rate: number | null
  assumed_error_rate: number
  current_budget_remaining: number
  current_zone: string
  projected_burn_rate: number
  /** Null when the budget never runs out at this rate. */
  projected_exhaustion_hours: number | null
  projected_exhaustion_days: number | null
  projected_exhaustion_date: string | null
  projected_zone: string
  projected_is_critical: boolean
  /** Null when there's no current rate to compare with. */
  burn_rate_delta: number | null
  summary: string
}

export interface ServiceForecastResult {
  service: string
  /** What runs out soonest, across the SLOs that can set a zone. */
  slo_id?: string | null
  slo_name?: string | null
  hours_to_exhaustion: number | null
  /** Null when nothing's firing. */
  best_case_hours: number | null
  worst_case_hours: number | null
  confidence: string
  /** Null without requests in the last hour. */
  burn_rate_current: number | null
  is_critical: boolean
}


