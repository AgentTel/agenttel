import { useEffect, useRef, useState, type ReactNode } from 'react'
import { Link, useSearchParams } from 'react-router-dom'
import { AccessError, type TelemetryVerification } from '@/api/client'
import { useAuth } from '@/auth/useAuth'
import { KeyBox } from '@/components/connect/KeyBox'
import { CheckedAgo, LiveLine } from '@/components/connect/LiveLine'
import { Snippet } from '@/components/connect/Snippet'
import { useCreateIngestionKey } from '@/hooks/useIngestion'
import { useFirstAppKey, useTelemetryVerification } from '@/hooks/useOnboarding'
import { formatCount, formatRate, formatWhen } from '@/lib/format'
import {
  APP_SERVICE,
  CONTAINER_ENDPOINT,
  KEY_PLACEHOLDER,
  SNIPPET_LABELS,
  SNIPPET_LANGS,
  composeParts,
  isSnippetLang,
  networkConnectParts,
  snippetParts,
  testFromContainerParts,
  type SnippetLang,
} from '@/lib/otlp-snippets'
import { cn } from '@/lib/utils'
import { Button, Card, SectionHeader, SetupChecklist, Tabs, toastDone, toastFailed, useWriteAccess, type SetupStep, type SetupStepState } from '@/ui'
import { IngestKeys, type ShownKey } from './IngestKeys'

/** The server's "recent" window: spans per second and the services sending are measured over it. */
const RECENT_MS = 5 * 60_000
/** The last snippet language, remembered in this browser. */
const LANG_KEY = 'agenttel.connect.lang'
/** The tabs that install a fresh SDK: an app that has one already needs only Any SDK's lines. */
const SDK_LANGS: SnippetLang[] = ['python', 'node', 'java', 'go']
const ENVIRONMENTS = ['production', 'staging', 'development']

const INPUT =
  'h-control w-full rounded-lg border border-line-strong bg-surface px-2.5 text-[13px] text-text ' +
  'focus-visible:border-accent focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent'

function readLang(): SnippetLang | null {
  try {
    const saved = localStorage.getItem(LANG_KEY)
    return isSnippetLang(saved) ? saved : null
  } catch {
    return null // storage blocked: open on Any SDK
  }
}

function writeLang(lang: SnippetLang) {
  try {
    localStorage.setItem(LANG_KEY, lang)
  } catch {
    // storage blocked: nothing to remember it in
  }
}

const plural = (n: number, one: string, many = `${one}s`) => (n === 1 ? one : many)
/** "checkout", "checkout and search", "checkout, search and accounts" */
const listOf = (names: string[]) => (names.length < 2 ? names.join('') : `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`)

/** Spans in the server's recent window, or a newest span inside it. */
function isReceiving(v: TelemetryVerification): boolean {
  if (v.services_sending?.length) return true
  return !!v.last_span_at && Date.now() - Date.parse(v.last_span_at) < RECENT_MS
}

/**
 * Connect your app: a key that's already there, a snippet with this
 * server's address and the key filled in, and a live line that turns into
 * "Received from checkout", or says why nothing arrives. Once an app is connected
 * the steps fold into one line. Below them, the ingest keys.
 *
 * Raw keys are shown to admins only, never in the live demo: the first-app key until
 * its first span (or 24 h), and a new or rotated key once.
 */
