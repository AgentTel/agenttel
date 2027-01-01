/**
 * The channel form's rules, against the server's channel
 * secrets: it never returns a secret, only a mask, and it keeps a stored secret only
 * when the mask comes back unchanged, at the same place, to the same destination.
 *
 *   config_display ──▶ form (masks shown as they are)
 *   form ──▶ create: the full config · edit: a JSON Merge Patch (null removes a key)
 *   destination changed ──▶ every masked field is cleared and must be typed again
 *   PagerDuty's region changed ──▶ its masked key is cleared: the key would go to a new host
 *   422 {code, field} ──▶ the input that field names, or the top of the form
 */
import type { ChannelType, NotificationChannel } from '@/api/client'
import { formatWhen } from '@/lib/format'

/** The channel types the form adds and edits. */
export type ChannelKind = Extract<ChannelType, 'slack' | 'webhook' | 'email' | 'pagerduty'>

export interface KindInfo {
  label: string
  /** One line on the add card. */
  blurb: string
  /** The config key the dispatcher sends to; changing it needs the secrets again. */
  destination: 'webhook_url' | 'url' | 'address' | 'routing_key'
  destinationLabel: string
  destinationPlaceholder: string
  /** A line under the destination when nothing more pressing is there. */
  destinationHint?: string
  namePlaceholder: string
  /** Headers and a signing secret: webhooks only. */
  extras: boolean
  /** A service region (US or EU), saved as `region`: PagerDuty only. */
  region?: boolean
}

export const KINDS: Record<ChannelKind, KindInfo> = {
  slack: {
    label: 'Slack',
    blurb: 'An incoming-webhook URL for one channel.',
    destination: 'webhook_url',
    destinationLabel: 'Webhook URL',
    destinationPlaceholder: 'https://hooks.slack.com/services/…',
    namePlaceholder: '#team-alerts',
    extras: false,
  },
  webhook: {
    label: 'Webhook',
    blurb: 'Any HTTPS endpoint; we POST JSON.',
    destination: 'url',
    destinationLabel: 'Endpoint URL',
    destinationPlaceholder: 'https://',
    destinationHint: 'Your endpoint should finish its work before it answers.',
    namePlaceholder: 'Incident tool',
    extras: true,
  },
  email: {
    label: 'Email',
    blurb: 'Mail through this server’s SMTP settings.',
    destination: 'address',
    destinationLabel: 'Address',
    destinationPlaceholder: 'team@example.com',
    destinationHint: 'Up to 100 addresses, separated by commas.',
    namePlaceholder: 'On-call',
    extras: false,
  },
  pagerduty: {
    label: 'PagerDuty',
    blurb: 'Pages for burn-rate alerts, and resolves them when they clear.',
    destination: 'routing_key',
    destinationLabel: 'Integration key',
    destinationPlaceholder: 'From the service’s Events API v2 integration',
    namePlaceholder: 'Checkout on-call',
    extras: false,
    region: true,
  },
}

/** PagerDuty's service regions, as `region` saves them. Missing, null or "" is the US. */
export const PAGERDUTY_REGIONS = [
  { value: 'us', label: 'US' },
  { value: 'eu', label: 'EU' },
] as const

/** The host a PagerDuty region's events go to (never the key, which is where they land). */
const PAGERDUTY_HOSTS: Record<string, string> = { us: 'events.pagerduty.com', eu: 'events.eu.pagerduty.com' }

export const TYPE_LABEL: Record<string, string> = { slack: 'Slack', webhook: 'Webhook', email: 'Email', pagerduty: 'PagerDuty' }

export function isKind(type: string): type is ChannelKind {
  return type === 'slack' || type === 'webhook' || type === 'email' || type === 'pagerduty'
}

/**
 * The form can edit this channel. An email channel saved through the API with `to` or
 * `recipients` keeps them: the form's one Address field would send to a different list.
 */
export function canEdit(ch: Pick<NotificationChannel, 'channel_type' | 'config_display' | 'config'>): boolean {
  if (!isKind(ch.channel_type)) return false
  if (ch.channel_type !== 'email') return true
  const cfg = ch.config_display ?? ch.config ?? {}
  return cfg.to == null && cfg.recipients == null
}

