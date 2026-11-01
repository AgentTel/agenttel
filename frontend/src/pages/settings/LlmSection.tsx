import { useState, type ReactNode } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { AccessError, FieldError, api, type LLMConfig, type LlmStatus, type LlmTestResult } from '@/api/client'
import { useLLMStatus } from '@/contexts/LLMStatusContext'
import { useMe } from '@/hooks/useMe'
import { formatChartTime, formatWhen } from '@/lib/format'
import { cn } from '@/lib/utils'
import { Button, Card, EmptyState, Switch, toastDone, toastFailed, toastRefused, useWriteAccess, type ReadOnlyReason } from '@/ui'
import {
  CHOICES,
  KEY_SOURCE,
  REASON_LABEL,
  buildUpdate,
  choiceLabel,
  choiceOf,
  destinationChanged,
  formFrom,
  formProblem,
  keyProblem,
  keyRequired,
  keyRequiredText,
  slotOf,
  withChoice,
  type LlmChoice,
  type LlmFormState,
  type LlmSlot,
} from './llmForm'

const INPUT = 'h-control w-full rounded-lg border border-line-strong bg-surface px-2.5 text-[13px] text-text placeholder:text-text-3 disabled:bg-surface-2 disabled:text-text-2'
const QUERY_KEY = ['settings', 'llm']
const PAUSED_POLL_MS = 30_000

/**
 * Settings → LLM (mock 6): the mode the agents are in, in plain words, and where the
 * key goes. The whole install's setting, so only the platform admin changes it. A null
 * base_url doesn't say who's asking: the platform admin gets null too when the saved
 * URL can't be read, and this is the one form that can fix it.
 */
export function LlmSection() {
  const config = useQuery({
    queryKey: QUERY_KEY,
    queryFn: api.getLLMConfig,
    refetchInterval: query => (query.state.data?.status?.mode === 'paused' ? PAUSED_POLL_MS : false),
  })

  return (
    <div className="space-y-4">
      <p className="text-[13px] text-text-2">
        Agents work without an LLM. With one, they explain their reasoning and answer questions in chat.
      </p>
      {config.isPending ? (
        <p role="status" className="py-6 text-center text-[13px] text-text-3">Loading the LLM settings…</p>
      ) : config.isError ? (
        <EmptyState title="The LLM settings didn’t load" action={<Button onClick={() => void config.refetch()}>Try again</Button>} />
      ) : (
        <LlmCard config={config.data} />
      )}
    </div>
  )
}

function sentence(text: string): string {
  return /[.!?:]$/.test(text) ? text : `${text}.`
}