export function ConnectApp() {
  const { authEnabled, user, readOnlyDemo } = useAuth()
  // The server's quickstart link, or the README's
  const { quickstartUrl } = useWriteAccess()
  const authOff = authEnabled === false
  const seesKeys = authEnabled === true && user?.role === 'admin' && !readOnlyDemo

  const [quiet, setQuiet] = useState(false)
  const verify = useTelemetryVerification(true, quiet ? 15_000 : 5_000)
  const v = verify.data
  const connected = !!v?.first_span_at

  // The first span arrived while this page was open: keep the steps, now ticked
  const [waited, setWaited] = useState(false)
  useEffect(() => {
    if (v && !v.first_span_at) setWaited(true)
  }, [v])
  const arrivedNow = waited && connected

  const [another, setAnother] = useState(false)
  const [shown, setShown] = useState<ShownKey | null>(null)
  const stepsOpen = !connected || arrivedNow || another || !!shown
  useEffect(() => setQuiet(!stepsOpen), [stepsOpen])

  // Made on the first admin visit before any data; POST is idempotent
  const firstApp = useFirstAppKey(seesKeys && !!v && !connected)
  const first = firstApp.data
  const firstRaw =
    first?.raw_key && !connected && (!first.revealable_until || Date.parse(first.revealable_until) > Date.now())
      ? first.raw_key
      : null

  const [service, setService] = useState('')
  const stepsRef = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (shown) stepsRef.current?.scrollIntoView?.({ block: 'start', behavior: 'smooth' })
  }, [shown])

  const lang = useRememberedLang()

  const endpoint = v?.otlp_endpoint ?? first?.otlp_endpoint ?? null
  const network = v?.otlp_network ?? null
  const snippetKey = authOff ? null : (shown?.raw ?? firstRaw ?? KEY_PLACEHOLDER)

  // What step 3 watches for: the first span, or the service just set up
  const target = another ? service.trim() : (v?.first_span_service ?? '')
  const arrived = another
    ? !!target && !!v && (v.services_sending ?? v.service_names).includes(target)
    : connected

  const steps: SetupStep[] = []
  if (v || verify.isError) {
    const keyStep = (() => {
      if (authOff) {
        return {
          title: 'No key needed',
          state: 'done' as const,
          body: (
            <Para>
              Auth is off on this server, so it accepts data without a key. Turn auth on before you let other machines send to
              it.
            </Para>
          ),
        }
      }
      if (readOnlyDemo) {
        return {
          title: 'Create a key',
          state: 'todo' as const,
          body: (
            <Para>
              Keys aren&apos;t shown in the live demo.{' '}
              <a href={quickstartUrl} target="_blank" rel="noreferrer" className="font-medium text-accent-text hover:underline">
                Run AgentTel yourself in a few minutes →
              </a>
            </Para>
          ),
        }
      }
      if (!seesKeys) {
        return {
          title: 'Create a key',
          state: 'todo' as const,
          body: (
            <>
              <Para>Keys are shown only to admins. Ask an admin for a key for your app.</Para>
              <Button write="admin" className="mt-2.5">
                Create key
              </Button>
            </>
          ),
        }
      }
      if (shown) {
        return {
          title: shown.oldUntil ? `New key for ${shown.name}` : `Key created: ${shown.name}`,
          state: 'done' as const,
          body: (
            <>
              <Para>
                Shown once. Store it in your app&apos;s secrets; it&apos;s in the snippet below already.
                {shown.oldUntil && <> The old key works until {formatWhen(shown.oldUntil)}.</>}
              </Para>
              <KeyBox value={shown.raw} label={`key for ${shown.name}`} />
            </>
          ),
        }
      }
      if (!connected && firstRaw) {
        return {
          title: `Your key: ${first?.name ?? 'first-app'}`,
          state: 'done' as const,
          body: <FirstAppKey raw={firstRaw} until={first?.revealable_until ?? null} service={service} onCreated={setShown} />,
        }
      }
      if (!connected && firstApp.isPending && firstApp.fetchStatus !== 'idle') {
        return { title: 'Your key: first-app', state: 'now' as const, body: <Para>Making your key…</Para> }
      }
      return {
        title: 'Create a key for this app',
        state: 'now' as const,
        body: (
          <>
            <Para>
              {first && !connected
                ? `${first.name} is shown for 24 hours only, so make a key for this app.`
                : 'One key per app, so you can rotate or revoke one without touching the others.'}
            </Para>
            <CreateKeyForm service={service} onCreated={setShown} />
          </>
        ),
      }
    })()
    steps.push({ id: 'key', ...keyStep })

    const keyWords = authOff
      ? 'no key is needed'
      : snippetKey === KEY_PLACEHOLDER
        ? `your key goes where it says ${KEY_PLACEHOLDER}`
        : 'the key is filled in'
    steps.push({
      id: 'point',
      title: 'Point your app at this server',
      state: arrived ? 'done' : 'now',
      body: (
        <>
          <Para>Set these where your app starts. The address is this server&apos;s, and {keyWords}.</Para>
          <label className="mt-2.5 block max-w-[260px]">
            <span className="mb-1 block text-[13px] font-medium text-text">Service name</span>
            <input
              className={INPUT}
              value={service}
              placeholder="e.g. checkout"
              autoComplete="off"
              spellCheck={false}
              onChange={e => setService(e.target.value)}
            />
          </label>
          {endpoint ? (
            <Tabs tabs={SNIPPET_LANGS.map(id => ({ id, label: SNIPPET_LABELS[id] }))} label="Language" param="lang" className="mt-2.5">
              {(active, select) => {
                const l = isSnippetLang(active) ? active : lang
                // A Collector is usually in a container, where localhost is the container itself
                const inContainer = l === 'collector' && !!network
                if (l === 'curl' && network) {
                  return (
                    <div className="grid grid-cols-[minmax(0,1fr)] gap-2.5">
                      <Snippet label={`${SNIPPET_LABELS.curl} snippet`} parts={snippetParts('curl', { endpoint, key: snippetKey, service })} />
                      <Para>
                        No curl where your app runs, or testing from a container? Run it in a throwaway one on AgentTel&apos;s
                        network:
                      </Para>
                      <Snippet label="Test from a container snippet" parts={testFromContainerParts(network, { key: snippetKey, service })} />
                    </div>
                  )
                }
                return (
                  <div className="grid grid-cols-[minmax(0,1fr)] gap-2.5">
                    {inContainer && (
                      <>
                        <Para>
                          A Collector in a container sends to <Address>{CONTAINER_ENDPOINT}</Address>, once these lines put it on
                          AgentTel&apos;s network. One that runs directly on this machine sends to <Address>{endpoint}</Address>.
                        </Para>
                        <Snippet label="Compose snippet" parts={composeParts(network)} />
                        <Para>Its receivers must listen on 0.0.0.0, not on a hostname.</Para>
                      </>
                    )}
                    {SDK_LANGS.includes(l) && (
                      <Para>
                        App already has an OpenTelemetry SDK? Use{' '}
                        <button
                          type="button"
                          onClick={() => select('env')}
                          className="text-accent-text hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
                        >
                          {SNIPPET_LABELS.env}
                        </button>
                        .
                      </Para>
                    )}
                    <Snippet
                      label={`${SNIPPET_LABELS[l]} snippet`}
                      parts={snippetParts(l, { endpoint: inContainer ? CONTAINER_ENDPOINT : endpoint, key: snippetKey, service })}
                    />
                    {network && !inContainer && l !== 'curl' && (
                      <>
                        <Para>
                          Is your app in a container? There, localhost is the container itself: send to{' '}
                          <Address>{CONTAINER_ENDPOINT}</Address> and put the container on AgentTel&apos;s network.
                        </Para>
                        <Snippet label="Compose snippet" parts={composeParts(network, APP_SERVICE)} />
                        <Para>Started it with docker run?</Para>
                        <Snippet label="docker run snippet" parts={networkConnectParts(network)} />
                      </>
                    )}
                    {network && l === 'curl' && (
                      <Para>
                        Is your app in a container? There, localhost is the container itself: send to{' '}
                        <Address>{CONTAINER_ENDPOINT}</Address> and join the <Address>{network}</Address> network, as on the
                        Collector tab.
                      </Para>
                    )}
                  </div>
                )
              }}
            </Tabs>
          ) : (
            <div className="mt-2.5 flex flex-wrap items-center gap-3 text-[13px] text-text-2">
              <span>Couldn&apos;t load this server&apos;s address.</span>
              <Button size="sm" onClick={() => void verify.refetch()}>
                Try again
              </Button>
            </div>
          )}
          <p className="mt-2 text-[12.5px] text-text-3">
            Running several services? Give each its own name, and keep trace context on (these SDKs pass it by default) so calls
            between them show on the{' '}
            <Link to="/services?view=map" className="text-accent-text hover:underline">
              service map
            </Link>
            .
          </p>
        </>
      ),
    })

    steps.push({
      id: 'arrive',
      title: 'Watch it arrive',
      state: arrived ? 'done' : 'now',
      body: (
        <>
          <Para>Start your app and send it a request.</Para>
          <ArrivalLine
            v={v}
            failed={verify.isError}
            checkedAt={verify.dataUpdatedAt}
            arrived={arrived}
            target={target}
            at={another ? null : (v?.first_span_at ?? null)}
          />
        </>
      ),
    })
  }

  // One step at a time is current; the ones after it wait
  const firstOpen = steps.findIndex(s => s.state !== 'done')
  const shownSteps = steps.map((s, i) => (i > firstOpen && firstOpen !== -1 && s.state === 'now' ? { ...s, state: 'todo' as SetupStepState } : s))

  return (
    <div className="space-y-3.5">
      <p className="max-w-[720px] text-[13px] text-text-2">
        Send OpenTelemetry from your services to this server. Any OpenTelemetry SDK works; there&apos;s no AgentTel library to install.
      </p>

      <Freshness v={v} pending={verify.isPending} failed={verify.isError && !v} arrivedNow={arrivedNow} stepsOpen={stepsOpen} />

      {(v || verify.isError) &&
        (stepsOpen ? (
          <div ref={stepsRef} className="scroll-mt-4">
            <Card padding="none">
              <SetupChecklist label="Connect your app" steps={shownSteps} className="px-4 [&>li]:py-4" />
            </Card>
          </div>
        ) : (
          <Card padding="none" className="flex flex-wrap items-center justify-between gap-2.5 px-4 py-3 text-[13px] text-text-2">
            <span>
              {v?.services_sending?.length
                ? `${listOf(v.services_sending)} ${v.services_sending.length === 1 ? 'is' : 'are'} sending data.`
                : 'No service has sent data in the last 5 minutes.'}
            </span>
            <Button onClick={() => setAnother(true)}>Connect another app</Button>
          </Card>
        ))}

      {authOff ? (
        <section aria-labelledby="ingest-keys">
          <SectionHeader id="ingest-keys" title="Ingest keys" description="Not used while auth is off" />
          <p className="rounded-lg border border-line bg-surface px-4 py-3 text-[13px] text-text-2">
            Keys take effect when auth is on. Existing keys are kept.
          </p>
        </section>
      ) : (
        <IngestKeys onRotated={setShown} />
      )}
    </div>
  )
}