/** "…", "…a1b2" or "hooks.slack.com/…a1b2": a mask the server showed, never a real value. */
export function looksLikeMask(value: unknown): value is string {
  return typeof value === 'string' && /^(?:[^\s/]+\/)?…\S{0,4}$/.test(value.trim())
}

export interface HeaderRow {
  /** React's key; stable while the row is edited. */
  id: string
  name: string
  value: string
  /** As the server showed it, for an existing header: a mask keeps its secret only here. */
  initialName?: string
  initialValue?: string
}

export interface ChannelFormState {
  name: string
  destination: string
  secret: string
  headers: HeaderRow[]
  /** PagerDuty's service region ("us", "eu", or an older row's value as saved); absent for other kinds. */
  region?: string
}

let rowSeq = 0
export function newRow(name = '', value = ''): HeaderRow {
  rowSeq += 1
  return { id: `h${rowSeq}`, name, value }
}

function text(value: unknown): string {
  return typeof value === 'string' ? value : value == null ? '' : String(value)
}

/** The display name: the config's name, else Slack's channel, else the type. */
export function channelName(ch: Pick<NotificationChannel, 'channel_type' | 'config_display' | 'config'>): string {
  const cfg = ch.config_display ?? ch.config ?? {}
  return text(cfg.name) || text(cfg.channel) || TYPE_LABEL[ch.channel_type] || ch.channel_type
}

/**
 * Where a channel sends, as the server shows it (masked): "hooks.slack.com/…a1b2". PagerDuty
 * shows the host its region sends to, not its key; a region it can't use, or no key saved, shows nothing.
 */
export function sendsTo(ch: Pick<NotificationChannel, 'channel_type' | 'config_display' | 'config'>): string {
  const cfg = ch.config_display ?? ch.config ?? {}
  if (ch.channel_type === 'pagerduty') return text(cfg.routing_key) ? PAGERDUTY_HOSTS[text(cfg.region) || 'us'] ?? '' : ''
  const value = ch.channel_type === 'email'
    ? cfg.address ?? cfg.to ?? cfg.recipients
    : isKind(ch.channel_type) ? cfg[KINDS[ch.channel_type].destination] : cfg.url
  return Array.isArray(value) ? value.map(text).join(', ') : text(value)
}

export function emptyForm(): ChannelFormState {
  return { name: '', destination: '', secret: '', headers: [] }
}

/** The form for an existing channel: every value as config_display shows it. */
export function formFromChannel(ch: NotificationChannel, kind: ChannelKind): ChannelFormState {
  const cfg = ch.config_display ?? ch.config ?? {}
  const headers = cfg.headers && typeof cfg.headers === 'object' && !Array.isArray(cfg.headers)
    ? Object.entries(cfg.headers as Record<string, unknown>).map(([name, value]) => ({
      ...newRow(name, text(value)),
      initialName: name,
      initialValue: text(value),
    }))
    : []
  const form: ChannelFormState = {
    name: text(cfg.name),
    destination: text(cfg[KINDS[kind].destination]),
    secret: text(cfg.secret),
    headers,
  }
  if (KINDS[kind].region) form.region = text(cfg.region) || 'us'
  return form
}

/** The region differs from the saved one: a kept key would go to a new host. */
export function regionChanged(form: ChannelFormState, initial: ChannelFormState | null): boolean {
  return initial != null && (form.region ?? '') !== (initial.region ?? '')
}

/**
 * The form after the region is chosen. Moving away from the saved region clears a
 * masked key (the server won't send a kept key to a new host); moving back restores it.
 */
export function withRegion(form: ChannelFormState, region: string, initial: ChannelFormState | null): ChannelFormState {
  const next = { ...form, region }
  if (!initial || !looksLikeMask(initial.destination)) return next
  if (regionChanged(next, initial)) return looksLikeMask(form.destination) ? { ...next, destination: '' } : next
  return form.destination ? next : { ...next, destination: initial.destination }
}

/** The destination differs from the saved one: kept secrets would go somewhere new. */
export function destinationChanged(form: ChannelFormState, initial: ChannelFormState | null): boolean {
  return initial != null && form.destination.trim() !== initial.destination.trim()
}