function LlmCard({ config }: { config: LLMConfig }) {
  const queryClient = useQueryClient()
  const llmStatus = useLLMStatus()
  const access = useWriteAccess().check('admin')
  const me = useMe()
  // Not editable until the answer is in
  const refuse: ReadOnlyReason | undefined = !access.allowed ? access.reason : me.data?.is_platform_admin ? undefined : 'platform'
  const canEdit = !refuse

  const [form, setForm] = useState<LlmFormState>(() => formFrom(config))
  const [replacing, setReplacing] = useState(false)
  const [showKey, setShowKey] = useState(false)
  const [error, setError] = useState<{ slot: LlmSlot; message: string } | null>(null)
  const [tested, setTested] = useState<{ ok: boolean; text: string } | null>(null)

  const change = (next: Partial<LlmFormState>) => {
    setError(null)
    setForm(f => ({ ...f, ...next }))
  }

  const saved = useMutation({
    mutationFn: () => api.updateLLMConfig(buildUpdate(form, config)),
    onSuccess: updated => {
      const wasPaused = config.status?.mode === 'paused'
      const typedKey = !!form.apiKey.trim()
      queryClient.setQueryData(QUERY_KEY, updated)
      llmStatus.refresh()
      setForm(formFrom(updated))
      setReplacing(false)
      setShowKey(false)
      setTested(null)
      if (updated.reenable_error) toastFailed('Saved, but the LLM is still paused', updated.reenable_error)
      else if (wasPaused && updated.status?.mode === 'on') toastDone('Saved. LLM reasoning is back on.')
      else if (typedKey && updated.status?.model) toastDone(`Saved. Agents use ${updated.status.model} from their next cycle.`)
      else toastDone('Saved')
    },
    onError: err => {
      if (err instanceof FieldError) setError({ slot: slotOf(err.field), message: err.message })
      else if (err instanceof AccessError) toastRefused(err.code, err.message)
      else setError({ slot: null, message: err instanceof Error ? err.message : 'The settings weren’t saved.' })
      // A save that ran out of time may still have gone through: the status row reads the truth
      void queryClient.invalidateQueries({ queryKey: QUERY_KEY })
    },
  })

  const test = useMutation({
    mutationFn: api.testLlmConnection,
    onSuccess: (result: LlmTestResult) => {
      setTested(result.success
        ? { ok: true, text: `Connected to ${choiceLabel(choiceOf(config))}${result.latency_ms != null ? ` in ${Math.round(result.latency_ms)} ms` : ''}. The key works.` }
        : { ok: false, text: result.message || result.error || 'The test failed.' })
      // A pass turns the LLM back on, and a failure can pause it
      void queryClient.invalidateQueries({ queryKey: QUERY_KEY })
      llmStatus.refresh()
    },
    onError: err => {
      if (err instanceof AccessError) toastRefused(err.code, err.message)
      else setTested({ ok: false, text: err instanceof Error ? err.message : 'The test failed.' })
    },
  })

  const needsKey = keyRequired(form, config)
  const badKey = keyProblem(form, config)
  const problem = formProblem(form, config)
  const moved = destinationChanged(form, config)
  const dirty = Object.keys(buildUpdate(form, config)).length > 0
  // A saved key stays out of the way until it's replaced, or has to be typed
  const keyField = !config.api_key_set || replacing || moved

  return (
    <Card padding="none">
      <StatusRow
        config={config}
        refuse={refuse}
        testing={test.isPending}
        onTest={() => test.mutate()}
      />

      <div className="grid max-w-[600px] gap-3.5 px-4 py-3.5">
        {error && !error.slot && (
          <p role="alert" className="rounded-lg border border-line bg-surface-2 px-3 py-2 text-[13px] font-medium text-text">{error.message}</p>
        )}

        <Field id="llm-provider" label="Provider" hint={config.api_key_set && form.choice !== choiceOf(config) ? 'Each provider needs its own key: paste one below before you save.' : undefined}>
          <select
            id="llm-provider"
            value={form.choice}
            disabled={!canEdit}
            onChange={e => {
              setError(null)
              setTested(null)
              setForm(f => withChoice(f, e.target.value as LlmChoice, config))
              setReplacing(false)
              setShowKey(false)
            }}
            className={INPUT}
          >
            {CHOICES.map(c => <option key={c.value} value={c.value}>{c.label}</option>)}
          </select>
        </Field>

        {form.choice === 'anthropic' && config.base_url && choiceOf(config) === 'anthropic' && (
          <p className="break-words text-xs text-text-3">
            Requests go to <span className="font-mono">{config.base_url}</span>, a gateway set on the server.
          </p>
        )}

        {form.choice === 'compat' && (
          <>
            <Field
              id="llm-base-url"
              label="Server address"
              error={error?.slot === 'baseUrl' ? error.message : undefined}
              hint={canEdit && config.base_url === null && !form.baseUrl.trim()
                ? 'The saved address can’t be read. Type it again to fix it.'
                : 'Any server with an OpenAI-compatible API, such as Ollama or vLLM.'}
            >
              <input
                id="llm-base-url"
                type="url"
                value={form.baseUrl}
                disabled={!canEdit}
                placeholder={canEdit ? 'http://localhost:11434/v1' : 'Saved: only the platform admin can see it'}
                autoComplete="off"
                spellCheck={false}
                onChange={e => change({ baseUrl: e.target.value })}
                className={cn(INPUT, 'font-mono text-[12.5px]')}
              />
            </Field>
            <Field
              id="llm-model"
              label="Model name"
              error={error?.slot === 'model' ? error.message : undefined}
              hint="As your server lists it. Agents expect JSON output, so prefer a model that follows instructions well."
            >
              <input
                id="llm-model"
                value={form.model}
                disabled={!canEdit}
                placeholder="llama3.1:8b"
                autoComplete="off"
                spellCheck={false}
                onChange={e => change({ model: e.target.value })}
                className={cn(INPUT, 'font-mono text-[12.5px]')}
              />
            </Field>
          </>
        )}

        <div>
          <label htmlFor="llm-key" className="mb-1 block text-[13px] font-medium">API key</label>
          {keyField && canEdit ? (
            <div className="flex gap-2">
              <input
                id="llm-key"
                type={showKey ? 'text' : 'password'}
                value={form.apiKey}
                placeholder="Paste a key"
                autoComplete="off"
                spellCheck={false}
                aria-invalid={needsKey || !!badKey || error?.slot === 'key' || undefined}
                aria-describedby="llm-key-note"
                onChange={e => change({ apiKey: e.target.value })}
                className={cn(INPUT, 'min-w-0 flex-1 font-mono text-[12.5px]', (needsKey || badKey || error?.slot === 'key') && 'border-text')}
              />
              <Button onClick={() => setShowKey(s => !s)}>{showKey ? 'Hide' : 'Show'}</Button>
              {replacing && !moved && (
                <Button variant="ghost" onClick={() => { setReplacing(false); setShowKey(false); change({ apiKey: '' }) }}>Keep saved</Button>
              )}
            </div>
          ) : (
            <div className="flex gap-2">
              <input
                id="llm-key"
                readOnly={canEdit}
                disabled={!canEdit}
                value={config.api_key_set ? '•••••••• saved' : ''}
                placeholder="No key saved"
                aria-describedby="llm-key-note"
                className={cn(INPUT, 'min-w-0 flex-1 font-mono text-[12.5px]')}
              />
              {config.api_key_set && <Button refuse={refuse} onClick={() => setReplacing(true)}>Replace</Button>}
            </div>
          )}
          <div id="llm-key-note" className="mt-1 grid gap-0.5 text-xs">
            {error?.slot === 'key' ? (
              <p role="alert" className="font-medium text-text">{error.message}</p>
            ) : badKey ? (
              <p role="alert" className="font-medium text-text">{badKey}</p>
            ) : needsKey ? (
              <p className="font-medium text-text">{keyRequiredText(form, config)}</p>
            ) : null}
            <p className="text-text-3">
              {form.choice === 'compat'
                ? 'The key your server expects. Ollama accepts any value, such as "ollama". '
                : `Get one at ${KEY_SOURCE[form.choice]}. `}
              Stored on this server and never shown again in full.
            </p>
          </div>
        </div>

        <Switch
          label="Use the LLM in agent cycles"
          description="Off: agents use rules only; chat still uses the LLM."
          checked={form.agentCycles}
          disabled={!canEdit}
          onChange={agentCycles => change({ agentCycles })}
        />
      </div>

      <div className="flex flex-wrap items-center gap-2 px-4 pb-3.5">
        <Button
          variant="primary"
          refuse={refuse}
          disabled={canEdit && (!dirty || needsKey || !!badKey || !!problem || saved.isPending)}
          onClick={() => saved.mutate()}
        >
          {saved.isPending ? 'Saving…' : 'Save'}
        </Button>
        <Button
          refuse={refuse}
          disabled={canEdit && (test.isPending || dirty || !(config.api_key_set || config.base_url_set))}
          onClick={() => test.mutate()}
        >
          {test.isPending ? 'Testing…' : 'Test connection'}
        </Button>
        {canEdit && (
          <span className="text-xs text-text-3">
            {problem ?? (dirty ? 'Save first: the test uses the saved settings.' : !(config.api_key_set || config.base_url_set) ? 'Save a key first: the test uses the saved settings.' : '')}
          </span>
        )}
      </div>

      {tested && (
        <p role="status" className={cn('mx-4 mb-3.5 rounded-lg border border-line bg-surface-2 px-3 py-2 text-[13px]', tested.ok ? 'text-text-2' : 'font-medium text-text')}>
          {tested.text}
        </p>
      )}
    </Card>
  )
}

