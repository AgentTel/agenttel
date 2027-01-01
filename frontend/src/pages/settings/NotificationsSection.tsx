import { createContext, useContext, useEffect, useId, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { createColumnHelper } from '@tanstack/react-table'
import { AccessError, FieldError, ResponseError, api, type NotificationChannel } from '@/api/client'
import { useMe } from '@/hooks/useMe'
import { cn } from '@/lib/utils'
import { Button, Card, DataTable, EmptyState, Pill, toastDone, toastFailed, toastRefused } from '@/ui'
import {
  KINDS,
  PAGERDUTY_REGIONS,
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
  withRegion,
  type ChannelFormState,
  type ChannelKind,
  type FieldSlot,
  type SessionTest,
} from './channelForm'

const INPUT = 'h-control w-full rounded-lg border border-line-strong bg-surface px-2.5 text-[13px] text-text placeholder:text-text-3'
const QUERY_KEY = ['notifications', 'channels']
/** While a test runs on past the proxy, the stored result is read this often. */
const STILL_TRYING_POLL_MS = 15_000

/** Where focus goes once the form closes: the saved row's Send test, or back to what opened the form. */
type FocusTo = { test: string } | { edit: string } | { add: ChannelKind }

/** What a PagerDuty row says before its Test goes: the test alert can page someone, whatever its severity. */
export const PAGERDUTY_TEST_NOTE = 'This sends PagerDuty a test alert and resolves it at once. It can page whoever is on call.'

/** Focuses a button as it mounts: one function, so a later render doesn't take the focus back. */
const focusOnMount = (el: HTMLButtonElement | null) => el?.focus()

/** A callback ref that keeps each mounted element in ``map`` under ``key``. */
function keep<K>(map: Map<K, HTMLButtonElement>, key: K) {
  return (el: HTMLButtonElement | null) => {
    if (el) map.set(key, el)
    else map.delete(key)
  }
}

/** What a row's cells read that the row itself doesn't carry: kept in context so the columns never change. */
interface RowState {
  tests: Record<string, SessionTest>
  confirming: string | null
  setConfirming: (id: string | null) => void
  /** The PagerDuty channel whose Test is waiting for a yes, if any. */
  askingTest: string | null
  setAskingTest: (id: string | null) => void
  /** Puts focus back on a row's Send test. */
  focusTest: (id: string) => void
  /** The channel whose test is being sent, if any. */
  sending: string | null
  removing: boolean
  onTest: (ch: NotificationChannel) => void
  onRemove: (ch: NotificationChannel) => void
  onEdit: (ch: NotificationChannel) => void
  testButtons: Map<string, HTMLButtonElement>
  editButtons: Map<string, HTMLButtonElement>
}

const Rows = createContext<RowState | null>(null)

function useRows(): RowState {
  const rows = useContext(Rows)
  if (!rows) throw new Error()
  return rows
}

function LastTestCell({ ch }: { ch: NotificationChannel }) {
  const t = lastTest(ch, useRows().tests[ch.id])
  return (
    <span className={cn('block whitespace-normal py-1 text-xs leading-snug', t.failed ? 'font-medium text-text' : 'text-text-2')}>
      {/* The time stays on one line, held to the word before it: "just now" never splits, and no line starts with its dot */}
      {t.when ? <>{t.said}<span className="whitespace-nowrap">{'\u00a0'}· {t.when}</span></> : t.text}
    </span>
  )
}

function RowActions({ ch }: { ch: NotificationChannel }) {
  const {
    confirming, setConfirming, askingTest, setAskingTest, focusTest, sending, removing, onTest, onRemove, onEdit,
    testButtons, editButtons,
  } = useRows()
  if (askingTest === ch.id) {
    const done = (send: boolean) => {
      setAskingTest(null)
      if (send) onTest(ch)
      focusTest(ch.id)
    }
    // Its own key: React would otherwise reuse these buttons as Edit and Remove, and the focus would stay on one
    return (
      <span key="asking-test" className="inline-flex flex-wrap items-center gap-1.5">
        <span id={`${ch.id}-test-note`} className="whitespace-normal text-xs text-text-2">{PAGERDUTY_TEST_NOTE}</span>
        <Button ref={focusOnMount} size="sm" write="admin" aria-describedby={`${ch.id}-test-note`} onClick={() => done(true)}>
          Send test alert
        </Button>
        <Button size="sm" variant="ghost" onClick={() => done(false)}>Cancel</Button>
      </span>
    )
  }
  if (confirming === ch.id) {
    return (
      <span className="inline-flex items-center gap-1.5">
        <Button size="sm" variant="danger" write="admin" disabled={removing} onClick={() => onRemove(ch)}>
          Remove {channelName(ch)}
        </Button>
        <Button size="sm" variant="ghost" onClick={() => setConfirming(null)}>Cancel</Button>
      </span>
    )
  }
  return (
    <span className="inline-flex items-center gap-1.5">
      {/* aria-disabled, not disabled, while it sends: a disabled button would drop keyboard focus */}
      <Button
        ref={keep(testButtons, ch.id)}
        size="sm"
        write="admin"
        aria-disabled={sending === ch.id || undefined}
        onClick={() => {
          if (sending === ch.id) return
          if (ch.channel_type === 'pagerduty') setAskingTest(ch.id)
          else onTest(ch)
        }}
      >
        {sending === ch.id ? 'Sending…' : 'Send test'}
      </Button>
      {canEdit(ch) && (
        <Button ref={keep(editButtons, ch.id)} size="sm" variant="ghost" write="admin" onClick={() => onEdit(ch)}>
          Edit
        </Button>
      )}
      <Button size="sm" variant="ghost" write="admin" onClick={() => setConfirming(ch.id)}>Remove</Button>
    </span>
  )
}

// Built once: a cell function that changed each render would remount its cell, and drop the focus in it.
// Every column but Last test fits its content, and Last test takes the rest of the row: what a test said wraps
// there, and no column moves for it
const col = createColumnHelper<NotificationChannel>()
const COLUMNS = [
  col.display({
    id: 'channel',
    header: 'Channel',
    meta: { primary: true, width: '1%' },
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
    meta: { label: 'Sends to', wide: true, width: '1%' },
    cell: ({ row }) => {
      const to = sendsTo(row.original)
      // Cut at a width, whole in its title: a long list of addresses never squeezes Last test
      return to
        ? <span title={to} className="block max-w-[14rem] truncate font-mono text-xs text-text-2">{to}</span>
        : <span className="text-text-3">—</span>
    },
  }),
  col.display({
    id: 'test',
    header: 'Last test',
    meta: { label: 'Last test', wide: true },
    cell: ({ row }) => <LastTestCell ch={row.original} />,
  }),
  col.display({
    id: 'actions',
    header: () => <span className="sr-only">Actions</span>,
    meta: { align: 'right', label: '', fullRow: true, width: '1%' },
    cell: ({ row }) => <RowActions ch={row.original} />,
  }),
]

function refused(err: unknown, what: string) {
  if (err instanceof AccessError) toastRefused(err.code, err.message)
  else toastFailed(what, err instanceof Error ? err.message : undefined)
}

/**
 * Settings → Notifications: where agents reach a person. Each channel can
 * be tested before the first real alert; secrets show only as masks, and the form
 * never sends a kept secret somewhere new. Adding email waits for SMTP on the server;
 * a channel with its own mail server still lists and tests.
 */
export function NotificationsSection() {
  const queryClient = useQueryClient()
  const [form, setForm] = useState<{ kind: ChannelKind; channel?: NotificationChannel } | null>(null)
  const [tests, setTests] = useState<Record<string, SessionTest>>({})
  const [confirming, setConfirming] = useState<string | null>(null)
  const [askingTest, setAskingTest] = useState<string | null>(null)
  const [focusTo, setFocusTo] = useState<FocusTo | null>(null)
  const [testButtons] = useState(() => new Map<string, HTMLButtonElement>())
  const [editButtons] = useState(() => new Map<string, HTMLButtonElement>())
  const [addCards] = useState(() => new Map<ChannelKind, HTMLButtonElement>())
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

  // The form closed: focus the saved row's Send test, else what opened the form. A row the list doesn't have yet is
  // waited for while the list loads, and given up once it settles without it
  useEffect(() => {
    if (!focusTo) return
    let target: HTMLButtonElement | undefined
    if ('test' in focusTo) {
      if (!(channels.data ?? []).some(ch => ch.id === focusTo.test)) {
        if (!channels.isFetching) setFocusTo(null)
        return
      }
      target = testButtons.get(focusTo.test)
    } else if ('edit' in focusTo) target = editButtons.get(focusTo.edit)
    else target = addCards.get(focusTo.add)
    // Only from the page body, where closing the form left it: focus put anywhere since stays there
    if (!document.activeElement || document.activeElement === document.body) target?.focus()
    setFocusTo(null)
  }, [focusTo, channels.data, channels.isFetching, testButtons, editButtons, addCards])

  // Opening a form ends any wait to focus a row
  const openForm = (next: { kind: ChannelKind; channel?: NotificationChannel }) => {
    setFocusTo(null)
    setForm(next)
  }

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

  // In-app is the bell, not a channel
  const list = (channels.data ?? []).filter(ch => ch.channel_type !== 'in_app')
  const rows: RowState = {
    tests,
    confirming,
    setConfirming,
    askingTest,
    setAskingTest,
    focusTest: id => setFocusTo({ test: id }),
    sending: test.isPending ? test.variables?.id ?? null : null,
    removing: remove.isPending,
    onTest: ch => test.mutate(ch),
    onRemove: ch => remove.mutate(ch),
    onEdit: ch => openForm({ kind: ch.channel_type as ChannelKind, channel: ch }),
    testButtons,
    editButtons,
  }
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
        <Rows.Provider value={rows}>
          <DataTable data={list} columns={COLUMNS} getRowId={ch => ch.id} label="Notification channels" />
        </Rows.Provider>
      ) : (
        <EmptyState title="No channels yet">Agents only reach you inside AgentTel until you add one.</EmptyState>
      )}

      {form ? (
        <ChannelForm
          key={form.channel?.id ?? form.kind}
          kind={form.kind}
          channel={form.channel}
          onDone={saved => {
            // The saved channel goes into the loaded list now, so its row, and the focus on it, come as the form closes
            if (saved && queryClient.getQueryState(QUERY_KEY)?.status === 'success') {
              queryClient.setQueryData<NotificationChannel[]>(QUERY_KEY, old => old && (
                old.some(ch => ch.id === saved.id) ? old.map(ch => (ch.id === saved.id ? saved : ch)) : [...old, saved]
              ))
            }
            setForm(null)
            setFocusTo(saved ? { test: saved.id } : form.channel ? { edit: form.channel.id } : { add: form.kind })
            void queryClient.invalidateQueries({ queryKey: QUERY_KEY })
            if (saved) toastDone(form.channel ? `Saved ${channelName(saved)}` : `Added ${channelName(saved)}. Send a test to check it.`)
          }}
        />
      ) : (
        <section className="grid gap-2">
          <h2 className="text-[15px] font-semibold text-text">Add a channel</h2>
          <div className="grid gap-2.5 sm:grid-cols-2 lg:grid-cols-4">
            {(Object.keys(KINDS) as ChannelKind[]).filter(kind => kind !== 'email' || emailAvailable).map(kind => (
              <Button
                key={kind}
                ref={keep(addCards, kind)}
                write="admin"
                onClick={() => openForm({ kind })}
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
  const nameInput = useRef<HTMLInputElement>(null)
  // The form takes the focus as it opens, on its first field: an add card that opened it is gone, and Edit is
  // above it in the list
  useEffect(() => nameInput.current?.focus(), [])
  const retype = mustRetype(form, initial)
  const moved = destinationChanged(form, initial)
  const problem = formProblem(kind, form, initial)
  // An empty destination is said on its own field: beside Save go only the problems no field shows
  const footerProblem = form.destination.trim() ? problem : null

  const save = useMutation({
    mutationFn: () => channel
      ? api.updateChannel(channel.id, { config: editPatch(kind, form, initial!) })
      : api.createChannel({ channel_type: kind, enabled: true, config: createConfig(kind, form) }),
    onSuccess: saved => onDone(saved),
    onError: err => {
      if (err instanceof FieldError) {
        // A kept key the server won't send to the new place: clear it, so it's typed again
        if (err.code === 'destination_changed' && err.field === info.destination && looksLikeMask(form.destination)) {
          setForm(f => ({ ...f, destination: '' }))
        }
        setErrors([{ slot: slotOf(err.field, kind, form), message: err.message }])
      }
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
  // A key is a secret all through: its mask has no host to show
  const destinationMaskHint = info.destination === 'routing_key'
    ? maskedHint
    : 'Saved, shown by its host and last characters. Leave it to keep it, or paste a new one.'
  const nameError = errorFor(s => s.kind === 'name')
  const toError = errorFor(s => s.kind === 'destination') ?? (tried && !form.destination.trim() ? `Enter the ${info.destinationLabel.toLowerCase()}.` : undefined)
  const toHint = looksLikeMask(form.destination)
    ? destinationMaskHint
    : retype.destination
      ? retypeHint
      : retype.secret || retype.headers.size ? 'A new destination: the secrets below have to be entered again.' : info.destinationHint
  const toInvalid = retype.destination || !!toError
  const regionError = errorFor(s => s.kind === 'region')
  const secretError = errorFor(s => s.kind === 'secret')
  const secretInvalid = retype.secret || !!secretError
  // An older row's region the form can't offer: listed as saved, so the form doesn't change it unasked
  const oddRegion = initial?.region && !PAGERDUTY_REGIONS.some(r => r.value === initial.region) ? initial.region : null

  return (
    <Card padding="none">
      <form onSubmit={submit} aria-label={channel ? `Edit ${channelName(channel)}` : `Add a ${info.label} channel`} noValidate>
        <div className="border-b border-line px-4 py-2.5">
          <h2 className="text-sm font-semibold text-text">{channel ? `Edit ${channelName(channel)}` : `Add a ${info.label} channel`}</h2>
        </div>
        <div className="grid max-w-[600px] gap-3.5 px-4 py-3.5">
          {topError && <p role="alert" className="rounded-lg border border-line bg-surface-2 px-3 py-2 text-[13px] font-medium text-text">{topError}</p>}

          <Field id={`${base}-name`} label="Name" error={nameError}>
            <input
              ref={nameInput}
              id={`${base}-name`}
              aria-describedby={noteOf(`${base}-name`, nameError)}
              aria-invalid={nameError ? true : undefined}
              value={form.name}
              placeholder={info.namePlaceholder}
              onChange={e => { clearErrors(); setForm(f => ({ ...f, name: e.target.value })) }}
              className={cn(INPUT, nameError && 'border-text')}
            />
          </Field>

          <Field
            id={`${base}-to`}
            label={info.destinationLabel}
            error={toError}
            hint={toHint}
            emphasise={retype.destination}
            // Choosing another region empties the key from another field: its note says so as it changes
            live={info.region}
          >
            <input
              id={`${base}-to`}
              aria-describedby={noteOf(`${base}-to`, toError ?? toHint)}
              aria-invalid={toInvalid || undefined}
              value={form.destination}
              placeholder={info.destinationPlaceholder}
              autoComplete="off"
              spellCheck={false}
              onChange={e => { clearErrors(); setForm(f => withDestination(f, e.target.value, initial)) }}
              className={cn(INPUT, 'font-mono text-[12.5px]', toInvalid && 'border-text')}
            />
          </Field>

          {info.region && (
            <Field
              id={`${base}-region`}
              label="Service region"
              error={regionError}
              hint="EU accounts sign in at a .eu.pagerduty.com address."
            >
              <select
                id={`${base}-region`}
                aria-describedby={`${base}-region-note`}
                aria-invalid={regionError ? true : undefined}
                value={form.region ?? 'us'}
                onChange={e => { clearErrors(); setForm(f => withRegion(f, e.target.value, initial)) }}
                className={cn(INPUT, regionError && 'border-text')}
              >
                {PAGERDUTY_REGIONS.map(r => <option key={r.value} value={r.value}>{r.label}</option>)}
                {oddRegion && <option value={oddRegion}>{oddRegion}</option>}
              </select>
            </Field>
          )}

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
                error={secretError}
                hint={retype.secret ? retypeHint : looksLikeMask(form.secret) ? maskedHint : 'Optional. Each request then carries X-AgentTel-Signature, an HMAC-SHA256 of its body.'}
                emphasise={retype.secret}
              >
                <input
                  id={`${base}-secret`}
                  aria-describedby={`${base}-secret-note`}
                  aria-invalid={secretInvalid || undefined}
                  value={form.secret}
                  autoComplete="off"
                  spellCheck={false}
                  onChange={e => { clearErrors(); setForm(f => ({ ...f, secret: e.target.value })) }}
                  className={cn(INPUT, 'font-mono text-[12.5px]', secretInvalid && 'border-text')}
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
          {tried && footerProblem && <span role="alert" className="text-xs font-medium text-text">{footerProblem}</span>}
        </div>
      </form>
    </Card>
  )
}

/** A field's note id, for aria-describedby, only when the note renders (Field renders it for an error or a hint). */
function noteOf(id: string, note: string | undefined): string | undefined {
  return note ? `${id}-note` : undefined
}

function Field({ id, label, hint, error, emphasise, live, children }: {
  id: string
  label: string
  hint?: string
  error?: string
  emphasise?: boolean
  /** The hint is read out when it changes. */
  live?: boolean
  children: ReactNode
}) {
  return (
    <div>
      <label htmlFor={id} className="mb-1 block text-[13px] font-medium">{label}</label>
      {children}
      {error ? (
        <p id={`${id}-note`} role="alert" className="mt-1 text-xs font-medium text-text">{error}</p>
      ) : hint ? (
        <p id={`${id}-note`} aria-live={live ? 'polite' : undefined} className={cn('mt-1 text-xs', emphasise ? 'font-medium text-text' : 'text-text-3')}>{hint}</p>
      ) : null}
    </div>
  )
}