/**
 * The form after the destination is typed. Moving away from the saved destination
 * clears every masked value (the server won't send a kept secret somewhere new);
 * moving back restores the masks still empty.
 */
export function withDestination(form: ChannelFormState, value: string, initial: ChannelFormState | null): ChannelFormState {
  const next = { ...form, destination: value }
  if (!initial) return next
  if (destinationChanged(next, initial)) {
    return {
      ...next,
      secret: looksLikeMask(form.secret) ? '' : form.secret,
      headers: form.headers.map(h => (looksLikeMask(h.value) ? { ...h, value: '' } : h)),
    }
  }
  return {
    ...next,
    secret: form.secret || (looksLikeMask(initial.secret) ? initial.secret : ''),
    headers: form.headers.map(h =>
      !h.value && looksLikeMask(h.initialValue) && h.name === h.initialName ? { ...h, value: h.initialValue! } : h),
  }
}

/** A header renamed while its value is still a mask: the value has to be typed again. */
export function withHeaderName(row: HeaderRow, name: string): HeaderRow {
  if (looksLikeMask(row.value) && name !== row.initialName) return { ...row, name, value: '' }
  if (!row.value && name === row.initialName && looksLikeMask(row.initialValue)) return { ...row, name, value: row.initialValue! }
  return { ...row, name }
}

/**
 * Fields that were masked and are now empty because the destination or the name changed,
 * and a masked destination (PagerDuty's key) emptied because the region changed.
 */
export function mustRetype(
  form: ChannelFormState,
  initial: ChannelFormState | null,
): { secret: boolean; headers: Set<string>; destination: boolean } {
  const headers = new Set<string>()
  if (!initial) return { secret: false, headers, destination: false }
  const moved = destinationChanged(form, initial)
  for (const h of form.headers) {
    if (!h.value && looksLikeMask(h.initialValue) && (moved || h.name !== h.initialName)) headers.add(h.id)
  }
  return {
    secret: moved && looksLikeMask(initial.secret) && !form.secret,
    headers,
    destination: regionChanged(form, initial) && looksLikeMask(initial.destination) && !form.destination.trim(),
  }
}

/** What stops Save, in words; null when the form can be sent. */
export function formProblem(kind: ChannelKind, form: ChannelFormState, initial: ChannelFormState | null): string | null {
  if (!form.destination.trim()) return `Enter the ${KINDS[kind].destinationLabel.toLowerCase()}.`
  const retype = mustRetype(form, initial)
  if (retype.secret || retype.headers.size) return 'The destination changed: enter the secrets again.'
  const names = form.headers.map(h => h.name.trim().toLowerCase()).filter(Boolean)
  if (new Set(names).size !== names.length) return 'Each header name can appear once.'
  if (form.headers.some(h => !h.name.trim() && h.value.trim())) return 'Give each header a name.'
  return null
}

function headerMap(rows: HeaderRow[]): Record<string, string> {
  return Object.fromEntries(rows.filter(h => h.name.trim()).map(h => [h.name.trim(), h.value]))
}

/** POST's config: only what was filled in. */
export function createConfig(kind: ChannelKind, form: ChannelFormState): Record<string, unknown> {
  const config: Record<string, unknown> = { [KINDS[kind].destination]: form.destination.trim() }
  if (form.name.trim()) config.name = form.name.trim()
  if (KINDS[kind].extras) {
    const headers = headerMap(form.headers)
    if (Object.keys(headers).length) config.headers = headers
    if (form.secret) config.secret = form.secret
  }
  if (KINDS[kind].region) config.region = form.region || 'us'
  return config
}

/**
 * PATCH's config, a JSON Merge Patch: each field the form shows is sent, masks
 * unchanged (which keeps the stored secret), and null for what was emptied.
 */
export function editPatch(kind: ChannelKind, form: ChannelFormState, initial: ChannelFormState): Record<string, unknown> {
  const patch: Record<string, unknown> = {
    name: form.name.trim() || (initial.name ? null : undefined),
    [KINDS[kind].destination]: form.destination.trim(),
  }
  if (KINDS[kind].extras) {
    const headers = headerMap(form.headers)
    patch.headers = Object.keys(headers).length ? headers : initial.headers.length ? null : undefined
    patch.secret = form.secret || (initial.secret ? null : undefined)
  }
  if (KINDS[kind].region) patch.region = form.region || 'us'
  return Object.fromEntries(Object.entries(patch).filter(([, v]) => v !== undefined))
}