/** The clock time of the next try. Once it has passed, nothing has called since: the next cycle will. */
function nextTry(status: LlmStatus | undefined): string | null {
  if (!status?.next_try_at || new Date(status.next_try_at).getTime() <= Date.now()) return null
  return formatChartTime(status.next_try_at)
}

const DOT: Record<LlmStatus['mode'], string> = { rules: 'bg-text-3', on: 'bg-accent', paused: 'bg-warn' }

function StatusRow({ config, refuse, testing, onTest }: {
  config: LLMConfig
  refuse: ReadOnlyReason | undefined
  testing: boolean
  onTest: () => void
}) {
  const [details, setDetails] = useState(false)
  const status = config.status
  const mode = status?.mode ?? (config.api_key_set || config.base_url_set ? (config.llm_disabled ? 'paused' : 'on') : 'rules')
  const paused = mode === 'paused'

  const text: Record<LlmStatus['mode'], { title: string; body: ReactNode }> = {
    rules: {
      title: 'Rules mode',
      body: 'Agents propose SLOs, track budgets and warn on burn using built-in rules. Add a key to let them explain their reasoning and answer questions in chat.',
    },
    on: {
      title: 'LLM reasoning on',
      body: [
        choiceLabel(choiceOf(config)).replace(' (OpenAI-compatible)', ''),
        status?.model,
        status?.last_call_at ? `last call ${formatWhen(status.last_call_at)}` : null,
      ].filter(Boolean).join(' · '),
    },
    paused: {
      title: 'LLM reasoning paused',
      body: (
        <>
          {sentence(status?.message || config.llm_disabled_reason || 'The provider stopped answering')}{' '}
          {status?.first_failed_at && `Paused since ${formatWhen(status.first_failed_at)}. `}
          Agents are on rules meanwhile{nextTry(status) ? `, and try again at ${nextTry(status)}.` : ', and try again on their next cycle.'}
        </>
      ),
    },
  }

  return (
    <div className={cn('border-b border-line', paused && 'bg-warn-soft')}>
      <div className="flex flex-wrap items-start gap-2.5 px-4 py-3">
        <span aria-hidden="true" className={cn('mt-1.5 h-[9px] w-[9px] shrink-0 rounded-full', DOT[mode])} />
        <div className="min-w-[220px] flex-1">
          <b className="text-[13.5px] font-semibold text-text">{text[mode].title}</b>
          <p className="mt-0.5 break-words text-[13px] text-text-2">{text[mode].body}</p>
        </div>
        {paused && (
          <span className="flex items-center gap-1.5">
            <Button size="sm" refuse={refuse} disabled={!refuse && testing} onClick={onTest}>{testing ? 'Testing…' : 'Test again'}</Button>
            <Button size="sm" variant="ghost" aria-expanded={details} onClick={() => setDetails(d => !d)}>Details {details ? '▴' : '▾'}</Button>
          </span>
        )}
      </div>
      {paused && details && (
        <div className="px-4 pb-3 pl-[35px] text-[13px]">
          <dl className="grid grid-cols-[max-content_minmax(0,1fr)] gap-x-4 gap-y-1">
            {status?.reason && <><dt className="text-text-3">Reason</dt><dd>{REASON_LABEL[status.reason]}</dd></>}
            {status?.first_failed_at && <><dt className="text-text-3">First failure</dt><dd>{formatWhen(status.first_failed_at)}</dd></>}
            {status?.last_try_at && <><dt className="text-text-3">Last try</dt><dd>{formatWhen(status.last_try_at)}</dd></>}
            <dt className="text-text-3">Next try</dt><dd>{nextTry(status) ?? 'On their next cycle'}</dd>
          </dl>
          <p className="mt-1.5 text-xs text-text-3">The provider’s full error is in the server log.</p>
        </div>
      )}
    </div>
  )
}

function Field({ id, label, hint, error, children }: {
  id: string
  label: string
  hint?: string
  error?: string
  children: ReactNode
}) {
  return (
    <div>
      <label htmlFor={id} className="mb-1 block text-[13px] font-medium">{label}</label>
      {children}
      {error ? (
        <p role="alert" className="mt-1 text-xs font-medium text-text">{error}</p>
      ) : hint ? (
        <p className="mt-1 text-xs text-text-3">{hint}</p>
      ) : null}
    </div>
  )
}
