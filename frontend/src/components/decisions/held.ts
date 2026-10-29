import { toast } from 'sonner'
import { AccessError } from '../../api/client'
import { toastDone, toastFailed, toastRefused } from '@/ui/toast'

/**
 * A decision leaves the queue at once and is sent when its Undo window closes:
 * as long as the toast stays. Accepting a proposal creates SLOs and approving a
 * request runs the agent's action, and neither has a way back on the server, so
 * Undo works by not having sent it yet. Leaving the page sends what's held.
 */
export const UNDO_MS = 8000

interface Held {
  ids: string[]
  run: () => Promise<void>
  failed: string
  timer: ReturnType<typeof setTimeout>
  toastId?: string | number
  sending: boolean
}

/** A failure that names itself, such as "Approved, but the agent couldn't do it". */
export class DecisionFailed extends Error {
  constructor(
    readonly headline: string,
    detail?: string,
  ) {
    super(detail)
    this.name = 'DecisionFailed'
  }
}

const held = new Map<number, Held>()
let nextKey = 0
let heldIds: ReadonlySet<string> = new Set()
const listeners = new Set<() => void>()

function publish() {
  heldIds = new Set([...held.values()].flatMap(h => h.ids))
  listeners.forEach(listener => listener())
}

/** For useSyncExternalStore: the ids of queue items decided but not sent yet. */
export function subscribeHeld(listener: () => void) {
  listeners.add(listener)
  return () => {
    listeners.delete(listener)
  }
}

export function getHeldIds(): ReadonlySet<string> {
  return heldIds
}

export interface DecideOptions {
  /** The queue items this takes out of the queue: proposal or approval ids. */
  ids: string[]
  /** Sends the decision, then refreshes what it changed. */
  run: () => Promise<void>
  /** The toast, as done: "Created 2 SLOs for checkout · POST /payments." */
  done: string
  detail?: string
  /** If sending fails: "Couldn't create the SLOs for checkout · POST /payments". */
  failed: string
}

export function decide({ ids, run, done, detail, failed }: DecideOptions) {
  const key = nextKey++
  const entry: Held = { ids, run, failed, timer: setTimeout(() => void send(key), UNDO_MS), sending: false }
  held.set(key, entry)
  publish()
  entry.toastId = toastDone(done, { detail, undo: () => undo(key) })
}

function undo(key: number) {
  const entry = held.get(key)
  if (!entry || entry.sending) return
  clearTimeout(entry.timer)
  held.delete(key)
  publish()
}

async function send(key: number) {
  const entry = held.get(key)
  if (!entry || entry.sending) return
  entry.sending = true
  clearTimeout(entry.timer)
  // Once it's on its way there's nothing to undo
  if (entry.toastId != null) toast.dismiss(entry.toastId)
  try {
    await entry.run()
  } catch (err) {
    if (err instanceof AccessError) toastRefused(err.code, err.message)
    else if (err instanceof DecisionFailed) toastFailed(err.headline, err.message || undefined)
    else toastFailed(entry.failed, err instanceof Error ? err.message : undefined)
  } finally {
    // The queue has refetched by now, so a sent item doesn't flash back in
    held.delete(key)
    publish()
  }
}

/** Sends every held decision now, without waiting for Undo. */
export function sendHeld() {
  return Promise.all([...held.keys()].map(send))
}

if (typeof window !== 'undefined') {
  window.addEventListener('pagehide', () => void sendHeld())
}