/** Where a 422's field path belongs in the form; null puts the message at the top. */
export type FieldSlot =
  | { kind: 'name' }
  | { kind: 'destination' }
  | { kind: 'secret' }
  | { kind: 'headers' }
  | { kind: 'header'; id: string }
  | { kind: 'region' }

export function slotOf(field: string | null, kind: ChannelKind, form: ChannelFormState): FieldSlot | null {
  if (!field) return null
  if (field === 'name') return { kind: 'name' }
  if (field === KINDS[kind].destination) return { kind: 'destination' }
  if (field === 'secret') return { kind: 'secret' }
  if (field === 'region' && KINDS[kind].region) return { kind: 'region' }
  if (field === 'headers') return { kind: 'headers' }
  const index = /^headers\[(\d+)\]/.exec(field)
  if (index) {
    const row = form.headers.filter(h => h.name.trim())[Number(index[1])]
    return row ? { kind: 'header', id: row.id } : { kind: 'headers' }
  }
  const named = /^headers\.(.+)$/.exec(field)
  if (named) {
    const row = form.headers.find(h => h.name.trim().toLowerCase() === named[1]!.toLowerCase())
    return row ? { kind: 'header', id: row.id } : { kind: 'headers' }
  }
  return null
}

/** A test run this visit: the server's sentence for it, and when. */
export interface SessionTest {
  delivered: boolean
  message: string
  at: string
  /** The proxy gave up waiting (a 504) while the try runs on: the stored status will say. */
  stillTrying?: boolean
  /** The stored last_test_at from before this test. Any other value is the answer: no clocks compared. */
  previousAt?: string | null
}

/** The server gives one try about 9 minutes, so past 10 the result isn't coming. */
export const STILL_TRYING_LIMIT_MS = 600_000

/**
 * The visit's tests once the list has moved on: a still-trying test the server has
 * answered gives way to the stored status, and one past the limit says so. The same
 * object when nothing changed.
 */
export function settledTests(
  tests: Record<string, SessionTest>,
  channels: Pick<NotificationChannel, 'id' | 'last_test_at'>[],
  now: number,
): Record<string, SessionTest> {
  let next = tests
  for (const ch of channels) {
    const t = tests[ch.id]
    if (!t?.stillTrying) continue
    if ((ch.last_test_at ?? null) !== (t.previousAt ?? null)) {
      next = { ...next }
      delete next[ch.id]
    } else if (now - new Date(t.at).getTime() >= STILL_TRYING_LIMIT_MS) {
      next = { ...next, [ch.id]: { delivered: false, message: 'No result came back. Send another test to check.', at: t.at } }
    }
  }
  return next
}

/** The Last test cell: ``text`` is all it says; with a time, that is ``${said} · ${when}``. */
export interface LastTest {
  text: string
  failed: boolean
  said?: string
  when?: string
}

function saidAt(said: string, at: string, failed: boolean): LastTest {
  const when = formatWhen(at)
  return { text: `${said} · ${when}`, failed, said, when }
}

/**
 * What the Last test cell says: this visit's result in the server's words, else
 * "still trying" until the stored status catches up, else the stored status ("Delivered · 2 h ago · 09:15"), else "Not tested yet". A failure
 * stands out by weight, never by colour.
 */
export function lastTest(
  ch: Pick<NotificationChannel, 'last_test_status' | 'last_test_at'>,
  session: SessionTest | undefined,
): LastTest {
  const answered = session?.stillTrying && (ch.last_test_at ?? null) !== (session.previousAt ?? null)
  if (session?.stillTrying && !answered) return { text: session.message, failed: false }
  if (session && !session.stillTrying) return saidAt(session.message, session.at, !session.delivered)
  if (ch.last_test_status && ch.last_test_at) {
    const failed = ch.last_test_status === 'failed'
    return saidAt(failed ? 'Failed' : 'Delivered', ch.last_test_at, failed)
  }
  return { text: 'Not tested yet', failed: false }
}