function Para({ children }: { children: ReactNode }) {
  return <p className="max-w-[720px] text-[13px] text-text-2">{children}</p>
}

/** An address or network name inside a sentence: never broken across lines. */
function Address({ children }: { children: string }) {
  return <code className="whitespace-nowrap font-mono text-xs text-text">{children}</code>
}

/**
 * The snippet language: the URL's ?lang= (the Tabs keep it there), else the one
 * last used in this browser, else Any SDK.
 */
function useRememberedLang(): SnippetLang {
  const [params, setParams] = useSearchParams()
  const fromUrl = params.get('lang')
  useEffect(() => {
    if (fromUrl) return
    const saved = readLang()
    if (saved && saved !== 'env') {
      setParams(
        p => {
          p.set('lang', saved)
          return p
        },
        { replace: true },
      )
    }
    // Once, on arrival: afterwards the tabs drive the URL
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  const lang = isSnippetLang(fromUrl) ? fromUrl : 'env'
  useEffect(() => writeLang(lang), [lang])
  return lang
}

/** Step 1 on a fresh install: the first-app key, with "create a different key" beside it. */
function FirstAppKey({
  raw,
  until,
  service,
  onCreated,
}: {
  raw: string
  until: string | null
  service: string
  onCreated: (key: ShownKey) => void
}) {
  const [another, setAnother] = useState(false)
  return (
    <>
      <Para>Made on your first visit. It&apos;s shown until the first span arrives, then never again.</Para>
      <div className="mt-2.5">
        <KeyBox value={raw} />
      </div>
      <p className="mt-1.5 text-xs text-text-3">
        {until ? `Shown until the first span, or until ${formatWhen(until)}` : 'Shown until the first span'} · or{' '}
        <button
          type="button"
          aria-expanded={another}
          onClick={() => setAnother(a => !a)}
          className="text-accent-text hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
        >
          create a different key
        </button>
      </p>
      {another && <CreateKeyForm service={service} onCreated={onCreated} autoFocus />}
    </>
  )
}

/** Name and environment, then Create key: the raw key comes back once. */
function CreateKeyForm({
  service,
  onCreated,
  autoFocus = false,
}: {
  service: string
  onCreated: (key: ShownKey) => void
  autoFocus?: boolean
}) {
  const create = useCreateIngestionKey()
  // The name follows the service name until you type one of your own
  const [name, setName] = useState<string | null>(null)
  const [environment, setEnvironment] = useState('')
  const keyName = (name ?? service).trim()

  const submit = async () => {
    if (!keyName) return
    try {
      const result = await create.mutateAsync({ name: keyName, client_name: '', environment })
      onCreated({ name: result.key.name, raw: result.raw_key })
      toastDone(`Key ${result.key.name} created. It's shown once.`)
    } catch (err) {
      if (!(err instanceof AccessError)) toastFailed("Couldn't create the key", err instanceof Error ? err.message : undefined)
    }
  }

  return (
    <form
      className="mt-2.5 flex flex-wrap items-end gap-2.5"
      onSubmit={e => {
        e.preventDefault()
        void submit()
      }}
    >
      <label className="min-w-[150px] max-w-[260px] flex-1">
        <span className="mb-1 block text-[13px] font-medium text-text">Name</span>
        <input
          className={INPUT}
          value={name ?? service}
          placeholder="e.g. checkout"
          autoComplete="off"
          spellCheck={false}
          // Opened by "create a different key": the name is what you type next
          autoFocus={autoFocus}
          onChange={e => setName(e.target.value)}
        />
      </label>
      <label className="min-w-[150px] max-w-[260px] flex-1">
        <span className="mb-1 block text-[13px] font-medium text-text">Environment</span>
        <select className={INPUT} value={environment} onChange={e => setEnvironment(e.target.value)}>
          <option value="">None</option>
          {ENVIRONMENTS.map(env => (
            <option key={env} value={env}>
              {env}
            </option>
          ))}
        </select>
      </label>
      <Button type="submit" variant="primary" write="admin" disabled={!keyName || create.isPending}>
        {create.isPending ? 'Creating…' : 'Create key'}
      </Button>
    </form>
  )
}

/** The one line at the top: is data arriving, and if not, why not. */
function Freshness({
  v,
  pending,
  failed,
  arrivedNow,
  stepsOpen,
}: {
  v: TelemetryVerification | undefined
  pending: boolean
  failed: boolean
  arrivedNow: boolean
  stepsOpen: boolean
}) {
  let tone: 'idle' | 'on' | 'warn' = 'idle'
  let title: string
  let detail: ReactNode = null
  const rejected = v?.rejected_recent

  if (failed) {
    title = "Couldn't check for data"
    detail = "The server didn't answer. This page tries again every few seconds."
  } else if (pending || !v) {
    title = 'Checking for data…'
  } else if (isReceiving(v)) {
    tone = 'on'
    title = 'Receiving data'
    if (arrivedNow && v.first_span_service) {
      detail = `First span from ${v.first_span_service}, ${formatWhen(v.first_span_at)}.`
    } else {
      const sending = v.services_sending?.length ?? 0
      detail = [
        `Last span ${formatWhen(v.last_span_at)}`,
        sending ? `from ${sending} ${plural(sending, 'service')}` : null,
        v.spans_per_second != null ? `spans: ${formatRate(v.spans_per_second)} over the last 5 minutes` : null,
      ]
        .filter(Boolean)
        .join(' · ')
    }
  } else if (rejected && rejected.count > 0) {
    tone = 'warn'
    title = 'Requests arriving, but rejected'
    detail = (
      <>
        {formatCount(rejected.count)} {plural(rejected.count, 'request')} in the last {rejected.window_minutes} minutes used an
        unknown or revoked key.{' '}
        {stepsOpen ? 'Step 3 says which.' : <KeyPrefixes prefixes={rejected.key_prefixes} />}
      </>
    )
  } else if (v.last_span_at || v.first_span_at) {
    title = 'No data in the last 5 minutes'
    detail = `Last span ${formatWhen(v.last_span_at ?? v.first_span_at)}.`
  } else {
    title = 'Waiting for the first span'
    detail = 'Nothing has arrived yet.'
  }

  return (
    <Card padding="none">
      <div role="status" className="flex items-start gap-2.5 px-4 py-3">
        <span
          aria-hidden="true"
          className={cn(
            'mt-[6px] h-[9px] w-[9px] flex-none rounded-full',
            tone === 'on' ? 'bg-ok' : tone === 'warn' ? 'bg-warn' : 'bg-text-3',
          )}
        />
        <div className="min-w-0 flex-1">
          <b className="font-semibold text-text">{title}</b>
          {detail && <p className="mt-0.5 text-[13px] text-text-2">{detail}</p>}
        </div>
      </div>
    </Card>
  )
}

function KeyPrefixes({ prefixes }: { prefixes: string[] }) {
  if (!prefixes.length) return null
  return (
    <>
      {plural(prefixes.length, 'Key', 'Keys')} tried:{' '}
      {prefixes.slice(0, 3).map((p, i) => (
        <span key={p}>
          {i > 0 && ', '}
          <code className="rounded border border-line bg-surface-2 px-1 font-mono text-xs">{p}…</code>
        </span>
      ))}
      {prefixes.length > 3 && ` and ${prefixes.length - 3} more`}.
    </>
  )
}

/** Step 3's live line: waiting, arrived, or turned away and why. */
function ArrivalLine({
  v,
  failed,
  checkedAt,
  arrived,
  target,
  at,
}: {
  v: TelemetryVerification | undefined
  failed: boolean
  checkedAt: number
  arrived: boolean
  target: string
  at: string | null
}) {
  if (arrived) {
    return (
      <>
        <LiveLine tone="ok" className="mt-2.5">
          <span>
            <b className="font-semibold text-text">{target ? `Received from ${target}` : 'Received the first span'}</b>
            {at ? `, ${formatWhen(at)}.` : '.'}
          </span>
          {target && (
            <Link to={`/services/${encodeURIComponent(target)}`} className="text-accent-text hover:underline">
              Open {target} →
            </Link>
          )}
        </LiveLine>
        <p className="mt-2 max-w-[720px] text-[13px] text-text-2">
          Next: the SLO agent proposes availability SLOs{target ? ` for ${target}` : ''} once your requests show what targets they
          support, and latency SLOs after 5 hours with requests; they&apos;ll wait for you in{' '}
          <Link to="/decisions" className="text-accent-text hover:underline">
            Decisions
          </Link>
          .
        </p>
      </>
    )
  }
  const rejected = v?.rejected_recent
  if (rejected && rejected.count > 0) {
    return (
      <LiveLine tone="bad" className="mt-2.5">
        <span>
          <b className="font-semibold text-text">
            {formatCount(rejected.count)} {plural(rejected.count, 'request')} rejected
          </b>{' '}
          in the last {rejected.window_minutes} minutes: unknown or revoked key. <KeyPrefixes prefixes={rejected.key_prefixes} /> Copy
          the key above again; keys are case-sensitive, and the old one may have been rotated.
        </span>
      </LiveLine>
    )
  }
  if (failed && !v) {
    return (
      <LiveLine tone="wait" className="mt-2.5">
        <span>Can&apos;t check right now; trying again…</span>
      </LiveLine>
    )
  }
  return (
    <LiveLine tone="wait" className="mt-2.5">
      <span>
        Waiting for the first span
        {target && (
          <>
            {' '}
            from <b className="font-semibold text-text">{target}</b>
          </>
        )}
        …
      </span>
      <CheckedAgo at={checkedAt} />
    </LiveLine>
  )
}
