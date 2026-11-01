import { useEffect, useId, useState, type FormEvent, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { createColumnHelper } from '@tanstack/react-table'
import { AccessError, FieldError, ResponseError, api, type NotificationChannel } from '@/api/client'
import { useMe } from '@/hooks/useMe'
import { cn } from '@/lib/utils'
import { Button, Card, DataTable, EmptyState, Pill, toastDone, toastFailed, toastRefused } from '@/ui'
import {
  KINDS,
  STILL_TRYING_LIMIT_MS,
  TYPE_LABEL,
  canEdit,
  channelName,
  createConfig,
  destinationChanged,
  editPatch,
  emptyForm,
  formFromChannel,
  formProblem,
  lastTest,
  looksLikeMask,
  mustRetype,
  newRow,
  sendsTo,
  settledTests,
  slotOf,
  withDestination,
  withHeaderName,
  type ChannelFormState,
  type ChannelKind,
  type FieldSlot,
  type SessionTest,
} from './channelForm'

const INPUT = 'h-control w-full rounded-lg border border-line-strong bg-surface px-2.5 text-[13px] text-text placeholder:text-text-3'
const QUERY_KEY = ['notifications', 'channels']
/** While a test runs on past the proxy, the stored result is read this often. */
const STILL_TRYING_POLL_MS = 15_000

function refused(err: unknown, what: string) {
  if (err instanceof AccessError) toastRefused(err.code, err.message)
  else toastFailed(what, err instanceof Error ? err.message : undefined)
}

/**
 * Settings → Notifications (mock 6): where agents reach a person. Each channel can
 * be tested before the first real alert; secrets show only as masks, and the form
 * never sends a kept secret somewhere new. Adding email waits for SMTP on the server;
 * a channel with its own mail server still lists and tests.
 */
export function NotificationsSection() {
  const queryClient = useQueryClient()
  const [form, setForm] = useState<{ kind: ChannelKind; channel?: NotificationChannel } | null>(null)
  const [tests, setTests] = useState<Record<string, SessionTest>>({})
  const [confirming, setConfirming] = useState<string | null>(null)
  const channels = useQuery({
    queryKey: QUERY_KEY,
    queryFn: api.listChannels,
    refetchInterval: () => (Object.values(tests).some(t => t.stillTrying) ? STILL_TRYING_POLL_MS : false),
  })
  const capabilities = useQuery({ queryKey: ['notifications', 'capabilities'], queryFn: api.getNotificationCapabilities })
  const emailAvailable = capabilities.data?.email_available === true
  const me = useMe()

  // A still-trying test ends when the channel answers, or at the limit
  useEffect(() => {
    const list = channels.data ?? []
    const settled = settledTests(tests, list, Date.now())
    if (settled !== tests) {
      setTests(settled)
      return
    }
    const ends = Object.values(tests).filter(t => t.stillTrying).map(t => new Date(t.at).getTime() + STILL_TRYING_LIMIT_MS)
    if (!ends.length) return
    const timer = setTimeout(() => setTests(t => settledTests(t, channels.data ?? [], Date.now())), Math.max(Math.min(...ends) - Date.now(), 0))
    return () => clearTimeout(timer)
  }, [tests, channels.data])

  const test = useMutation({
    mutationFn: (ch: NotificationChannel) => api.testNotificationChannel(ch.id),
    onSuccess: (result, ch) => {
      setTests(t => ({ ...t, [ch.id]: { ...result, at: new Date().toISOString() } }))
      // The server keeps the last test too: refresh the list so it agrees after a reload
      void queryClient.invalidateQueries({ queryKey: QUERY_KEY })
      if (result.delivered) toastDone(`Test sent to ${channelName(ch)}`, { detail: result.message })
      else toastFailed(`The test didn’t reach ${channelName(ch)}`, result.message)
    },
    onError: (err, ch) => {
      // An email try can outlast the proxy: it goes on, and the channel will say how it went
      if (err instanceof ResponseError && err.status === 504) {
        setTests(t => ({
          ...t,
          [ch.id]: {
            delivered: false,
            stillTrying: true,
            message: 'Still trying. The result shows here when it finishes.',
            at: new Date().toISOString(),
            previousAt: ch.last_test_at ?? null,
          },
        }))
        void queryClient.invalidateQueries({ queryKey: QUERY_KEY })
        return
      }
      refused(err, 'Couldn’t send the test')
    },
  })

  const remove = useMutation({
    mutationFn: (ch: NotificationChannel) => api.deleteChannel(ch.id),
    onSuccess: (_, ch) => {
      setConfirming(null)
      toastDone(`Removed ${channelName(ch)}`)
      void queryClient.invalidateQueries({ queryKey: QUERY_KEY })
    },
    onError: err => refused(err, 'Couldn’t remove the channel'),
  })

  // In-app is the bell, not a channel (mock 6)
  const list = (channels.data ?? []).filter(ch => ch.channel_type !== 'in_app')
  const col = createColumnHelper<NotificationChannel>()
  const columns = [
    col.display({
      id: 'channel',
      header: 'Channel',
      meta: { primary: true },
      cell: ({ row }) => (
        <span>
          <span className="font-medium">{channelName(row.original)}</span>
          <span className="text-text-3"> · {TYPE_LABEL[row.original.channel_type] ?? row.original.channel_type}</span>
          {!row.original.enabled && <Pill tone="nodata" dot="none" className="ml-1.5">Off</Pill>}
        </span>
      ),
    }),
    col.display({
      id: 'to',
      header: 'Sends to',
      meta: { label: 'Sends to', wide: true },
      cell: ({ row }) => {
        const to = sendsTo(row.original)
        return to ? <span className="font-mono text-xs text-text-2">{to}</span> : <span className="text-text-3">—</span>
      },
    }),
    col.display({
      id: 'test',
      header: 'Last test',
      meta: { label: 'Last test', wide: true },
      cell: ({ row }) => {
        const t = lastTest(row.original, tests[row.original.id])
        return (
          <span className={cn('block whitespace-normal py-1 text-xs leading-snug', t.failed ? 'font-medium text-text' : 'text-text-2')}>
            {t.text}
          </span>
        )
      },
    }),
    col.display({
      id: 'actions',
      header: () => <span className="sr-only">Actions</span>,
      meta: { align: 'right', label: '', fullRow: true },
      cell: ({ row }) => {
        const ch = row.original
        if (confirming === ch.id) {
          return (
            <span className="inline-flex items-center gap-1.5">
              <Button size="sm" variant="danger" write="admin" disabled={remove.isPending} onClick={() => remove.mutate(ch)}>
                Remove {channelName(ch)}
              </Button>
              <Button size="sm" variant="ghost" onClick={() => setConfirming(null)}>Cancel</Button>
            </span>
          )
        }
        return (
          <span className="inline-flex items-center gap-1.5">
            <Button size="sm" write="admin" disabled={test.isPending && test.variables?.id === ch.id} onClick={() => test.mutate(ch)}>
              {test.isPending && test.variables?.id === ch.id ? 'Sending…' : 'Send test'}
            </Button>
            {canEdit(ch) && (
              <Button size="sm" variant="ghost" write="admin" onClick={() => setForm({ kind: ch.channel_type as ChannelKind, channel: ch })}>
                Edit
              </Button>
            )}
            <Button size="sm" variant="ghost" write="admin" onClick={() => setConfirming(ch.id)}>Remove</Button>
          </span>
        )
      },
    }),
  ]

  return (
    <div className="space-y-4">
      <p className="text-[13px] text-text-2">
        Where agents reach a person. Send a test to check a channel before the first real alert.
      </p>

      {channels.isPending ? (
        <p role="status" className="py-6 text-center text-[13px] text-text-3">Loading the channels…</p>
      ) : channels.isError ? (
        <EmptyState title="The channels didn’t load" action={<Button onClick={() => void channels.refetch()}>Try again</Button>} />
      ) : list.length ? (
        <DataTable data={list} columns={columns} getRowId={ch => ch.id} label="Notification channels" />
      ) : (
        <EmptyState title="No channels yet">Agents only reach you inside AgentTel until you add one.</EmptyState>
      )}

      {form ? (
        <ChannelForm
          key={form.channel?.id ?? form.kind}
          kind={form.kind}
          channel={form.channel}
          onDone={saved => {
            setForm(null)
            void queryClient.invalidateQueries({ queryKey: QUERY_KEY })
            if (saved) toastDone(form.channel ? `Saved ${channelName(saved)}` : `Added ${channelName(saved)}. Send a test to check it.`)
          }}
        />
      ) : (
        <section className="grid gap-2">
          <h2 className="text-[15px] font-semibold text-text">Add a channel</h2>
          <div className="grid gap-2.5 sm:grid-cols-3">
            {(Object.keys(KINDS) as ChannelKind[]).filter(kind => kind !== 'email' || emailAvailable).map(kind => (
              <Button
                key={kind}
                write="admin"
                onClick={() => setForm({ kind })}
                className="!h-auto !flex-col !items-start !justify-start gap-1 !whitespace-normal rounded-token !px-3.5 py-3 text-left"
              >
                <b className="font-semibold">{KINDS[kind].label}</b>
                <span className="text-[12.5px] font-normal text-text-2">{KINDS[kind].blurb}</span>
              </Button>
            ))}
            {!emailAvailable && (
              <div aria-disabled="true" className="grid gap-1 rounded-token border border-line bg-surface px-3.5 py-3 text-[13px] opacity-75">
                <b className="font-semibold">Email</b>
                <span className="text-[12.5px] text-text-2">
                  {me.data?.is_platform_admin ? 'Needs SMTP on the server: set SMTP_HOST and SMTP_PORT.' : 'Email isn’t available on this install.'}
                </span>
              </div>
            )}
          </div>
        </section>
      )}
    </div>
  )
}

function ChannelForm({ kind, channel, onDone }: {
  kind: ChannelKind
  channel?: NotificationChannel
  onDone: (saved?: NotificationChannel) => void
}) {
  const info = KINDS[kind]
  const [initial] = useState<ChannelFormState | null>(() => (channel ? formFromChannel(channel, kind) : null))
  const [form, setForm] = useState<ChannelFormState>(() => initial ?? emptyForm())
  const [errors, setErrors] = useState<{ slot: FieldSlot | null; message: string }[]>([])
  const [tried, setTried] = useState(false)
  const base = useId()
  const retype = mustRetype(form, initial)
  const moved = destinationChanged(form, initial)
  const problem = formProblem(kind, form, initial)

  const save = useMutation({
    mutationFn: () => channel
      ? api.updateChannel(channel.id, { config: editPatch(kind, form, initial!) })
      : api.createChannel({ channel_type: kind, enabled: true, config: createConfig(kind, form) }),
    onSuccess: saved => onDone(saved),
    onError: err => {
      if (err instanceof FieldError) setErrors([{ slot: slotOf(err.field, kind, form), message: err.message }])
      else if (err instanceof AccessError) toastRefused(err.code, err.message)
      else setErrors([{ slot: null, message: err instanceof Error ? err.message : 'The channel wasn’t saved.' }])
    },
  })

  const errorFor = (match: (slot: FieldSlot) => boolean) => errors.find(e => e.slot && match(e.slot))?.message
  const topError = errors.find(e => !e.slot)?.message
  const clearErrors = () => errors.length && setErrors([])

  const submit = (e: FormEvent) => {
    e.preventDefault()
    setTried(true)
    if (problem) return
    save.mutate()
  }

  const maskedHint = 'Saved, shown by its last characters. Leave it to keep it, or type a new one.'
  const retypeHint = 'The destination changed: enter it again, so it isn’t sent somewhere new.'

  return (
    <Card padding="none">
      <form onSubmit={submit} aria-label={channel ? `Edit ${channelName(channel)}` : `Add a ${info.label} channel`} noValidate>
        <div className="border-b border-line px-4 py-2.5">
          <h2 className="text-sm font-semibold text-text">{channel ? `Edit ${channelName(channel)}` : `Add a ${info.label} channel`}</h2>
        </div>
        <div className="grid max-w-[600px] gap-3.5 px-4 py-3.5">
          {topError && <p role="alert" className="rounded-lg border border-line bg-surface-2 px-3 py-2 text-[13px] font-medium text-text">{topError}</p>}

          <Field id={`${base}-name`} label="Name" error={errorFor(s => s.kind === 'name')}>
            <input
              id={`${base}-name`}
              aria-describedby={`${base}-name-note`}
              value={form.name}
              placeholder={info.namePlaceholder}
              onChange={e => { clearErrors(); setForm(f => ({ ...f, name: e.target.value })) }}
              className={INPUT}
            />
          </Field>

          <Field
            id={`${base}-to`}
            label={info.destinationLabel}
            error={errorFor(s => s.kind === 'destination') ?? (tried && !form.destination.trim() ? `Enter the ${info.destinationLabel.toLowerCase()}.` : undefined)}
            hint={looksLikeMask(form.destination) ? 'Saved, shown by its host and last characters. Leave it to keep it, or paste a new one.' : retype.secret || retype.headers.size ? 'A new destination: the secrets below have to be entered again.' : info.destinationHint}
          >
            <input
              id={`${base}-to`}
              aria-describedby={`${base}-to-note`}
              value={form.destination}
              placeholder={info.destinationPlaceholder}
              autoComplete="off"
              spellCheck={false}
              onChange={e => { clearErrors(); setForm(f => withDestination(f, e.target.value, initial)) }}
              className={cn(INPUT, 'font-mono text-[12.5px]')}
            />
          </Field>

          {info.extras && (
            <>
              <fieldset className="grid gap-1.5">
                <legend className="mb-1 text-[13px] font-medium">Headers</legend>
                {errorFor(s => s.kind === 'headers') && <p role="alert" className="text-xs font-medium text-text">{errorFor(s => s.kind === 'headers')}</p>}
                {form.headers.map((h, i) => {
                  const err = errorFor(s => s.kind === 'header' && s.id === h.id)
                  const needs = retype.headers.has(h.id)
                  return (
                    <div key={h.id} className="grid gap-1">
                      <div className="grid grid-cols-[minmax(0,2fr)_minmax(0,3fr)_auto] gap-1.5">
                        <input
                          aria-label={`Header ${i + 1} name`}
                          value={h.name}
                          placeholder="Authorization"
                          onChange={e => { clearErrors(); setForm(f => ({ ...f, headers: f.headers.map(r => (r.id === h.id ? withHeaderName(r, e.target.value) : r)) })) }}
                          className={cn(INPUT, 'font-mono text-[12.5px]')}
                        />
                        <input
                          aria-label={`Header ${i + 1} value`}
                          aria-invalid={err || needs ? true : undefined}
                          value={h.value}
                          autoComplete="off"
                          spellCheck={false}
                          onChange={e => { clearErrors(); setForm(f => ({ ...f, headers: f.headers.map(r => (r.id === h.id ? { ...r, value: e.target.value } : r)) })) }}
                          className={cn(INPUT, 'font-mono text-[12.5px]', (err || needs) && 'border-text')}
                        />
                        <Button size="sm" variant="ghost" className="h-control" onClick={() => setForm(f => ({ ...f, headers: f.headers.filter(r => r.id !== h.id) }))}>
                          Remove
                        </Button>
                      </div>
                      {(err || needs || looksLikeMask(h.value)) && (
                        <p className={cn('text-xs', err ? 'font-medium text-text' : 'text-text-3')}>
                          {err ?? (needs ? (moved ? retypeHint : 'Enter the value again: it was kept under its old name.') : maskedHint)}
                        </p>
                      )}
                    </div>
                  )
                })}
                <div>
                  <Button size="sm" onClick={() => setForm(f => ({ ...f, headers: [...f.headers, newRow()] }))}>Add header</Button>
                </div>
              </fieldset>

              <Field
                id={`${base}-secret`}
                label="Signing secret"
                error={errorFor(s => s.kind === 'secret')}
                hint={retype.secret ? retypeHint : looksLikeMask(form.secret) ? maskedHint : 'Optional. Each request then carries X-AgentTel-Signature, an HMAC-SHA256 of its body.'}
                emphasise={retype.secret}
              >
                <input
                  id={`${base}-secret`}
                  aria-describedby={`${base}-secret-note`}
                  aria-invalid={retype.secret || undefined}
                  value={form.secret}
                  autoComplete="off"
                  spellCheck={false}
                  onChange={e => { clearErrors(); setForm(f => ({ ...f, secret: e.target.value })) }}
                  className={cn(INPUT, 'font-mono text-[12.5px]', retype.secret && 'border-text')}
                />
              </Field>
            </>
          )}
        </div>
        <div className="flex flex-wrap items-center gap-2 px-4 pb-3.5">
          <Button type="submit" variant="primary" write="admin" disabled={save.isPending}>
            {save.isPending ? 'Saving…' : channel ? 'Save' : `Add ${info.label} channel`}
          </Button>
          <Button variant="ghost" onClick={() => onDone()}>Cancel</Button>
          {tried && problem && <span role="alert" className="text-xs font-medium text-text">{problem}</span>}
        </div>
      </form>
    </Card>
  )
}

function Field({ id, label, hint, error, emphasise, children }: {
  id: string
  label: string
  hint?: string
  error?: string
  emphasise?: boolean
  children: ReactNode
}) {
  return (
    <div>
      <label htmlFor={id} className="mb-1 block text-[13px] font-medium">{label}</label>
      {children}
      {error ? (
        <p id={`${id}-note`} role="alert" className="mt-1 text-xs font-medium text-text">{error}</p>
      ) : hint ? (
        <p id={`${id}-note`} className={cn('mt-1 text-xs', emphasise ? 'font-medium text-text' : 'text-text-3')}>{hint}</p>
      ) : null}
    </div>
  )
}
